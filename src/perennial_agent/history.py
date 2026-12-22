"""A conversation's history on its timeline.

Every turn of a conversation takes a position, the ``seq`` of the conversation's timeline.
A position holds a beat (what a user sees: the user's turns and the final answers), a run
item (what only a model run needs: assistant turns with tool calls, tool results,
SDK-generated data messages), or both: at a beat's position the item keeps the run detail
(the run, reasoning, provider output) and the beat keeps the text and files. Beats and
items share one counter, so a position is the address of any turn: compaction coverage,
checkpoints, archive watermarks, the search index and tool executions all use it.

The model's view of a position is a :class:`~perennial_agent.types.Message`; it is built
here from the beat and the item and never stored.

These are connection-level helpers for the store; they do not check leases or scopes.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection

from . import schema as s
from .steps import MAX_STEPS
from .timeline import _ID, MAX_TEXT_CHARS, Part, Timelines, _pack, _unpack
from .types import MAX_RESULT_REFERS as MAX_RELATIONS

JSON = dict[str, Any]

# The raw marker of the run item ``answer()`` adds at the host's own turn.
HOST_TURN = "host_turn"

# How a beat's author maps to a model role, for beats a host wrote itself.
_ROLES = {"user": "user", "model": "assistant", "system": "user", "tool": "user"}


def timeline_id_for(conversation_id: str) -> str:
    """The id of a new conversation's timeline: ``conv-<conversation id>``, or a digest
    when that is not a valid timeline id."""
    candidate = "conv-" + conversation_id
    if _ID.match(candidate):
        return candidate
    return "conv-" + hashlib.sha256(conversation_id.encode()).hexdigest()[:48]


def create_timeline(conn: Connection, *, timeline_id: str, owner_id: str, conversation_id: str, now: float,
                    parent: tuple[str, int] | None = None) -> None:
    """The timeline of a new conversation; with ``parent`` (timeline, position), a fork
    that continues the parent's positions up to that one."""
    parent_id, parent_seq = parent if parent is not None else (None, None)
    conn.execute(insert(s.timelines).values(
        id=timeline_id, owner_id=owner_id, kind="multi", conversation_id=conversation_id,
        parent_id=parent_id, parent_seq=parent_seq, link="fork" if parent is not None else None,
        root_id=None, head_id=None, title=None, state="open", settings={},
        next_seq=(parent_seq or 0) + 1, revision=1, created_at=now, closed_at=None))


def adoptable(timeline: Any, conversation_id: str, owner_id: str) -> bool:
    """Whether an existing timeline is the one a host created for this conversation
    (``Timelines.create(..., conversation_id=...)`` by the same owner, not a fork or a
    session), so the conversation adopts it instead of creating its own."""
    return (timeline["conversation_id"] == conversation_id and timeline["owner_id"] == owner_id
            and timeline["parent_id"] is None and timeline["link"] is None)


def next_position(conn: Connection, timeline_id: str) -> int:
    """The position the next turn will take (``last position + 1``)."""
    value = conn.scalar(select(s.timelines.c.next_seq).where(s.timelines.c.id == timeline_id))
    if value is None:
        raise KeyError("Unknown conversation")
    return int(value)


def _take_position(conn: Connection, timeline_id: str) -> int:
    seq = conn.scalar(update(s.timelines).where(s.timelines.c.id == timeline_id).values(
        next_seq=s.timelines.c.next_seq + 1).returning(s.timelines.c.next_seq))
    if seq is None:
        raise KeyError("Unknown conversation")
    return int(seq) - 1


def _media_part(file: JSON) -> Part:
    media_type = str(file["media_type"])
    kind = "image" if media_type.startswith("image/") else "audio" if media_type.startswith("audio/") else "file"
    return Part(kind, file_id=str(file["id"]), media_type=media_type, name=file.get("filename"),
                size=int(file["byte_size"]))


