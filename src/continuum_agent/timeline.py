"""Multimodal conversation timelines: ordered beats, sessions and derivations.

See ``docs/multimodal-conversations.md``. A timeline is owner-scoped: every method of
:class:`OwnerTimelines` checks ownership first, and a timeline that belongs to someone
else is indistinguishable from one that does not exist.
"""
from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import and_, delete, func, insert, or_, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import schema as s
from .scopes import validate_owner_id
from .types import JSON

if TYPE_CHECKING:
    from .store import Store

TimelineKind = Literal["text", "speech", "multi"]
ActorType = Literal["user", "model", "system", "tool"]
BeatKind = Literal["message", "session", "tool", "notice"]
DerivationKind = Literal["transcript", "description", "summary_short", "summary_detailed", "briefing"]

TIMELINE_KINDS = frozenset({"text", "speech", "multi"})
ACTOR_TYPES = frozenset({"user", "model", "system", "tool"})
BEAT_KINDS = frozenset({"message", "session", "tool", "notice"})
PART_TYPES = frozenset({"text", "audio", "image", "file", "data"})
MEDIA_PARTS = frozenset({"audio", "image", "file"})
RELATION_TYPES = frozenset({"reply_to", "references", "session"})
DERIVATION_KINDS = frozenset({"transcript", "description", "summary_short", "summary_detailed", "briefing"})
DERIVATION_STATES = frozenset({"pending", "running", "ready", "failed"})
# Derivations a closed session needs. Its transcript is assembled without a model.
SESSION_SUMMARIES = ("summary_short", "summary_detailed")

MAX_PARTS = 32
MAX_TEXT_CHARS = 200_000
MAX_DATA_CHARS = 20_000
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
# A host-owned media reference, for bytes kept by the application (for example in its own
# encrypted object store). Only the reference is stored; the host resolves it.
_URI = re.compile(r"^[a-z][a-z0-9+.-]{0,31}:[^\s]{1,480}$")
MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")


class UnknownTimeline(LookupError):
    """The timeline does not exist or belongs to another owner."""


class TimelineClosed(RuntimeError):
    """A closed timeline accepts no new beats."""


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise ValueError(f"{what} must be 1-128 characters of letters, digits and . _ : @ -")
    return value


@dataclass(frozen=True, slots=True)
class Part:
    """One piece of a beat.

    A media part references either a ready SDK file of the timeline's owner (``file_id``)
    or bytes the host keeps itself (``uri``, such as ``relay-artifact:<id>``, with its
    ``media_type``). Bytes never enter the timeline tables. A ``text`` part with
    ``spoken=True`` is a transcript of speech, for example one call turn whose audio was
    not kept.
    """

    type: str
    text: str | None = None
    file_id: str | None = None
    media_type: str | None = None
    name: str | None = None
    data: JSON | None = None
    spoken: bool = False
    duration_ms: int | None = None
    uri: str | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        if self.type not in PART_TYPES:
            raise ValueError(f"Part type must be one of {sorted(PART_TYPES)}")
        if self.type == "text":
            if not isinstance(self.text, str) or len(self.text) > MAX_TEXT_CHARS:
                raise ValueError(f"A text part needs text of at most {MAX_TEXT_CHARS} characters")
        elif self.type in MEDIA_PARTS:
            if (self.file_id is None) == (self.uri is None):
                raise ValueError(f"A {self.type} part needs exactly one of file_id or uri")
            if self.file_id is not None and (not isinstance(self.file_id, str) or not 0 < len(self.file_id) <= 64):
                raise ValueError("file_id is 1-64 characters")
            if self.uri is not None:
                if not isinstance(self.uri, str) or not _URI.match(self.uri):
                    raise ValueError("uri must be scheme:reference without spaces, at most 512 characters")
                if not isinstance(self.media_type, str) or not MEDIA_TYPE.match(self.media_type):
                    raise ValueError("A uri part needs its media_type")
        elif not isinstance(self.data, dict):
            raise ValueError("A data part needs a JSON object")
        if self.type not in MEDIA_PARTS and (self.file_id or self.uri or self.size is not None):
            raise ValueError("Only media parts reference files")
        if self.name is not None and (not isinstance(self.name, str) or len(self.name) > 255):
            raise ValueError("name is at most 255 characters")
        if self.size is not None and (not isinstance(self.size, int) or self.size < 0):
            raise ValueError("size must be a non-negative integer")
        if self.spoken and self.type != "text":
            raise ValueError("Only a text part can be spoken")
        if self.duration_ms is not None and (not isinstance(self.duration_ms, int) or self.duration_ms < 0):
            raise ValueError("duration_ms must be a non-negative integer")

    @classmethod
    def of_text(cls, text: str, *, spoken: bool = False) -> Part:
        return cls("text", text=text, spoken=spoken)

    @classmethod
    def media(cls, type: str, ref: str, *, media_type: str | None = None, name: str | None = None,
              size: int | None = None, duration_ms: int | None = None) -> Part:
        """A media part from a :class:`FileStore` reference: a ``scheme:`` reference is a
        host URI, anything else an SDK file id."""
        if ":" in ref:
            return cls(type, uri=ref, media_type=media_type, name=name, size=size, duration_ms=duration_ms)
        return cls(type, file_id=ref, media_type=media_type, name=name, size=size, duration_ms=duration_ms)

    @property
    def ref(self) -> str | None:
        return self.file_id or self.uri

    def to_json(self) -> JSON:
        """The stored form. A text part keeps only its length: its characters live once,
        in the beat's text column."""
        value: JSON = {"type": self.type}
        if self.type == "text":
            value["chars"] = len(self.text or "")
        for key in ("file_id", "uri", "media_type", "name", "size", "data", "duration_ms"):
            item = getattr(self, key)
            if item is not None:
                value[key] = item
        if self.spoken:
            value["spoken"] = True
        return value

    @classmethod
    def from_json(cls, value: JSON, text: str | None = None) -> Part:
        return cls(type=value["type"], text=text if value["type"] == "text" else None,
                   file_id=value.get("file_id"), media_type=value.get("media_type"), name=value.get("name"),
                   data=value.get("data"), spoken=bool(value.get("spoken", False)),
                   duration_ms=value.get("duration_ms"), uri=value.get("uri"), size=value.get("size"))


def _pack(parts: Sequence[Part]) -> tuple[list[JSON], str]:
    return [p.to_json() for p in parts], _plain_text(parts)


