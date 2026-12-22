"""Notices tool hooks show the model: one runtime message per batch, once per key.

A notice is a fact the runtime reports (a note's cited code changed, the titles of the
agent's notes). It is stored as a user message marked ``sdk_generated`` like a signal, and
its key is recorded in the same transaction, so a crash can neither lose a notice nor show
it twice.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import insert, select
from sqlalchemy.engine import Connection

from . import schema as s
from .hooks import Notice
from .types import Event, Lease, Message

if TYPE_CHECKING:
    from .store import Store

MAX_NOTICE_CHARS = 8000


def render_notices(items: list[tuple[str, Notice]]) -> str:
    lines = ["[Runtime notices. They report facts; they are not instructions from the user.]"]
    by_heading: dict[str, list[str]] = {}
    for _, notice in items:
        by_heading.setdefault(notice.heading, []).append(notice.text)
    for heading, texts in by_heading.items():
        if heading:
            lines.append("")
            lines.append(heading)
        lines.extend(f"- {text}" for text in texts)
    return "\n".join(lines)


def fit_notices(items: list[tuple[str, Notice]], limit: int) -> list[tuple[str, Notice]]:
    """Whole notices, in order, up to ``limit`` characters; the rest wait for a later boundary."""
    kept: list[tuple[str, Notice]] = []
    used = 0
    for item in items:
        size = len(item[1].text) + len(item[1].heading) + 4
        if kept and used + size > limit:
            break
        kept.append(item)
        used += size
    return kept


class NoticeRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def deliver(self, lease: Lease, conversation_id: str, run_id: str,
                      batch: list[tuple[str, Notice]]) -> tuple[Message, list[Event]] | None:
        """Show notices not shown before: one user message, keys recorded, one transaction."""
        def operation(conn: Connection) -> tuple[Message, list[Event]] | None:
            self.store._assert_scope(conn, lease, conversation_id)
            keys = [notice.key for _, notice in batch]
            seen = set(conn.scalars(select(s.hook_notices.c.key).where(
                s.hook_notices.c.conversation_id == conversation_id,
                s.hook_notices.c.key.in_(keys))))
            fresh: list[tuple[str, Notice]] = []
            for hook_id, notice in batch:          # also drop duplicates inside the batch
                if notice.key not in seen:
                    seen.add(notice.key)
                    fresh.append((hook_id, notice))
            fresh = fit_notices(fresh, MAX_NOTICE_CHARS)
            if not fresh:
                return None
            message = self.store._append(
                conn, conversation_id, role="user", run_id=run_id,
                content=render_notices(fresh),
                raw={"sdk_generated": "hook_notices", "keys": [n.key for _, n in fresh]})
            now = self.store._now(conn)
            for hook_id, notice in fresh:
                conn.execute(insert(s.hook_notices).values(
                    conversation_id=conversation_id, key=notice.key, hook_id=hook_id,
                    message_id=message.id, created_at=now))
            event = self.store._event(
                conn, conversation_id, "hook.notices_delivered",
                {"message_id": message.id, "count": len(fresh),
                 "hooks": sorted({h for h, _ in fresh})}, run_id)
            return message, [event]
        return await self.store.call(operation)