def _insert_beat(conn: Connection, timeline_id: str, seq: int, actor_type: str, parts: tuple[Part, ...],
                 now: float, *, client_ref: str | None = None, refers: Iterable[str] = ()) -> None:
    stored, text = _pack(parts)
    conn.execute(insert(s.timeline_beats).values(
        timeline_id=timeline_id, seq=seq, kind="message", actor_type=actor_type, actor_id=None,
        parts=stored, relations=[{"type": "refers", "ref": ref} for ref in refers], text=text, state="complete", error=None, meta=None,
        client_ref=client_ref, occurred_at=now, created_at=now, revision=Timelines._bump(conn, timeline_id)))


def write_beat(conn: Connection, timeline_id: str, seq: int, actor_type: str, text: str, files: list[JSON],
               occurred_at: float) -> int:
    """A beat for an existing position whose turn was written before beats held it (the
    history migration). Returns 0 when the text does not fit in a beat."""
    if len(text) > MAX_TEXT_CHARS:
        return 0
    parts = ((Part.of_text(text),) if text or not files else ()) + tuple(_media_part(f) for f in files)
    _insert_beat(conn, timeline_id, seq, actor_type, parts, occurred_at)
    return 1


def append(conn: Connection, *, conversation_id: str, timeline_id: str, now: float, role: str,
           content: str = "", reasoning: str = "", tool_calls: list[JSON] | None = None,
           tool_call_id: str | None = None, name: str | None = None, raw: JSON | None = None,
           run_id: str | None = None, finish_reason: str | None = None,
           files: Iterable[JSON] = (), user_turn: bool = False) -> JSON:
    """Take the next position. A user's turn (``user_turn``) is a user beat with its text
    and files, plus an item with its run detail; anything else is an item only, until
    :func:`publish_answer` makes a final answer a beat."""
    seq = _take_position(conn, timeline_id)
    files = list(files)
    beat = user_turn and len(content) <= MAX_TEXT_CHARS
    if beat:
        parts = ((Part.of_text(content),) if content or not files else ()) + tuple(_media_part(f) for f in files)
        _insert_beat(conn, timeline_id, seq, "user", parts, now)
    item = dict(timeline_id=timeline_id, seq=seq, conversation_id=conversation_id, run_id=run_id, role=role,
                finish_reason=finish_reason, content="" if beat else content, reasoning=reasoning,
                tool_calls=tool_calls or [], tool_call_id=tool_call_id, name=name, raw=raw or {}, created_at=now)
    conn.execute(insert(s.run_items).values(**item))
    return message_row(item, None, conversation_id=conversation_id,
                       content=content, attachments=[str(f["id"]) for f in files])


def publish_answer(conn: Connection, timeline_id: str, seq: int, now: float,
                   tool_kinds: Mapping[str, str] | None = None) -> bool:
    """Make the final answer at ``seq`` a beat the user sees: its text moves from the run
    item to a model beat. False when there is nothing to publish (no text, already a
    beat, or longer than a beat holds)."""
    item = conn.execute(select(s.run_items).where(
        s.run_items.c.timeline_id == timeline_id, s.run_items.c.seq == seq)).mappings().first()
    if item is None or item["role"] != "assistant" or item["tool_calls"] or not item["content"] \
            or len(item["content"]) > MAX_TEXT_CHARS:
        return False
    if conn.scalar(select(s.timeline_beats.c.seq).where(
            s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == seq)) is not None:
        return False
    parts: tuple[Part, ...] = (Part.of_text(item["content"]),)
    steps = run_steps(conn, timeline_id, item["run_id"], tool_kinds or {}) if item["run_id"] else []
    if steps:
        parts += (Part("data", data={"steps": steps}),)
    refers = run_refers(conn, timeline_id, item["run_id"]) if item["run_id"] else []
    _insert_beat(conn, timeline_id, seq, "model", parts, now, refers=refers)
    conn.execute(update(s.run_items).where(
        s.run_items.c.timeline_id == timeline_id, s.run_items.c.seq == seq).values(content=""))
    return True


