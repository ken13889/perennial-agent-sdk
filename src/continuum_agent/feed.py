"""Retained, commit-safe global replay independent of transcript archival/deletion."""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import func, select, text, true, tuple_, update

from . import cursors, isolation
from . import schema as s
from .errors import ConfigurationError, EventCursorExpired
from .lifecycle import GlobalEventPage
from .types import Event


class FeedRepository:
    def __init__(self, store) -> None:
        self.store = store

    def append(self, conn, record, *, historical=False):
        conversation = conn.execute(select(s.conversations.c.owner_id, s.conversations.c.partition,
            s.conversations.c.profile_fingerprint).where(
                s.conversations.c.id == record["conversation_id"])).mappings().one()
        tx_id = 0
        if not self.store.sqlite and not historical:
            transaction = conn.get_transaction()
            cached = conn.info.get("continuum_feed_transaction")
            if cached is None or cached[0] is not transaction:
                cached = (transaction, conn.scalar(text("SELECT pg_current_xact_id()::text::numeric")))
                conn.info["continuum_feed_transaction"] = cached
            tx_id = cached[1]
        values = dict(tx_id=tx_id, event_id=record["uid"], conversation_id=record["conversation_id"],
            owner_id=conversation["owner_id"], partition=conversation["partition"],
            profile_fingerprint=conversation["profile_fingerprint"], kind=record["kind"], record=record)
        conn.execute(self.store._insert_ignore(s.event_feed, values))

    async def read(self, *, after: str | None, kinds, limit: int, all_partitions=False):
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if kinds is not None and (len(kinds) > 100 or any(not isinstance(k, str) or not 1 <= len(k) <= 60 for k in kinds)):
            raise ValueError("Invalid event kinds")
        scope = isolation.digest(["feed", all_partitions, None if all_partitions else self.store.partition,
                                  None if kinds is None else sorted(set(kinds))])
        def operation(conn):
            state = conn.execute(select(s.sdk_state).where(s.sdk_state.c.id == 1)).mappings().one()
            if not state["feed_ready"]:
                raise ConfigurationError("Event feed bootstrap is incomplete; run manage bootstrap-events")
            key = cursors.decode(after, scope) if after else [state["feed_epoch"], 0, 0]
            if len(key) != 3 or any(type(x) is not int or x < 0 for x in key[1:]):
                raise ValueError("Invalid event cursor")
            if key[0] != state["feed_epoch"]:
                raise EventCursorExpired("Event feed epoch changed; rebootstrap the consumer")
            remaining = tuple_(s.event_feed.c.tx_id, s.event_feed.c.seq) > tuple_(key[1], key[2])
            membership = (true() if all_partitions else (
                s.event_feed.c.partition.is_(None) if self.store.partition is None
                else s.event_feed.c.partition == self.store.partition))
            query = select(s.event_feed).where(remaining, membership)
            if not self.store.sqlite:
                query = query.where(s.event_feed.c.tx_id < text("pg_snapshot_xmin(pg_current_snapshot())::text::numeric"))
            rows = conn.execute(query.order_by(s.event_feed.c.tx_id, s.event_feed.c.seq).limit(limit)).mappings().all()
            events = [Event(**r["record"]) for r in rows if kinds is None or r["kind"] in kinds]
            next_cursor = (cursors.encode(scope, [state["feed_epoch"], int(rows[-1]["tx_id"]), rows[-1]["seq"]])
                           if rows else after)
            blocked_age = None
            if not self.store.sqlite:
                # Advisory diagnostics use their own statement snapshot. They never
                # authorize cursor advancement, which depends only on the safe scan.
                blocked = select(func.min(s.event_feed.c.record["created_at"].as_float())).where(
                    remaining, membership,
                    s.event_feed.c.tx_id >= text("pg_snapshot_xmin(pg_current_snapshot())::text::numeric"))
                if kinds is not None:
                    blocked = blocked.where(s.event_feed.c.kind.in_(kinds))
                oldest = conn.scalar(blocked)
                if oldest is not None:
                    blocked_age = max(0.0, self.store._now(conn) - float(oldest))
            return GlobalEventPage(events, next_cursor, state["feed_origin"], blocked_age)
        return await self.store.call(operation, write=False)

    async def bootstrap(self, *, from_now=False):
        from .leases import run_leased
        return await run_leased(self.store, "maintenance:event-feed", 30,
                                lambda lease: self._bootstrap(lease, from_now=from_now))

    async def _bootstrap(self, lease, *, from_now=False):
        # Starts/checks refuse an unready feed. A resumed bootstrap is idempotent by
        # stable event UID; no service may start until readiness commits.
        def begin(conn):
            self.store._assert_lease(conn, lease)
            live = conn.scalar(select(s.leases.c.resource).where(
                s.leases.c.resource != lease.resource,
                s.leases.c.expires_at > self.store._now(conn)).limit(1))
            if live:
                raise ConfigurationError("Stop all workers and wait for leases before feed maintenance")
            state = conn.execute(select(s.sdk_state).where(s.sdk_state.c.id == 1).with_for_update()).mappings().one()
            if state["feed_ready"]:
                raise ConfigurationError("Feed already initialized; use rotate_event_epoch after a restore")
            return [dict(r) for r in conn.execute(select(s.conversations).order_by(s.conversations.c.id)).mappings()]
        conversations = await self.store.call(begin)
        if not from_now:
            for conversation in conversations:
                first = 1
                while first < conversation["next_event_id"]:
                    records = await self.store._history_rows(conversation["id"], "events", first, limit=500)
                    if not records:
                        raise ConfigurationError("Historical event coverage is incomplete")
                    def append_batch(conn, rows=records):
                        self.store._assert_lease(conn, lease)
                        for row in rows:
                            self.append(conn, row, historical=True)
                    await self.store.call(append_batch)
                    first = records[-1]["id"] + 1
        def finish(conn):
            self.store._assert_lease(conn, lease)
            conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1)
                .values(feed_ready=True, feed_origin="from_now" if from_now else "complete"))
        await self.store.call(finish)

    async def rotate_epoch(self):
        """Operator recovery after a rollback restore; invalidates old consumer cursors."""
        from .leases import run_leased
        async def rotate(lease):
            def operation(conn):
                self.store._assert_lease(conn, lease)
                if conn.scalar(select(s.leases.c.resource).where(
                    s.leases.c.resource != lease.resource,
                    s.leases.c.expires_at > self.store._now(conn)).limit(1)):
                    raise ConfigurationError("Stop workers before rotating feed epoch")
                epoch = str(uuid4())
                conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(feed_epoch=epoch))
                return epoch
            return await self.store.call(operation)
        return await run_leased(self.store, "maintenance:event-feed", 30, rotate)

