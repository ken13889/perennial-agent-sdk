"""The one-time pass that writes the beats of history archived before revision 26.

The 25 -> 26 upgrade moves hot messages onto timelines. Messages already in archive
segments keep the model's view unchanged (a segment holds it in the same shape), but their
user turns and answers have no beats yet, and writing them needs the blob store, which an
SQL upgrade step cannot read. The upgrade therefore records
``sdk_state.history_migrated_at = NULL`` when message segments exist, the SDK refuses to
start until this pass has run, and ``perennial-agent manage migrate-history`` runs it.

Every conversation is handled in its own transaction and the pass can be repeated: a
position that already has a beat is left alone.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update

from . import history
from . import schema as s
from .errors import ConfigurationError

if TYPE_CHECKING:
    from .store import Store


@dataclass
class HistoryReport:
    conversations: int = 0
    beats: int = 0
    done: bool = False

    def as_dict(self) -> dict[str, object]:
        return {"conversations": self.conversations, "beats": self.beats, "done": self.done}


async def history_migrated(store: Store) -> bool:
    return await store.call(lambda conn: conn.scalar(
        select(s.sdk_state.c.history_migrated_at).where(s.sdk_state.c.id == 1)) is not None, write=False)


async def require_history(store: Store) -> None:
    if not await history_migrated(store):
        raise ConfigurationError(
            "This database holds history archived before revision 26. Stop every SDK process and "
            "run `perennial-agent manage migrate-history` once.")


async def migrate_history(store: Store) -> HistoryReport:
    """Write the beats of archived user turns and answers. ``store.archive_reader`` must
    read the archive."""
    report = HistoryReport()
    # Only conversations that own message segments: a fork's watermark covers the positions
    # it inherits, which its parent holds.
    segment = s.archive_segments
    conversations = await store.call(lambda conn: [dict(r) for r in conn.execute(
        select(s.conversations.c.id, s.conversations.c.timeline_id, func.max(segment.c.last_id).label("last"))
        .select_from(s.conversations.join(segment, segment.c.conversation_id == s.conversations.c.id))
        .where(segment.c.stream == "messages")
        .group_by(s.conversations.c.id, s.conversations.c.timeline_id)
        .order_by(s.conversations.c.id)).mappings()], write=False)
    for conversation in conversations:
        cid, timeline_id = conversation["id"], conversation["timeline_id"]
        def parent_until(conn: Any, cid: str = cid) -> Any:
            return conn.scalar(select(s.conversations.c.parent_until).where(
                s.conversations.c.id == cid))
        first = await store.call(parent_until, write=False)
        rows = await store._history_rows_single(cid, "messages", int(first or 0) + 1, int(conversation["last"]))

        def write(conn, rows=rows, cid=cid, timeline_id=timeline_id) -> int:
            runs = conn.execute(select(s.runs.c.input_message_id, s.runs.c.final_message_id, s.runs.c.status)
                                .where(s.runs.c.conversation_id == cid)).mappings().all()
            inputs = {int(r["input_message_id"]) for r in runs if r["input_message_id"] is not None}
            finals = {int(r["final_message_id"]) for r in runs
                      if r["final_message_id"] is not None and r["status"] == "completed"}
            written = 0
            for row in rows:
                seq = int(row["id"])
                if conn.scalar(select(func.count()).select_from(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == seq)):
                    continue
                if row["role"] == "user" and seq in inputs:
                    files = []
                    if row["attachments"]:
                        found = {f["id"]: dict(f) for f in conn.execute(select(s.files).where(
                            s.files.c.id.in_(list(row["attachments"])))).mappings()}
                        files = [found[f] for f in row["attachments"] if f in found]
                    written += history.write_beat(conn, timeline_id, seq, "user", row["content"], files,
                                                  float(row["created_at"]))
                elif row["role"] == "assistant" and seq in finals and not row["tool_calls"]:
                    written += history.write_beat(conn, timeline_id, seq, "model", row["content"], [],
                                                  float(row["created_at"]))
            return written
        report.beats += await store.call(write)
        report.conversations += 1
    await store.call(lambda conn: conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(
        history_migrated_at=time.time())))
    report.done = True
    return report