def run_refers(conn: Connection, timeline_id: str, run_id: str) -> list[str]:
    """The host records the run's tool replies named (``ToolResult.refers``), in order,
    at most as many as a beat's relations."""
    refers: dict[str, None] = {}
    for raw in conn.scalars(select(s.run_items.c.raw).where(
            s.run_items.c.timeline_id == timeline_id, s.run_items.c.run_id == run_id,
            s.run_items.c.role == "tool").order_by(s.run_items.c.seq)):
        for ref in (raw or {}).get("refers") or []:
            refers[str(ref)] = None
    return list(refers)[:MAX_RELATIONS]


def run_steps(conn: Connection, timeline_id: str, run_id: str,
              tool_kinds: Mapping[str, str] | None = None) -> list[JSON]:
    """The tool steps of a run, in call order: tool, its kind, the model's reason, the
    outcome and, when the tool's reply had one, its card."""
    calls = conn.execute(select(s.tool_executions.c.name, s.tool_executions.c.step_reason,
                                s.tool_executions.c.status, s.tool_executions.c.result_message_id)
                         .where(s.tool_executions.c.run_id == run_id)
                         .order_by(s.tool_executions.c.assistant_message_id, s.tool_executions.c.ordinal)
                         .limit(MAX_STEPS)).mappings().all()
    results = [int(c["result_message_id"]) for c in calls if c["result_message_id"] is not None]
    replies = {int(r["seq"]): r["raw"] or {} for r in conn.execute(select(
        s.run_items.c.seq, s.run_items.c.raw).where(
        s.run_items.c.timeline_id == timeline_id, s.run_items.c.seq.in_(results))).mappings()
    } if results else {}
    failed = {seq for seq, raw in replies.items() if raw.get("is_error")}
    steps = []
    for call in calls:
        state = call["status"]
        if state == "completed":
            state = "failed" if call["result_message_id"] is not None and int(call["result_message_id"]) in failed                 else "done"
        card = replies.get(int(call["result_message_id"] or 0), {}).get("card")
        steps.append({"tool": call["name"], "kind": (tool_kinds or {}).get(call["name"], "tool"),
                      "reason": call["step_reason"], "state": state,
                      **({"card": card} if card else {})})
    return steps


def message_row(item: Any, beat: Any, *, conversation_id: str, content: str | None = None,
                attachments: list[str] | None = None) -> JSON:
    """The model's view of one position, as a ``Message`` row."""
    if beat is not None:
        parts = _unpack(list(beat["parts"]), str(beat["text"]))
        text = "\n".join(p.text or "" for p in parts if p.type == "text")
        files = [p.file_id for p in parts if p.file_id is not None]
    else:
        text, files = "", []
    if content is not None:
        text = content
    if attachments is not None:
        files = attachments
    if item is None:
        return dict(conversation_id=conversation_id, id=int(beat["seq"]), run_id=None,
                    role=_ROLES.get(str(beat["actor_type"]), "user"), finish_reason=None, content=text,
                    reasoning="", tool_calls=[], tool_call_id=None, name=None, raw={}, attachments=files,
                    created_at=float(beat["created_at"]))
    return dict(conversation_id=conversation_id, id=int(item["seq"]), run_id=item["run_id"], role=item["role"],
                finish_reason=item["finish_reason"], content=text if beat is not None or content is not None
                else item["content"], reasoning=item["reasoning"], tool_calls=list(item["tool_calls"] or []),
                tool_call_id=item["tool_call_id"], name=item["name"], raw=dict(item["raw"] or {}),
                attachments=files, created_at=float(item["created_at"]))


def is_host_beat(item: Any, beat: Any) -> bool:
    """A beat the host wrote itself: no run item, or the input item of ``answer()``."""
    return beat is not None and (item is None or bool((item["raw"] or {}).get(HOST_TURN)))


