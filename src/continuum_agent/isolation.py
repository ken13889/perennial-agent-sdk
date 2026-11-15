"""Execution configuration identity, separate from owner/data authorization."""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any

from sqlalchemy import select, true

from . import schema as s
from .errors import ConfigurationError, UnknownConversation


class _AllPartitions:
    def __repr__(self) -> str:
        return "ALL_PARTITIONS"


ALL_PARTITIONS = _AllPartitions()


@dataclass
class Access:
    store: Any
    cid: str
    owner: str | None
    creating: bool = False
    generation: str | None = None


access: ContextVar[Access | None] = ContextVar("continuum_access", default=None)


def scoped(method):
    """Carry authenticated scope across awaits, including database worker threads."""
    signature = inspect.signature(method)
    def expectation(self, args, kwargs):
        bound = signature.bind(self, *args, **kwargs)
        cid = bound.arguments.get("conversation_id", bound.arguments.get("source_id"))
        if cid is None:
            return None
        inherited = access.get()
        if inherited is not None and inherited.store is self._sdk.store and inherited.cid == cid and inherited.owner == self._owner_id:
            return inherited
        return Access(self._sdk.store, cid, self._owner_id,
                      method.__name__ in {"run", "enqueue", "create_conversation"})
    if inspect.isasyncgenfunction(method):
        @wraps(method)
        async def stream(self, *args, **kwargs):
            guard = expectation(self, args, kwargs)
            iterator = method(self, *args, **kwargs)
            try:
                while True:
                    token = access.set(guard)
                    try:
                        item = await anext(iterator)
                    except StopAsyncIteration:
                        return
                    finally:
                        access.reset(token)
                    yield item
            finally:
                token = access.set(guard)
                try:
                    await iterator.aclose()
                finally:
                    access.reset(token)
        return stream
    @wraps(method)
    async def call(self, *args, **kwargs):
        token = access.set(expectation(self, args, kwargs))
        try:
            return await method(self, *args, **kwargs)
        finally:
            access.reset(token)
    return call


def check_access(store, row):
    guard = access.get()
    if guard is None or guard.store is not store or row["id"] != guard.cid:
        return
    if guard.owner is not None and not hmac.compare_digest(row["owner_id"].encode(), guard.owner.encode()):
        raise UnknownConversation(guard.cid)
    if guard.generation is not None and row["archive_namespace"] != guard.generation:
        raise UnknownConversation(guard.cid)
    guard.generation = row["archive_namespace"]


def guard_transaction(store, conn, *, write):
    guard = access.get()
    if guard is None or guard.store is not store:
        return
    if write:
        # Match runner/reconfiguration lock order even when the lease key is new.
        conn.execute(store._insert_ignore(s.leases, {"resource": "run:" + guard.cid,
            "owner": "access-guard", "fence": 0, "expires_at": 0.0}))
        conn.execute(select(s.leases).where(s.leases.c.resource == "run:" + guard.cid).with_for_update()).first()
    query = select(s.conversations).where(s.conversations.c.id == guard.cid).with_for_update(read=not write)
    row = conn.execute(query).mappings().first()
    if row is None:
        if guard.creating and guard.generation is None:
            return
        raise UnknownConversation(guard.cid)
    check_access(store, row)
    if store.scope_bound and (row["partition"] != store.partition or row["profile_fingerprint"] != store.profile_fingerprint):
        raise ConfigurationError("Conversation belongs to a different or unadopted execution profile")


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


def partition_key(partition: str | None) -> str:
    return "null:" if partition is None else "named:" + partition


def clause(store, *, fingerprint: bool = True, column=None):
    if not store.scope_bound:
        return true()
    if column is not None:
        return column.in_(select(s.conversations.c.id).where(clause(store)))
    partition = (s.conversations.c.partition.is_(None) if store.partition is None
                 else s.conversations.c.partition == store.partition)
    guard = access.get()
    if guard is not None and guard.store is store:
        partition = partition & (s.conversations.c.id == guard.cid)
    return (partition & (s.conversations.c.profile_fingerprint == store.profile_fingerprint)
            if fingerprint else partition)


def require(store, conn, cid: str, *, lock: bool = True):
    query = select(s.conversations).where(s.conversations.c.id == cid)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().first()
    if row is None:
        raise UnknownConversation(cid)
    check_access(store, row)
    if store.scope_bound and (row["partition"] != store.partition
                              or row["profile_fingerprint"] != store.profile_fingerprint):
        raise ConfigurationError("Conversation belongs to a different or unadopted execution profile")
    return row


def lock_idle_lease(store, conn, cid: str):
    """Materialize the lock key: FOR UPDATE cannot lock an absent lease row."""
    from .errors import PendingRun
    conn.execute(store._insert_ignore(s.leases, {
        "resource": "run:" + cid, "owner": "profile-reconfiguration", "fence": 0,
        "expires_at": 0.0}))
    lease = conn.execute(select(s.leases).where(s.leases.c.resource == "run:" + cid).with_for_update()).mappings().first()
    if lease and lease["expires_at"] > store._now(conn):
        raise PendingRun("A live runner owns this conversation")


def require_idle(store, conn, cid: str):
    """Serialize with runner acquisition; an empty active slot alone is insufficient."""
    lock_idle_lease(store, conn, cid)
    row = require(store, conn, cid)
    check_idle(store, conn, row)
    return row


def check_idle(store, conn, row):
    from .errors import PendingRun
    from .types import TERMINAL_JOB_STATES
    cid = row["id"]
    jobs = conn.scalar(select(s.async_jobs.c.id).where(s.async_jobs.c.conversation_id == cid,
        s.async_jobs.c.state.not_in(TERMINAL_JOB_STATES)).limit(1))
    queued = conn.scalar(select(s.run_requests.c.request_id).where(s.run_requests.c.conversation_id == cid,
        s.run_requests.c.state == "queued").limit(1))
    staged = conn.scalar(select(s.responses.c.id).where(s.responses.c.conversation_id == cid,
        s.responses.c.run_id.is_(None), s.responses.c.status.in_(("queued", "in_progress"))).limit(1))
    if row["active_run_id"] or row["status"] == "deleting" or jobs or queued or staged:
        raise PendingRun("Reconfiguration requires no unfinished run, queued request, staged response or nonterminal job")