def _unpack(stored: list[JSON], text: str) -> tuple[Part, ...]:
    parts, at = [], 0
    for value in stored:
        piece = None
        if value["type"] == "text":
            size = int(value.get("chars", 0))
            piece, at = text[at:at + size], at + size + 1
        parts.append(Part.from_json(value, piece))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class Relation:
    """``reply_to`` a beat of this timeline, ``references`` a beat of another timeline of
    the same owner, or ``session``: the child timeline a session beat stands for."""

    type: str
    timeline_id: str | None = None
    seq: int | None = None

    def __post_init__(self) -> None:
        if self.type not in RELATION_TYPES:
            raise ValueError(f"Relation type must be one of {sorted(RELATION_TYPES)}")
        if self.type == "reply_to" and (self.seq is None or self.timeline_id is not None):
            raise ValueError("reply_to names a seq of the same timeline")
        if self.type in {"references", "session"} and self.timeline_id is None:
            raise ValueError(f"{self.type} names a timeline")

    def to_json(self) -> JSON:
        return {key: value for key, value in (("type", self.type), ("timeline_id", self.timeline_id),
                                              ("seq", self.seq)) if value is not None}

    @classmethod
    def from_json(cls, value: JSON) -> Relation:
        return cls(value["type"], value.get("timeline_id"), value.get("seq"))


@dataclass(frozen=True, slots=True)
class Beat:
    timeline_id: str
    seq: int
    kind: str
    actor_type: str
    actor_id: str | None
    parts: tuple[Part, ...]
    relations: tuple[Relation, ...]
    text: str
    client_ref: str | None
    message_id: int | None
    occurred_at: float
    created_at: float
    revision: int

    @classmethod
    def from_row(cls, row: Any) -> Beat:
        return cls(row["timeline_id"], int(row["seq"]), row["kind"], row["actor_type"], row["actor_id"],
                   _unpack(row["parts"], row["text"]),
                   tuple(Relation.from_json(r) for r in row["relations"]), row["text"],
                   row["client_ref"], row["message_id"], float(row["occurred_at"]),
                   float(row["created_at"]), int(row["revision"]))

    @property
    def session_id(self) -> str | None:
        for relation in self.relations:
            if relation.type == "session":
                return relation.timeline_id
        return None


@dataclass(frozen=True, slots=True)
class Derivation:
    timeline_id: str
    seq: int
    part: int
    kind: str
    state: str
    text: str | None
    data: JSON | None
    producer: str | None
    version: str | None
    through_seq: int
    attempts: int
    last_error: str | None
    revision: int
    updated_at: float

    @classmethod
    def from_row(cls, row: Any) -> Derivation:
        return cls(row["timeline_id"], int(row["seq"]), int(row["part"]), row["kind"], row["state"],
                   row["text"], row["data"], row["producer"], row["version"], int(row["through_seq"]),
                   int(row["attempts"]), row["last_error"], int(row["revision"]), float(row["updated_at"]))


@dataclass(frozen=True, slots=True)
class TimelineInfo:
    id: str
    owner_id: str
    kind: str
    conversation_id: str | None
    parent_id: str | None
    parent_seq: int | None
    title: str | None
    state: str
    settings: JSON
    next_seq: int
    revision: int
    created_at: float
    closed_at: float | None

    @classmethod
    def from_row(cls, row: Any) -> TimelineInfo:
        return cls(row["id"], row["owner_id"], row["kind"], row["conversation_id"], row["parent_id"],
                   row["parent_seq"], row["title"], row["state"], dict(row["settings"] or {}),
                   int(row["next_seq"]), int(row["revision"]), float(row["created_at"]),
                   None if row["closed_at"] is None else float(row["closed_at"]))

    @property
    def retain_audio(self) -> bool:
        return bool(self.settings.get("retain_audio", False))


@dataclass(frozen=True, slots=True)
class SessionView:
    """What a parent timeline shows for one of its sessions."""

    timeline_id: str
    state: str
    title: str | None
    created_at: float
    closed_at: float | None
    summary_short: str | None
    summary_detailed: str | None


@dataclass(frozen=True, slots=True)
class Changes:
    """Everything that changed after a revision cursor; pass ``revision`` next time."""

    timeline: TimelineInfo
    revision: int
    beats: tuple[Beat, ...]
    derivations: tuple[Derivation, ...]
    sessions: dict[str, SessionView]
    more: bool


@dataclass(frozen=True, slots=True)
class TimelinePage:
    items: tuple[TimelineInfo, ...]
    next_before: str | None


def _encode_cursor(info: TimelineInfo) -> str:
    return f"{info.created_at!r}|{info.id}"


def _decode_cursor(value: str) -> tuple[float, str]:
    try:
        stamp, identifier = value.split("|", 1)
        number = float(stamp)
    except ValueError:
        raise ValueError("Invalid cursor") from None
    if not math.isfinite(number):
        raise ValueError("Invalid cursor")
    return number, _check_id(identifier, "cursor")


@dataclass(frozen=True, slots=True)
class SearchHit:
    timeline_id: str
    seq: int
    source: str          # "beat" or the derivation kind
    snippet: str


@dataclass(frozen=True, slots=True)
class ClaimedDerivation:
    """A leased derivation. Complete or fail it with the same lease token."""

    derivation: Derivation
    owner_id: str
    timeline_kind: str
    lease: str
    beat: Beat | None = None
    extra: JSON = field(default_factory=dict)