def host_view(beat: Any, derived: dict[tuple[int, str], str],
              sessions: dict[str, Any]) -> tuple[str, list[str]]:
    """A host beat as the model reads it, like a projection: its text, the transcript,
    description or extracted text of its media, a merged call as its summary. Images
    stay attachments too, for an endpoint that can view them; a voice note's audio does
    not when its spoken text is there."""
    from .projection import _session_text
    from .timeline import render_part_text
    parts = _unpack(list(beat["parts"]), str(beat["text"]))
    if beat["kind"] == "session":
        session = next((r.get("timeline_id") for r in beat["relations"] or []
                        if r.get("type") == "session"), None)
        return _session_text(sessions.get(session or ""), "model"), []
    spoken = any(p.type == "text" and p.spoken for p in parts)
    texts: list[str] = []
    files: list[str] = []
    for index, part in enumerate(parts):
        if part.type == "data" or (part.type == "audio" and spoken):
            continue
        if part.type == "text":
            texts.append(part.text or "")
            continue
        if part.type == "image" and part.file_id:
            files.append(part.file_id)
        kind = {"audio": "transcript", "image": "description", "file": "extraction"}.get(part.type)
        texts.append(render_part_text(part, derived.get((index, kind)) if kind else None))
    return "\n".join(t for t in texts if t).strip(), files


def rows(conn: Connection, *, conversation_id: str, timeline_id: str, start: int, stop: int) -> list[JSON]:
    """The hot positions ``start..stop`` of one timeline, in order. A host beat is
    rendered by :func:`host_view`; one the host failed (and so never answered) keeps its
    position but is hidden from the model's context."""
    if stop < start:
        return []
    items = {int(r["seq"]): r for r in conn.execute(select(s.run_items).where(
        s.run_items.c.timeline_id == timeline_id, s.run_items.c.seq >= start, s.run_items.c.seq <= stop,
    )).mappings()}
    beats = {int(r["seq"]): r for r in conn.execute(select(s.timeline_beats).where(
        s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq >= start,
        s.timeline_beats.c.seq <= stop)).mappings()}
    hosted = {seq for seq, beat in beats.items() if is_host_beat(items.get(seq), beat)}
    derived: dict[int, dict[tuple[int, str], str]] = {}
    sessions: dict[str, Any] = {}
    if hosted:
        d = s.timeline_derivations
        for r in conn.execute(select(d.c.seq, d.c.part, d.c.kind, d.c.text).where(
                d.c.timeline_id == timeline_id, d.c.seq.in_(sorted(hosted)), d.c.state == "ready",
                d.c.kind.in_(("transcript", "description", "extraction")))):
            if r.text:
                derived.setdefault(int(r.seq), {})[(int(r.part), str(r.kind))] = str(r.text)
        session_ids = [rel.get("timeline_id") for seq in hosted if beats[seq]["kind"] == "session"
                       for rel in beats[seq]["relations"] or [] if rel.get("type") == "session"]
        sessions = Timelines._sessions(conn, [x for x in session_ids if x])
    out = []
    for seq in sorted(items.keys() | beats.keys()):
        item, beat = items.get(seq), beats.get(seq)
        if seq in hosted:
            beat = beats[seq]
            text, files = host_view(beat, derived.get(seq, {}), sessions)
            row = message_row(item, beat, conversation_id=conversation_id, content=text,
                              attachments=files)
            row["raw"] = {**row["raw"], HOST_TURN: True,
                          **({"context_hidden": True} if beat["state"] == "failed" else {})}
            out.append(row)
            continue
        out.append(message_row(item, beat, conversation_id=conversation_id))
    return out


def row_at(conn: Connection, *, conversation_id: str, timeline_id: str, seq: int) -> JSON | None:
    found = rows(conn, conversation_id=conversation_id, timeline_id=timeline_id, start=seq, stop=seq)
    return found[0] if found else None
