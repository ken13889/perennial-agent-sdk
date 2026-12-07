"""The 25 -> 26 step: an SDK conversation's history moves onto its timeline.

Upgrade steps never build tables from the packaged schema (a later revision changes it),
so the tables this step reads and writes are spelled out here as revision 25 and 26 had
them.

Each conversation gets a timeline (``conv-<id>``; a digest id when that is taken or not a
valid id), a fork one that continues its parent's timeline. Every hot message takes the
same position (``seq`` = message id):

* the input of a run becomes a user beat with its text and files, plus a run item with its
  run detail;
* the final message of a completed run becomes a model beat with its text, plus a run
  item with its run detail;
* every other message becomes a run item.

The model's view rebuilt from beats and items must equal every message exactly, or the
step fails and nothing changes. Messages already in archive segments need no change: a
segment holds the model's view in the same shape. Their beats need the blob store and are
written by ``manage migrate-history``.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Float,
    ForeignKey,
    Index,
    MetaData,
    String,
    Table,
    Text,
    column,
    insert,
    select,
    table,
    update,
)
from sqlalchemy.engine import Connection

metadata = MetaData()

# Referenced by run_items' foreign keys; only the key columns matter here.
Table("runs", metadata, Column("id", String(36), primary_key=True))
Table("timelines", metadata, Column("id", String(128), primary_key=True))

run_items = Table(
    "run_items", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("conversation_id", String(128), nullable=False),
    Column("run_id", ForeignKey("runs.id")),
    Column("role", String(16), nullable=False),
    Column("finish_reason", String(30)),
    Column("content", Text, nullable=False),
    Column("reasoning", Text, nullable=False),
    Column("tool_calls", JSON, nullable=False),
    Column("tool_call_id", String(256)),
    Column("name", String(256)),
    Column("raw", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)
Index("ix_run_items_run", run_items.c.run_id)

_messages = table(
    "messages", column("conversation_id"), column("id"), column("run_id"), column("role"),
    column("finish_reason"), column("content"), column("reasoning"), column("tool_calls", JSON),
    column("tool_call_id"), column("name"), column("raw", JSON), column("attachments", JSON),
    column("created_at"))
_conversations = table("conversations", column("id"), column("owner_id"), column("parent_id"),
                       column("parent_until"), column("next_message_id"), column("timeline_id"),
                       column("created_at"))
_runs = table("runs", column("id"), column("conversation_id"), column("status"),
              column("input_message_id"), column("final_message_id"))
_timelines = table("timelines", column("id"), column("owner_id"), column("kind"), column("conversation_id"),
                   column("parent_id"), column("parent_seq"), column("link"), column("root_id"),
                   column("head_id"), column("title"), column("state"), column("settings", JSON),
                   column("next_seq"), column("revision"), column("created_at"), column("closed_at"))
_beats = table("timeline_beats", column("timeline_id"), column("seq"), column("kind"), column("actor_type"),
               column("actor_id"), column("parts", JSON), column("relations", JSON), column("text"),
               column("state"), column("error"), column("meta", JSON), column("client_ref"),
               column("occurred_at"), column("created_at"), column("revision"))
_files = table("files", column("id"), column("media_type"), column("filename"), column("byte_size"))

_ID = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
# Revision 26's limit on a beat's text: a longer answer stays a run item only.
_MAX_TEXT = 200_000
_PAGE = 1000


def _timeline_id(conn: Connection, conversation_id: str) -> str:
    candidate = "conv-" + conversation_id
    if _ID.match(candidate) and conn.scalar(select(_timelines.c.id).where(_timelines.c.id == candidate)) is None:
        return candidate
    salt = ""
    while True:
        candidate = "conv-" + hashlib.sha256((conversation_id + salt).encode()).hexdigest()[:48]
        if conn.scalar(select(_timelines.c.id).where(_timelines.c.id == candidate)) is None:
            return candidate
        salt += "+"


def _parents_first(conn: Connection) -> list[Any]:
    rows = {r["id"]: r for r in conn.execute(select(_conversations)).mappings()}
    ordered: list[Any] = []
    placed: set[str] = set()

    def place(cid: str, seen: frozenset[str]) -> None:
        if cid in placed or cid in seen:
            return
        parent = rows[cid]["parent_id"]
        if parent is not None and parent in rows:
            place(parent, seen | {cid})
        placed.add(cid)
        ordered.append(rows[cid])
    for cid in sorted(rows):
        place(cid, frozenset())
    return ordered


def _messages_of(conn: Connection, cid: str) -> Iterator[Any]:
    after = 0
    while True:
        page = list(conn.execute(select(_messages).where(
            _messages.c.conversation_id == cid, _messages.c.id > after).order_by(_messages.c.id)
            .limit(_PAGE)).mappings())
        yield from page
        if len(page) < _PAGE:
            return
        after = int(page[-1]["id"])


def _parts(text: str, files: list[Any]) -> tuple[list[dict[str, Any]], str]:
    """Revision 26's stored parts: a text part keeps its length; its characters are the
    beat's text column."""
    parts: list[dict[str, Any]] = []
    if text or not files:
        parts.append({"type": "text", "chars": len(text)})
    for file in files:
        media_type = str(file["media_type"])
        kind = "image" if media_type.startswith("image/") else "audio" if media_type.startswith("audio/") else "file"
        part = {"type": kind, "file_id": file["id"], "media_type": media_type, "size": int(file["byte_size"])}
        if file["filename"] is not None:
            part["name"] = file["filename"]
        parts.append(part)
    return parts, text