def _plain_text(parts: Iterable[Part]) -> str:
    # Empty text parts take part in the join so that _unpack can split by length.
    return "\n".join(p.text or "" for p in parts if p.type == "text")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _snippet(text: str, query: str, width: int = 160) -> str:
    at = text.lower().find(query.lower())
    start = max(0, at - width // 2) if at >= 0 else 0
    piece = text[start:start + width].replace("\n", " ")
    return ("…" if start else "") + piece + ("…" if start + width < len(text) else "")


class Timelines:
    """Access to timelines stored in an SDK database. Use :meth:`as_owner` for every call
    made on behalf of a user; :meth:`claim` and friends serve the derivation worker."""

    def __init__(self, store: Store, *, lease_seconds: float = 120, max_attempts: int = 5,
                 retry_base_seconds: float = 5.0) -> None:
        self.store = store
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds

    def as_owner(self, owner_id: str) -> OwnerTimelines:
        return OwnerTimelines(self, validate_owner_id(owner_id))

    # ------------------------------------------------------------------ helpers
    def _now(self, conn: Connection) -> float:
        return self.store._now(conn)

    def _lock_timeline(self, conn: Connection, timeline_id: str) -> None:
        """Every writer locks the timeline row before its derivation rows (one lock order)."""
        if not self.store.sqlite:
            conn.execute(select(s.timelines.c.id).where(s.timelines.c.id == timeline_id).with_for_update())

    @staticmethod
    def _bump(conn: Connection, timeline_id: str) -> int:
        row = conn.execute(update(s.timelines).where(s.timelines.c.id == timeline_id)
                           .values(revision=s.timelines.c.revision + 1)
                           .returning(s.timelines.c.revision)).first()
        if row is None:
            raise UnknownTimeline(timeline_id)
        return int(row[0])

    def _touch_parent(self, conn: Connection, child: Any) -> None:
        """Mark the parent's session beat changed so the parent's readers re-read it."""
        if child["parent_id"] is None or child["parent_seq"] is None:
            return
        revision = self._bump(conn, child["parent_id"])
        conn.execute(update(s.timeline_beats).where(
            s.timeline_beats.c.timeline_id == child["parent_id"],
            s.timeline_beats.c.seq == child["parent_seq"]).values(revision=revision))

    def _enqueue(self, conn: Connection, timeline_id: str, seq: int, part: int, kind: str, *,
                 now: float, revision: int | None = None, reset: bool = True) -> None:
        if kind not in DERIVATION_KINDS:
            raise ValueError(f"Unknown derivation kind {kind!r}")
        if revision is None:
            revision = self._bump(conn, timeline_id)
        key = and_(s.timeline_derivations.c.timeline_id == timeline_id, s.timeline_derivations.c.seq == seq,
                   s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)
        existing = conn.execute(select(s.timeline_derivations.c.state).where(key)).first()
        if existing is None:
            conn.execute(insert(s.timeline_derivations).values(
                timeline_id=timeline_id, seq=seq, part=part, kind=kind, state="pending",
                through_seq=0, attempts=0, lease_until=0, retry_at=0, revision=revision,
                created_at=now, updated_at=now))
        elif reset and existing[0] in {"ready", "failed"}:
            # Keep the previous text readable while the refresh is pending.
            conn.execute(update(s.timeline_derivations).where(key).values(
                state="pending", attempts=0, retry_at=0, lease_owner=None, lease_until=0,
                last_error=None, revision=revision, updated_at=now))

    def _store_ready(self, conn: Connection, timeline_id: str, seq: int, part: int, kind: str, *,
                     text: str, producer: str, version: str | None, through_seq: int, now: float,
                     data: JSON | None = None) -> int:
        revision = self._bump(conn, timeline_id)
        key = and_(s.timeline_derivations.c.timeline_id == timeline_id, s.timeline_derivations.c.seq == seq,
                   s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)
        values = dict(state="ready", text=text, data=data, producer=producer[:128],
                      version=None if version is None else version[:64], through_seq=through_seq,
                      lease_owner=None, lease_until=0, last_error=None, revision=revision, updated_at=now)
        if conn.execute(update(s.timeline_derivations).where(key).values(**values)).rowcount == 0:
            conn.execute(insert(s.timeline_derivations).values(
                timeline_id=timeline_id, seq=seq, part=part, kind=kind, attempts=0, retry_at=0,
                created_at=now, **values))
        return revision

    # ------------------------------------------------------------- worker API
    async def claim(self, kinds: Iterable[str], *, worker: str, limit: int = 1) -> list[ClaimedDerivation]:
        """Lease up to ``limit`` claimable derivations of the given kinds.

        A derivation is claimable while pending and due, or while running with an
        expired lease (its worker died). Each claim counts as one attempt.
        """
        wanted = sorted(set(kinds) & DERIVATION_KINDS)
        if not wanted:
            return []
        lease_seconds = self.lease_seconds

        def operation(conn: Connection) -> list[ClaimedDerivation]:
            now = self._now(conn)
            d = s.timeline_derivations
            statement = select(d).where(
                d.c.kind.in_(wanted),
                or_(and_(d.c.state == "pending", d.c.retry_at <= now),
                    and_(d.c.state == "running", d.c.lease_until <= now)),
            ).order_by(d.c.retry_at, d.c.created_at).limit(max(1, limit))
            if not self.store.sqlite:
                # Concurrent workers take different rows instead of racing for the same ones.
                statement = statement.with_for_update(skip_locked=True)
            rows = conn.execute(statement).mappings().all()
            claimed = []
            for row in rows:
                token = secrets.token_hex(16)
                # No revision bump: readers see pending -> ready/failed, and touching the
                # timeline row here would invert the timeline-then-derivation lock order.
                changed = conn.execute(update(d).where(
                    d.c.timeline_id == row["timeline_id"], d.c.seq == row["seq"], d.c.part == row["part"],
                    d.c.kind == row["kind"], d.c.state == row["state"], d.c.attempts == row["attempts"],
                ).values(state="running", lease_owner=token[:36], lease_until=now + lease_seconds,
                         attempts=d.c.attempts + 1, updated_at=now)).rowcount
                if not changed:
                    continue
                current = conn.execute(select(d).where(
                    d.c.timeline_id == row["timeline_id"], d.c.seq == row["seq"], d.c.part == row["part"],
                    d.c.kind == row["kind"])).mappings().one()
                timeline = conn.execute(select(s.timelines).where(
                    s.timelines.c.id == row["timeline_id"])).mappings().one()
                beat = None
                if row["seq"]:
                    beat_row = conn.execute(select(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == row["timeline_id"],
                        s.timeline_beats.c.seq == row["seq"])).mappings().first()
                    beat = Beat.from_row(beat_row) if beat_row else None
                claimed.append(ClaimedDerivation(Derivation.from_row(current), timeline["owner_id"],
                                                 timeline["kind"], token[:36], beat))
            return claimed
        return await self.store.call(operation)

    async def complete(self, claimed: ClaimedDerivation, *, text: str, producer: str,
                       version: str | None = None, through_seq: int | None = None,
                       data: JSON | None = None) -> bool:
        """Store a produced text. ``False`` means the lease was lost and nothing changed."""
        item = claimed.derivation
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"A derivation text must be at most {MAX_TEXT_CHARS} characters")

        def operation(conn: Connection) -> bool:
            d = s.timeline_derivations
            self._lock_timeline(conn, item.timeline_id)
            held = conn.execute(select(d.c.state).where(
                d.c.timeline_id == item.timeline_id, d.c.seq == item.seq, d.c.part == item.part,
                d.c.kind == item.kind, d.c.state == "running", d.c.lease_owner == claimed.lease)).first()
            if held is None:
                return False
            now = self._now(conn)
            self._store_ready(conn, item.timeline_id, item.seq, item.part, item.kind, text=text,
                              producer=producer, version=version, now=now, data=data,
                              through_seq=item.through_seq if through_seq is None else through_seq)
            if item.seq == 0:
                timeline = conn.execute(select(s.timelines).where(
                    s.timelines.c.id == item.timeline_id)).mappings().one()
                self._touch_parent(conn, timeline)
            return True
        return await self.store.call(operation)

    async def fail(self, claimed: ClaimedDerivation, error: str) -> bool:
        """Record a failed attempt: retried with backoff until ``max_attempts``."""
        item = claimed.derivation
        code = (error or "failed")[:200]

        def operation(conn: Connection) -> bool:
            d = s.timeline_derivations
            self._lock_timeline(conn, item.timeline_id)
            row = conn.execute(select(d.c.attempts).where(
                d.c.timeline_id == item.timeline_id, d.c.seq == item.seq, d.c.part == item.part,
                d.c.kind == item.kind, d.c.state == "running", d.c.lease_owner == claimed.lease)).first()
            if row is None:
                return False
            now = self._now(conn)
            attempts = int(row[0])
            revision = self._bump(conn, item.timeline_id)
            final = attempts >= self.max_attempts
            delay = min(3600.0, self.retry_base_seconds * math.pow(2, max(0, attempts - 1)))
            conn.execute(update(d).where(
                d.c.timeline_id == item.timeline_id, d.c.seq == item.seq, d.c.part == item.part,
                d.c.kind == item.kind).values(
                state="failed" if final else "pending", lease_owner=None, lease_until=0,
                retry_at=now + (0 if final else delay), last_error=code, revision=revision,
                updated_at=now))
            return True
        return await self.store.call(operation)

    async def read_for_worker(self, timeline_id: str, *, after_seq: int = 0,
                              limit: int = 500) -> tuple[list[Beat], dict[tuple[int, int, str], Derivation]]:
        """Beats after ``after_seq`` and their derivations, for a producer that holds a lease."""
        def operation(conn: Connection):
            beats = [Beat.from_row(r) for r in conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq > after_seq,
            ).order_by(s.timeline_beats.c.seq).limit(limit)).mappings()]
            derivations = {}
            if beats:
                for r in conn.execute(select(s.timeline_derivations).where(
                        s.timeline_derivations.c.timeline_id == timeline_id,
                        s.timeline_derivations.c.seq.between(beats[0].seq, beats[-1].seq))).mappings():
                    item = Derivation.from_row(r)
                    derivations[(item.seq, item.part, item.kind)] = item
            return beats, derivations
        return await self.store.call(operation, write=False)

    async def sessions_of(self, timeline_ids: Sequence[str]) -> dict[str, SessionView]:
        def operation(conn: Connection) -> dict[str, SessionView]:
            return self._sessions(conn, timeline_ids)
        return await self.store.call(operation, write=False)

    @staticmethod
    def _sessions(conn: Connection, timeline_ids: Iterable[str]) -> dict[str, SessionView]:
        ids = sorted(set(timeline_ids))
        if not ids:
            return {}
        rows = conn.execute(select(s.timelines).where(s.timelines.c.id.in_(ids))).mappings().all()
        summaries: dict[tuple[str, str], str | None] = {}
        for r in conn.execute(select(s.timeline_derivations.c.timeline_id, s.timeline_derivations.c.kind,
                                     s.timeline_derivations.c.text).where(
                s.timeline_derivations.c.timeline_id.in_(ids), s.timeline_derivations.c.seq == 0,
                s.timeline_derivations.c.kind.in_(SESSION_SUMMARIES))):
            summaries[(r[0], r[1])] = r[2]
        return {r["id"]: SessionView(r["id"], r["state"], r["title"], float(r["created_at"]),
                                     None if r["closed_at"] is None else float(r["closed_at"]),
                                     summaries.get((r["id"], "summary_short")),
                                     summaries.get((r["id"], "summary_detailed"))) for r in rows}


