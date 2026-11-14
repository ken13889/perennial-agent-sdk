"""Execution configuration identity, separate from owner/data authorization."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select, true

from . import schema as s
from .errors import ConfigurationError, UnknownConversation


class _AllPartitions:
    def __repr__(self) -> str:
        return "ALL_PARTITIONS"


ALL_PARTITIONS = _AllPartitions()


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
    return (partition & (s.conversations.c.profile_fingerprint == store.profile_fingerprint)
            if fingerprint else partition)


def require(store, conn, cid: str, *, lock: bool = True):
    query = select(s.conversations).where(s.conversations.c.id == cid)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().first()
    if row is None:
        raise UnknownConversation(cid)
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
    if row["active_run_id"] or row["status"] == "deleting" or jobs or queued:
        raise PendingRun("Reconfiguration requires no unfinished run, queued request or nonterminal job")
