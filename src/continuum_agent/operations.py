"""Indexed, content-free operator queries."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

from sqlalchemy import case, func, select, true
from sqlalchemy.engine import Connection

from . import isolation
from . import schema as s
from .lifecycle import RUN_STATES
from .scopes import validate_owner_id
from .types import JSON

if TYPE_CHECKING:
    from .store import Store

ATTENTION_STATES = (
    "needs_recovery",
    "failed",
    "interrupted",
    "waiting_tool",
    "waiting_authorization",
    "paused",
)


class OperatorRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def runs(
        self,
        *,
        state: str | None = None,
        reason: str | None = None,
        older_than_seconds: float | None = None,
        owner_id: str | None = None,
        limit: int = 100,
        all_partitions: bool = False,
    ) -> list[JSON]:
        if state is not None and state not in RUN_STATES:
            raise ValueError("Unknown run state")
        if older_than_seconds is not None and (
            not math.isfinite(older_than_seconds) or older_than_seconds < 0
        ):
            raise ValueError("older_than_seconds must be finite and nonnegative")
        if owner_id is not None:
            validate_owner_id(owner_id)
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")

        def query(conn: Connection) -> list[JSON]:
            now = (
                (func.julianday("now") - 2440587.5) * 86400
                if self.store.sqlite
                else func.extract("epoch", func.clock_timestamp())
            )
            touched = func.coalesce(s.runs.c.updated_at, s.runs.c.created_at)
            waiting_reason = case(
                (
                    s.runs.c.status == "paused",
                    func.coalesce(s.run_async_state.c.waiting_reason, s.runs.c.reason),
                ),
                else_=s.runs.c.reason,
            )
            aggregate = func.json_group_array if self.store.sqlite else func.json_agg
            keys = (
                select(aggregate(s.tool_executions.c.key))
                .where(
                    s.tool_executions.c.run_id == s.runs.c.id,
                    s.tool_executions.c.status.in_(["running", "uncertain"]),
                )
                .correlate(s.runs)
                .scalar_subquery()
            )
            count = (
                select(func.count())
                .select_from(s.tool_executions)
                .where(s.tool_executions.c.run_id == s.runs.c.id)
                .correlate(s.runs)
                .scalar_subquery()
            )
            statement = (
                select(
                    s.runs.c.conversation_id,
                    s.runs.c.id.label("run_id"),
                    s.conversations.c.owner_id,
                    s.runs.c.status.label("state"),
                    waiting_reason.label("reason"),
                    (now - touched).label("age_seconds"),
                    keys.label("execution_keys"),
                    count.label("tool_count"),
                )
                .select_from(
                    s.runs.join(
                        s.conversations, s.runs.c.conversation_id == s.conversations.c.id
                    ).outerjoin(s.run_async_state, s.run_async_state.c.run_id == s.runs.c.id)
                )
                .where(
                    s.runs.c.status.in_([state] if state else ATTENTION_STATES),
                    s.conversations.c.status != "deleting",
                    isolation.clause(self.store) if not all_partitions else true(),
                )
            )
            if reason is not None:
                statement = statement.where(waiting_reason == reason)
            if older_than_seconds is not None:
                statement = statement.where(touched <= now - older_than_seconds)
            if owner_id is not None:
                statement = statement.where(s.conversations.c.owner_id == owner_id)
            rows = []
            for row in conn.execute(
                statement.order_by(touched, s.runs.c.id).limit(limit)
            ).mappings():
                value = dict(row)
                encoded = value["execution_keys"]
                value["execution_keys"] = sorted(
                    json.loads(encoded) if isinstance(encoded, str) else encoded or []
                )
                value["age_seconds"] = round(max(0, float(value["age_seconds"])), 3)
                rows.append(value)
            return rows

        return await self.store.call(query, write=False)