class OwnerTimelines:
    """Timeline operations authorized against one authenticated owner."""

    def __init__(self, timelines: Timelines, owner_id: str) -> None:
        self._t = timelines
        self.owner_id = owner_id

    @property
    def store(self) -> Store:
        return self._t.store

    def _require(self, conn: Connection, timeline_id: str, *, lock: bool = False) -> Any:
        statement = select(s.timelines).where(s.timelines.c.id == timeline_id)
        if lock and not self.store.sqlite:
            statement = statement.with_for_update()
        row = conn.execute(statement).mappings().first()
        if row is None or row["owner_id"] != self.owner_id:
            raise UnknownTimeline(timeline_id)
        return row

    # ------------------------------------------------------------- timelines
    async def create(self, timeline_id: str, kind: TimelineKind, *, conversation_id: str | None = None,
                     title: str | None = None, settings: JSON | None = None) -> TimelineInfo:
        """Create a timeline, or return the existing one if it matches (idempotent)."""
        return await self._create(timeline_id, kind, conversation_id=conversation_id, title=title,
                                  settings=settings)

    async def _create(self, timeline_id: str, kind: str, *, conversation_id: str | None, title: str | None,
                      settings: JSON | None, parent: tuple[str, int] | None = None,
                      conn: Connection | None = None) -> TimelineInfo:
        _check_id(timeline_id, "timeline_id")
        if kind not in TIMELINE_KINDS:
            raise ValueError(f"Timeline kind must be one of {sorted(TIMELINE_KINDS)}")
        if title is not None and len(title) > 200:
            raise ValueError("title is at most 200 characters")
        settings = dict(settings or {})
        if "retain_audio" in settings and not isinstance(settings["retain_audio"], bool):
            raise ValueError("settings.retain_audio must be a boolean")

        def operation(conn: Connection) -> TimelineInfo:
            row = conn.execute(select(s.timelines).where(s.timelines.c.id == timeline_id)).mappings().first()
            if row is not None:
                if row["owner_id"] != self.owner_id:
                    raise UnknownTimeline(timeline_id)
                if (row["kind"], row["conversation_id"]) != (kind, conversation_id):
                    raise ValueError("A timeline with this id already exists with a different kind or conversation")
                return TimelineInfo.from_row(row)
            values = dict(id=timeline_id, owner_id=self.owner_id, kind=kind, conversation_id=conversation_id,
                          parent_id=parent[0] if parent else None, parent_seq=parent[1] if parent else None,
                          title=title, state="open", settings=settings, next_seq=1, revision=1,
                          created_at=self._t._now(conn), closed_at=None)
            conn.execute(insert(s.timelines).values(**values))
            return TimelineInfo.from_row(values)
        if conn is not None:
            return operation(conn)
        return await self.store.call(operation)

    async def get(self, timeline_id: str) -> TimelineInfo:
        return await self.store.call(lambda conn: TimelineInfo.from_row(self._require(conn, timeline_id)),
                                     write=False)

    async def list_timelines(self, *, limit: int = 50, kind: str | None = None, parent_id: str | None = None,
                             before: str | None = None) -> TimelinePage:
        """This owner's timelines, newest first; ``parent_id`` lists the sessions of one
        timeline. Pass ``next_before`` back as ``before`` for the next page."""
        limit = max(1, min(int(limit), 500))
        cursor = _decode_cursor(before) if before else None

        def operation(conn: Connection) -> TimelinePage:
            t = s.timelines
            statement = select(t).where(t.c.owner_id == self.owner_id)
            if kind is not None:
                statement = statement.where(t.c.kind == kind)
            if parent_id is not None:
                statement = statement.where(t.c.parent_id == parent_id)
            if cursor is not None:
                statement = statement.where(or_(t.c.created_at < cursor[0],
                                                and_(t.c.created_at == cursor[0], t.c.id < cursor[1])))
            rows = [TimelineInfo.from_row(r) for r in conn.execute(
                statement.order_by(t.c.created_at.desc(), t.c.id.desc()).limit(limit + 1)).mappings()]
            more = len(rows) > limit
            rows = rows[:limit]
            return TimelinePage(tuple(rows), _encode_cursor(rows[-1]) if more else None)
        return await self.store.call(operation, write=False)

    async def configure(self, timeline_id: str, **settings: Any) -> TimelineInfo:
        """Change settings, such as ``retain_audio``. Existing beats are not changed."""
        if "retain_audio" in settings and not isinstance(settings["retain_audio"], bool):
            raise ValueError("retain_audio must be a boolean")

        def operation(conn: Connection) -> TimelineInfo:
            row = self._require(conn, timeline_id, lock=True)
            merged = {**dict(row["settings"] or {}), **settings}
            revision = self._t._bump(conn, timeline_id)
            conn.execute(update(s.timelines).where(s.timelines.c.id == timeline_id).values(settings=merged))
            return TimelineInfo.from_row({**row, "settings": merged, "revision": revision})
        return await self.store.call(operation)

    async def delete(self, timeline_id: str) -> int:
        """Delete a timeline, its sessions, beats and derivations. Files are not deleted:
        they belong to the owner's file store. Returns the number of timelines removed."""
        def operation(conn: Connection) -> int:
            root = self._require(conn, timeline_id, lock=True)
            order, frontier = [root["id"]], [root["id"]]
            while frontier:
                children = [r[0] for r in conn.execute(select(s.timelines.c.id).where(
                    s.timelines.c.parent_id.in_(frontier)))]
                order.extend(children)
                frontier = children
            for identifier in reversed(order):
                conn.execute(delete(s.timeline_derivations).where(s.timeline_derivations.c.timeline_id == identifier))
                conn.execute(delete(s.timeline_beats).where(s.timeline_beats.c.timeline_id == identifier))
                conn.execute(delete(s.timelines).where(s.timelines.c.id == identifier))
            return len(order)
        return await self.store.call(operation)

    # ----------------------------------------------------------------- beats
    async def append(self, timeline_id: str, actor_type: ActorType, parts: Sequence[Part], *,
                     actor_id: str | None = None, kind: BeatKind = "message",
                     relations: Sequence[Relation] = (), client_ref: str | None = None,
                     message_id: int | None = None, occurred_at: float | None = None) -> Beat:
        """Append one beat. Repeating a ``client_ref`` returns the stored beat unchanged.

        Media parts must name a ready file of this owner. An audio part gets a pending
        ``transcript`` unless the beat also has a spoken text part; an image gets a
        pending ``description``.
        """
        parts = tuple(parts)
        relations = tuple(relations)
        self._validate_beat(actor_type, kind, parts, relations, client_ref, actor_id)

        def operation(conn: Connection) -> Beat:
            return self._append(conn, timeline_id, actor_type, parts, actor_id=actor_id, kind=kind,
                                relations=relations, client_ref=client_ref, message_id=message_id,
                                occurred_at=occurred_at)
        try:
            return await self.store.call(operation)
        except IntegrityError:
            # A concurrent append with the same client_ref committed first.
            if client_ref is None:
                raise
            existing = await self.by_client_ref(timeline_id, client_ref)
            if existing is None:
                raise
            return existing

    @staticmethod
    def _validate_beat(actor_type: str, kind: str, parts: tuple[Part, ...], relations: tuple[Relation, ...],
                       client_ref: str | None, actor_id: str | None) -> None:
        if actor_type not in ACTOR_TYPES:
            raise ValueError(f"actor_type must be one of {sorted(ACTOR_TYPES)}")
        if kind not in BEAT_KINDS:
            raise ValueError(f"Beat kind must be one of {sorted(BEAT_KINDS)}")
        if not parts or len(parts) > MAX_PARTS or not all(isinstance(p, Part) for p in parts):
            raise ValueError(f"A beat needs 1-{MAX_PARTS} parts")
        if not all(isinstance(r, Relation) for r in relations) or len(relations) > 16:
            raise ValueError("At most 16 relations")
        if sum(1 for r in relations if r.type == "session") > (1 if kind == "session" else 0):
            raise ValueError("Only a session beat has exactly one session relation")
        if sum(len(p.text or "") for p in parts) > MAX_TEXT_CHARS:
            raise ValueError(f"A beat holds at most {MAX_TEXT_CHARS} characters of text")
        for part in parts:
            if part.type == "data" and len(json.dumps(part.data, ensure_ascii=False, default=str)) > MAX_DATA_CHARS:
                raise ValueError(f"A data part is at most {MAX_DATA_CHARS} characters of JSON")
            if part.uri is not None and part.type in {"image", "audio"} \
                    and not (part.media_type or "").startswith(part.type + "/"):
                raise ValueError(f"An {part.type} part needs an {part.type}/* media type")
        if client_ref is not None:
            _check_id(client_ref, "client_ref")
        if actor_id is not None and (not isinstance(actor_id, str) or not 0 < len(actor_id) <= 128):
            raise ValueError("actor_id is 1-128 characters")

    def _append(self, conn: Connection, timeline_id: str, actor_type: str, parts: tuple[Part, ...], *,
                actor_id: str | None, kind: str, relations: tuple[Relation, ...], client_ref: str | None,
                message_id: int | None, occurred_at: float | None) -> Beat:
        timeline = self._require(conn, timeline_id, lock=True)
        if client_ref is not None:
            existing = conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == timeline_id,
                s.timeline_beats.c.client_ref == client_ref)).mappings().first()
            if existing is not None:
                return Beat.from_row(existing)
        if timeline["state"] != "open":
            raise TimelineClosed(timeline_id)
        parts = self._resolve_media(conn, parts)
        for relation in relations:
            if relation.type in {"references", "session"}:
                self._require(conn, relation.timeline_id or "")
            if relation.type == "reply_to" and not 0 < int(relation.seq or 0) < int(timeline["next_seq"]):
                raise ValueError("reply_to names an existing beat of this timeline")
        now = self._t._now(conn)
        seq = int(timeline["next_seq"])
        revision = self._t._bump(conn, timeline_id)
        conn.execute(update(s.timelines).where(s.timelines.c.id == timeline_id).values(next_seq=seq + 1))
        stored, text = _pack(parts)
        values = dict(timeline_id=timeline_id, seq=seq, kind=kind, actor_type=actor_type, actor_id=actor_id,
                      parts=stored, relations=[r.to_json() for r in relations],
                      text=text, client_ref=client_ref, message_id=message_id,
                      occurred_at=now if occurred_at is None else float(occurred_at),
                      created_at=now, revision=revision)
        conn.execute(insert(s.timeline_beats).values(**values))
        spoken = any(p.type == "text" and p.spoken for p in parts)
        for index, part in enumerate(parts):
            if part.type == "audio" and not spoken:
                self._t._enqueue(conn, timeline_id, seq, index, "transcript", now=now, revision=revision)
            elif part.type == "image":
                self._t._enqueue(conn, timeline_id, seq, index, "description", now=now, revision=revision)
        return Beat.from_row(values)

    def _resolve_media(self, conn: Connection, parts: tuple[Part, ...]) -> tuple[Part, ...]:
        """Check that SDK-file parts reference ready files of this owner; fill in type, name
        and size. Host ``uri`` parts were validated when they were built."""
        ids = [p.file_id for p in parts if p.type in MEDIA_PARTS and p.file_id is not None]
        if not ids:
            return parts
        rows = {r["id"]: r for r in conn.execute(select(s.files).where(
            s.files.c.id.in_(ids), s.files.c.owner_id == self.owner_id,
            s.files.c.state == "ready")).mappings()}
        resolved = []
        for part in parts:
            if part.type in MEDIA_PARTS and part.file_id is not None:
                row = rows.get(part.file_id)
                if row is None:
                    raise ValueError("Unknown file")
                media_type = row["media_type"]
                if part.type == "image" and not media_type.startswith("image/"):
                    raise ValueError("An image part needs an image file")
                if part.type == "audio" and not media_type.startswith("audio/"):
                    raise ValueError("An audio part needs an audio file")
                part = Part(part.type, file_id=part.file_id, media_type=media_type,
                            name=part.name or row["filename"], duration_ms=part.duration_ms,
                            size=int(row["byte_size"]))
            resolved.append(part)
        return tuple(resolved)

    async def by_client_ref(self, timeline_id: str, client_ref: str) -> Beat | None:
        def operation(conn: Connection) -> Beat | None:
            self._require(conn, timeline_id)
            row = conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == timeline_id,
                s.timeline_beats.c.client_ref == client_ref)).mappings().first()
            return Beat.from_row(row) if row else None
        return await self.store.call(operation, write=False)

    async def beat(self, timeline_id: str, seq: int) -> Beat | None:
        def operation(conn: Connection) -> Beat | None:
            self._require(conn, timeline_id)
            row = conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == seq)).mappings().first()
            return Beat.from_row(row) if row else None
        return await self.store.call(operation, write=False)

    async def beats(self, timeline_id: str, *, after_seq: int | None = None, before_seq: int | None = None,
                    limit: int = 100) -> list[Beat]:
        """Beats in ``seq`` order. ``before_seq`` pages backwards (the newest first page
        is ``before_seq=None, after_seq=None``: the latest ``limit`` beats)."""
        limit = max(1, min(int(limit), 500))

        def operation(conn: Connection) -> list[Beat]:
            self._require(conn, timeline_id)
            b = s.timeline_beats
            statement = select(b).where(b.c.timeline_id == timeline_id)
            if after_seq is not None:
                rows = conn.execute(statement.where(b.c.seq > after_seq).order_by(b.c.seq).limit(limit)).mappings()
                return [Beat.from_row(r) for r in rows]
            if before_seq is not None:
                statement = statement.where(b.c.seq < before_seq)
            newest = conn.execute(statement.order_by(b.c.seq.desc()).limit(limit)).mappings().all()
            return [Beat.from_row(r) for r in reversed(newest)]
        return await self.store.call(operation, write=False)

    async def link_message(self, timeline_id: str, seq: int, message_id: int) -> Beat:
        """Record which LLM transcript message carries this beat."""
        def operation(conn: Connection) -> Beat:
            self._require(conn, timeline_id, lock=True)
            revision = self._t._bump(conn, timeline_id)
            b = s.timeline_beats
            if conn.execute(update(b).where(b.c.timeline_id == timeline_id, b.c.seq == seq).values(
                    message_id=message_id, revision=revision)).rowcount == 0:
                raise LookupError(f"No beat {seq}")
            return Beat.from_row(conn.execute(select(b).where(
                b.c.timeline_id == timeline_id, b.c.seq == seq)).mappings().one())
        return await self.store.call(operation)

    # -------------------------------------------------------------- sessions
    async def open_session(self, parent_id: str, session_id: str, *, kind: TimelineKind = "speech",
                           merge: bool = True, title: str | None = None, actor_id: str | None = None,
                           settings: JSON | None = None, client_ref: str | None = None) -> tuple[TimelineInfo, Beat | None]:
        """Create a child timeline for a session such as a call.

        With ``merge=True`` the parent gets one ``session`` beat that stands for it; the
        child's beats are never copied into the parent. Settings not given are inherited
        from the parent (for example ``retain_audio``).
        """
        _check_id(session_id, "session_id")

        def operation(conn: Connection) -> tuple[TimelineInfo, Beat | None]:
            parent = self._require(conn, parent_id, lock=True)
            inherited = {**dict(parent["settings"] or {}), **dict(settings or {})}
            existing = conn.execute(select(s.timelines).where(s.timelines.c.id == session_id)).mappings().first()
            if existing is not None:
                if existing["owner_id"] != self.owner_id or existing["parent_id"] not in {None, parent_id}:
                    raise UnknownTimeline(session_id)
                beat = None
                if existing["parent_seq"] is not None:
                    beat = Beat.from_row(conn.execute(select(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == parent_id,
                        s.timeline_beats.c.seq == existing["parent_seq"])).mappings().one())
                return TimelineInfo.from_row(existing), beat
            # Create the child first: the session relation must name an existing timeline.
            conn.execute(insert(s.timelines).values(
                id=session_id, owner_id=self.owner_id, kind=kind, conversation_id=None, parent_id=parent_id,
                parent_seq=None, title=title, state="open", settings=inherited, next_seq=1, revision=1,
                created_at=self._t._now(conn), closed_at=None))
            beat = None
            if merge:
                beat = self._append(conn, parent_id, "system",
                                    (Part("data", data={"session": session_id, "kind": kind}),),
                                    actor_id=actor_id, kind="session",
                                    relations=(Relation("session", session_id),), client_ref=client_ref,
                                    message_id=None, occurred_at=None)
                conn.execute(update(s.timelines).where(s.timelines.c.id == session_id).values(parent_seq=beat.seq))
            row = conn.execute(select(s.timelines).where(s.timelines.c.id == session_id)).mappings().one()
            return TimelineInfo.from_row(row), beat
        return await self.store.call(operation)

    async def close(self, timeline_id: str, *, summarize: bool = True) -> TimelineInfo:
        """Close a timeline. A closed session queues its short and detailed summaries (its
        transcript is rendered from its beats on demand). Closing again changes nothing."""
        def operation(conn: Connection) -> TimelineInfo:
            row = self._require(conn, timeline_id, lock=True)
            if row["state"] == "closed":
                return TimelineInfo.from_row(row)
            now = self._t._now(conn)
            conn.execute(update(s.timelines).where(s.timelines.c.id == timeline_id).values(
                state="closed", closed_at=now))
            last = int(row["next_seq"]) - 1
            if summarize and last > 0 and (row["parent_id"] is not None or row["kind"] == "speech"):
                for kind in SESSION_SUMMARIES:
                    self._t._enqueue(conn, timeline_id, 0, 0, kind, now=now)
            else:
                self._t._bump(conn, timeline_id)
            fresh = conn.execute(select(s.timelines).where(s.timelines.c.id == timeline_id)).mappings().one()
            self._t._touch_parent(conn, fresh)
            return TimelineInfo.from_row(fresh)
        return await self.store.call(operation)

    # ----------------------------------------------------------- derivations
    async def derivations(self, timeline_id: str, *, seq: int | None = None,
                          kinds: Iterable[str] | None = None, after_seq: int = -1,
                          limit: int = 500) -> list[Derivation]:
        """Derivations in (seq, part, kind) order. Page with ``after_seq`` = the last seq
        returned: a full page never ends in the middle of one beat's derivations."""
        limit = max(1, min(int(limit), 1000))

        def operation(conn: Connection) -> list[Derivation]:
            self._require(conn, timeline_id)
            d = s.timeline_derivations
            statement = select(d).where(d.c.timeline_id == timeline_id, d.c.seq > after_seq)
            if seq is not None:
                statement = statement.where(d.c.seq == seq)
            if kinds is not None:
                statement = statement.where(d.c.kind.in_(list(kinds)))
            rows = [Derivation.from_row(r) for r in conn.execute(
                statement.order_by(d.c.seq, d.c.part, d.c.kind).limit(limit + 1)).mappings()]
            if len(rows) > limit:
                rows = rows[:limit]
                whole = [x for x in rows if x.seq != rows[-1].seq]
                rows = whole or rows
            return rows
        return await self.store.call(operation, write=False)

    async def transcript(self, timeline_id: str, *, max_chars: int = 200_000, page: int = 500) -> str:
        """Readable text of a whole timeline (for example a call), rendered from its beats and
        ready derivations page by page. The newest text is kept when it exceeds ``max_chars``."""
        lines: list[str] = []
        size, after = 0, 0
        while True:
            beats = await self.beats(timeline_id, after_seq=after, limit=page)
            if not beats:
                break
            derived = {(d.seq, d.part): d.text or "" for d in await self.derivations(
                timeline_id, after_seq=after, limit=1000) if d.state == "ready" and d.seq <= beats[-1].seq
                and d.kind in {"transcript", "description"}}
            for beat in beats:
                line = f"{speaker(beat)}: {render_beat_text(beat, derived)}"
                lines.append(line)
                size += len(line) + 1
                while size > max_chars and len(lines) > 1:
                    size -= len(lines.pop(0)) + 1
            after = beats[-1].seq
        return "\n".join(lines)[-max_chars:]

    async def request(self, timeline_id: str, kind: DerivationKind, *, seq: int = 0, part: int = 0) -> Derivation:
        """Queue (or refresh) a derivation. A refresh keeps the previous text readable."""
        def operation(conn: Connection) -> Derivation:
            self._require(conn, timeline_id, lock=True)
            if seq:
                beat = conn.execute(select(s.timeline_beats.c.parts).where(
                    s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == seq)).first()
                if beat is None or not 0 <= part < len(beat[0]):
                    raise LookupError(f"No beat {seq} part {part}")
            elif part:
                raise ValueError("A whole-timeline derivation has part 0")
            self._t._enqueue(conn, timeline_id, seq, part, kind, now=self._t._now(conn))
            return Derivation.from_row(conn.execute(select(s.timeline_derivations).where(
                s.timeline_derivations.c.timeline_id == timeline_id, s.timeline_derivations.c.seq == seq,
                s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)).mappings().one())
        return await self.store.call(operation)

    async def put_derivation(self, timeline_id: str, kind: DerivationKind, text: str, *, producer: str,
                             seq: int = 0, part: int = 0, version: str | None = None,
                             through_seq: int = 0, data: JSON | None = None) -> Derivation:
        """Store a derivation produced outside the worker, for example a transcript that a
        speech model or the phone already made."""
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"A derivation text must be at most {MAX_TEXT_CHARS} characters")

        def operation(conn: Connection) -> Derivation:
            row = self._require(conn, timeline_id, lock=True)
            if kind not in DERIVATION_KINDS:
                raise ValueError(f"Unknown derivation kind {kind!r}")
            if seq and conn.execute(select(s.timeline_beats.c.seq).where(
                    s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == seq)).first() is None:
                raise LookupError(f"No beat {seq}")
            self._t._store_ready(conn, timeline_id, seq, part, kind, text=text, producer=producer,
                                 version=version, through_seq=through_seq, now=self._t._now(conn), data=data)
            if seq == 0:
                self._t._touch_parent(conn, row)
            return Derivation.from_row(conn.execute(select(s.timeline_derivations).where(
                s.timeline_derivations.c.timeline_id == timeline_id, s.timeline_derivations.c.seq == seq,
                s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)).mappings().one())
        return await self.store.call(operation)

    # ---------------------------------------------------------------- reading
    async def changes(self, timeline_id: str, *, after: int = 0, limit: int = 200) -> Changes:
        """Beats and derivations changed after revision ``after``, with the sessions their
        session beats stand for. When ``more`` is true, call again with ``revision``."""
        limit = max(1, min(int(limit), 1000))

        def operation(conn: Connection) -> Changes:
            row = self._require(conn, timeline_id)
            b, d = s.timeline_beats, s.timeline_derivations
            beats = [Beat.from_row(r) for r in conn.execute(select(b).where(
                b.c.timeline_id == timeline_id, b.c.revision > after).order_by(b.c.revision, b.c.seq)
                .limit(limit + 1)).mappings()]
            derivations = [Derivation.from_row(r) for r in conn.execute(select(d).where(
                d.c.timeline_id == timeline_id, d.c.revision > after).order_by(d.c.revision)
                .limit(limit + 1)).mappings()]
            # Return whole revisions in order. A list that hit its fetch limit may hide
            # later items, so nothing at or after its last fetched revision is returned yet.
            merged = sorted([(x.revision, 0, x) for x in beats] + [(x.revision, 1, x) for x in derivations],
                            key=lambda item: (item[0], item[1]))
            cuts = [items[-1].revision for items in (beats, derivations) if len(items) > limit]
            if len(merged) > limit:
                cuts.append(merged[limit][0])
            more = bool(cuts)
            if more:
                cut = min(cuts)
                chosen = [item for item in merged if item[0] < cut] or [item for item in merged if item[0] == cut]
                beats = [item[2] for item in chosen if isinstance(item[2], Beat)]
                derivations = [item[2] for item in chosen if isinstance(item[2], Derivation)]
                revision = max(item[0] for item in chosen)
            else:
                revision = int(row["revision"])
            sessions = Timelines._sessions(conn, [x.session_id for x in beats if x.session_id])
            return Changes(TimelineInfo.from_row(row), revision, tuple(beats), tuple(derivations), sessions, more)
        return await self.store.call(operation, write=False)

    async def search(self, timeline_id: str, query: str, *, limit: int = 8,
                     include_sessions: bool = True) -> list[SearchHit]:
        """Bounded case-insensitive text match over beats and ready derivations, newest
        first. Sessions of this timeline are searched too. Needs no search index."""
        query = " ".join(str(query).split())[:200]
        if len(query) < 2:
            raise ValueError("Search for at least two characters")
        limit = max(1, min(int(limit), 50))
        pattern = "%" + _escape_like(query.lower()) + "%"

        def operation(conn: Connection) -> list[SearchHit]:
            self._require(conn, timeline_id)
            ids = [timeline_id]
            if include_sessions:
                ids += [r[0] for r in conn.execute(select(s.timelines.c.id).where(
                    s.timelines.c.parent_id == timeline_id, s.timelines.c.owner_id == self.owner_id))]
            b, d = s.timeline_beats, s.timeline_derivations
            hits = [SearchHit(r[0], int(r[1]), "beat", _snippet(r[2], query)) for r in conn.execute(
                select(b.c.timeline_id, b.c.seq, b.c.text).where(
                    b.c.timeline_id.in_(ids), func.lower(b.c.text).like(pattern, escape="\\"))
                .order_by(b.c.created_at.desc()).limit(limit))]
            hits += [SearchHit(r[0], int(r[1]), r[3], _snippet(r[2] or "", query)) for r in conn.execute(
                select(d.c.timeline_id, d.c.seq, d.c.text, d.c.kind).where(
                    d.c.timeline_id.in_(ids), d.c.state == "ready", d.c.kind != "briefing",
                    func.lower(d.c.text).like(pattern, escape="\\"))
                .order_by(d.c.updated_at.desc()).limit(limit))]
            return hits[:limit]
        return await self.store.call(operation, write=False)

    async def window(self, timeline_id: str, *, before_seq: int | None = None, limit: int = 100):
        """A page of beats (newest first page by default) with their derivations and the
        sessions their session beats stand for. Used by projections."""
        limit = max(1, min(int(limit), 500))

        def operation(conn: Connection):
            row = self._require(conn, timeline_id)
            b, d = s.timeline_beats, s.timeline_derivations
            statement = select(b).where(b.c.timeline_id == timeline_id)
            if before_seq is not None:
                statement = statement.where(b.c.seq < before_seq)
            beats = [Beat.from_row(r) for r in conn.execute(statement.order_by(b.c.seq.desc()).limit(limit)).mappings()]
            derivations: dict[tuple[int, int, str], Derivation] = {}
            if beats:
                low, high = beats[-1].seq, beats[0].seq
                for r in conn.execute(select(d).where(d.c.timeline_id == timeline_id,
                                                      d.c.seq.between(low, high))).mappings():
                    item = Derivation.from_row(r)
                    derivations[(item.seq, item.part, item.kind)] = item
            briefing = conn.execute(select(d).where(d.c.timeline_id == timeline_id, d.c.seq == 0,
                                                    d.c.kind == "briefing")).mappings().first()
            sessions = Timelines._sessions(conn, [x.session_id for x in beats if x.session_id])
            return (TimelineInfo.from_row(row), beats, derivations,
                    Derivation.from_row(briefing) if briefing else None, sessions)
        return await self.store.call(operation, write=False)


def speaker(beat: Beat) -> str:
    if beat.actor_type == "user":
        return "User"
    if beat.actor_type == "model":
        return beat.actor_id or "Assistant"
    return beat.actor_id or beat.actor_type.capitalize()


def render_part_text(part: Part, derived: str | None) -> str:
    """Text for one part, for a reader that cannot use the original media."""
    label = part.name or part.media_type or part.type
    if part.type == "text":
        return part.text or ""
    if part.type == "data":
        return "[data]"
    if part.type == "audio":
        return f"[voice: {derived}]" if derived else "[voice message; transcript not available yet]"
    if part.type == "image":
        return f"[image {label}: {derived}]" if derived else f"[image {label}; no description yet]"
    return f"[file {label}]"


def render_beat_text(beat: Beat, derived: dict[tuple[int, int], str]) -> str:
    spoken = any(p.type == "text" and p.spoken for p in beat.parts)
    pieces = []
    for index, part in enumerate(beat.parts):
        if part.type == "audio" and spoken:
            continue
        if part.type == "data" and beat.kind == "session":
            continue
        pieces.append(render_part_text(part, derived.get((beat.seq, index))))
    return " ".join(p for p in pieces if p).strip()