def _view(message: Any, beat_text: str | None, files: list[str] | None) -> dict[str, Any]:
    """The model's view of one position, rebuilt as revision 26 reads it."""
    return {"role": message["role"], "content": beat_text if beat_text is not None else message["content"],
            "attachments": files if files is not None else []}


def convert(conn: Connection) -> dict[str, int]:
    finals = {}
    inputs = {}
    for run in conn.execute(select(_runs)).mappings():
        if run["input_message_id"] is not None:
            inputs[(run["conversation_id"], int(run["input_message_id"]))] = run["id"]
        if run["status"] == "completed" and run["final_message_id"] is not None:
            finals[(run["conversation_id"], int(run["final_message_id"]))] = run["id"]
    counts = {"conversations": 0, "beats": 0, "items": 0}
    timeline_of: dict[str, str] = {}
    for conversation in _parents_first(conn):
        cid = conversation["id"]
        timeline_id = _timeline_id(conn, cid)
        timeline_of[cid] = timeline_id
        fork = conversation["parent_id"] is not None and conversation["parent_id"] in timeline_of
        conn.execute(insert(_timelines).values(
            id=timeline_id, owner_id=conversation["owner_id"], kind="multi", conversation_id=cid,
            parent_id=timeline_of[conversation["parent_id"]] if fork else None,
            parent_seq=int(conversation["parent_until"]) if fork else None, link="fork" if fork else None,
            root_id=None, head_id=None, title=None, state="open", settings={},
            next_seq=int(conversation["next_message_id"]), revision=1,
            created_at=float(conversation["created_at"]), closed_at=None))
        conn.execute(update(_conversations).where(_conversations.c.id == cid).values(timeline_id=timeline_id))
        revision = 1
        for message in _messages_of(conn, cid):
            seq = int(message["id"])
            files: list[Any] = []
            if message["attachments"]:
                found = {f["id"]: f for f in conn.execute(select(_files).where(
                    _files.c.id.in_(list(message["attachments"])))).mappings()}
                files = [found[f] for f in message["attachments"] if f in found]
            user_turn = message["role"] == "user" and (cid, seq) in inputs and len(message["content"]) <= _MAX_TEXT \
                and len(files) == len(message["attachments"] or [])
            answer = message["role"] == "assistant" and (cid, seq) in finals and not message["tool_calls"] \
                and message["content"] and len(message["content"]) <= _MAX_TEXT
            beat = user_turn or answer
            if beat:
                revision += 1
                parts, text = _parts(message["content"], files if user_turn else [])
                conn.execute(insert(_beats).values(
                    timeline_id=timeline_id, seq=seq, kind="message", actor_type="user" if user_turn else "model",
                    actor_id=None, parts=parts, relations=[], text=text, state="complete", error=None, meta=None,
                    client_ref=None, occurred_at=float(message["created_at"]),
                    created_at=float(message["created_at"]), revision=revision))
                counts["beats"] += 1
            conn.execute(insert(run_items).values(
                timeline_id=timeline_id, seq=seq, conversation_id=cid, run_id=message["run_id"],
                role=message["role"], finish_reason=message["finish_reason"],
                content="" if beat else message["content"], reasoning=message["reasoning"],
                tool_calls=message["tool_calls"] or [], tool_call_id=message["tool_call_id"],
                name=message["name"], raw=message["raw"] or {}, created_at=float(message["created_at"])))
            counts["items"] += 1
            # Verify the position as revision 26 will read it.
            item = conn.execute(select(run_items.c.content, run_items.c.role).where(
                run_items.c.timeline_id == timeline_id, run_items.c.seq == seq)).mappings().one()
            stored = conn.execute(select(_beats.c.text, _beats.c.parts).where(
                _beats.c.timeline_id == timeline_id, _beats.c.seq == seq)).mappings().first()
            beat_files = [p["file_id"] for p in stored["parts"] if "file_id" in p] if stored else None
            rebuilt = _view({"role": item["role"], "content": item["content"]},
                            stored["text"] if stored else None, beat_files)
            if rebuilt != _view(message, None, list(message["attachments"] or [])):
                raise ValueError(f"conversation {cid!r} position {seq} does not convert exactly")
        conn.execute(update(_timelines).where(_timelines.c.id == timeline_id).values(revision=revision))
        counts["conversations"] += 1
    return counts
