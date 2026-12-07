"""Multimodal conversation timelines: ordered beats, sessions and derivations.

See ``docs/multimodal-conversations.md``. A timeline is owner-scoped: every method of
:class:`OwnerTimelines` checks ownership first, and a timeline that belongs to someone
else is indistinguishable from one that does not exist.
"""
from __future__ import annotations

import dataclasses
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
DerivationKind = Literal["transcript", "description", "extraction", "speech", "summary_short", "summary_detailed",
                         "briefing"]
BeatState = Literal["pending", "complete", "failed"]

TIMELINE_KINDS = frozenset({"text", "speech", "multi"})
ACTOR_TYPES = frozenset({"user", "model", "system", "tool"})
BEAT_KINDS = frozenset({"message", "session", "tool", "notice"})
PART_TYPES = frozenset({"text", "audio", "image", "file", "data"})
MEDIA_PARTS = frozenset({"audio", "image", "file"})
RELATION_TYPES = frozenset({"reply_to", "references", "session", "refers"})
# "speech" is a spoken rendering of a beat (for example text to speech): data names the file.
DERIVATION_KINDS = frozenset({"transcript", "description", "extraction", "speech", "summary_short",
                              "summary_detailed", "briefing"})
BEAT_STATES = frozenset({"pending", "complete", "failed"})
# Files whose text a host can extract (PDF, plain and structured text, Office documents).
EXTRACTABLE = re.compile(r"^(application/pdf|text/[a-z0-9.+-]+|application/(json|xml|rtf)"
                         r"|application/vnd\.openxmlformats-officedocument\.[a-z.]+"
                         r"|application/vnd\.oasis\.opendocument\.[a-z.]+)$")
# Whole-timeline derivations of a conversation live on its root, whatever the head.
CONVERSATION_DERIVATIONS = frozenset({"briefing"})
DERIVATION_STATES = frozenset({"pending", "running", "ready", "failed"})
# Derivations a closed session needs. Its transcript is assembled without a model.
SESSION_SUMMARIES = ("summary_short", "summary_detailed")

MAX_PARTS = 32
MAX_TEXT_CHARS = 200_000
MAX_DATA_CHARS = 20_000
MAX_META_CHARS = 4_000
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
# A host-owned media reference, for bytes kept by the application (for example in its own
# encrypted object store). Only the reference is stored; the host resolves it.
_URI = re.compile(r"^[a-z][a-z0-9+.-]{0,31}:[^\s]{1,480}$")
# A reference to a record the SDK does not own, such as authorization:<id> or task:<id>.
_REF = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:@/-]{1,200}$")
# A failed beat's error: a short code, optionally with a safe message for people.
_ERROR = re.compile(r"^[a-z][a-z0-9_]{0,63}(: [^\x00-\x1f]{1,130})?$")
MAX_LINEAGE = 10_000
MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")


class UnknownTimeline(LookupError):
    """The timeline does not exist or belongs to another owner."""


class TimelineClosed(RuntimeError):
    """A closed timeline accepts no new beats."""


class BeatStateError(ValueError):
    """The beat is not in a state that allows this change."""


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
    """``reply_to`` a beat of this conversation, ``references`` a beat of another timeline
    of the same owner, ``session``: the child timeline a session beat stands for, or
    ``refers``: a record the SDK does not own (``ref``, such as ``authorization:<id>``)."""

    type: str
    timeline_id: str | None = None
    seq: int | None = None
    ref: str | None = None

    def __post_init__(self) -> None:
        if self.type not in RELATION_TYPES:
            raise ValueError(f"Relation type must be one of {sorted(RELATION_TYPES)}")
        if self.type == "reply_to" and (self.seq is None or self.timeline_id is not None):
            raise ValueError("reply_to names a seq of the same timeline")
        if self.type in {"references", "session"} and self.timeline_id is None:
            raise ValueError(f"{self.type} names a timeline")
        if self.type == "refers":
            if self.timeline_id is not None or self.seq is not None:
                raise ValueError("refers names only a ref")
            if not isinstance(self.ref, str) or not _REF.match(self.ref):
                raise ValueError("refers needs a ref like kind:id")
        elif self.ref is not None:
            raise ValueError("Only refers has a ref")

    def to_json(self) -> JSON:
        return {key: value for key, value in (("type", self.type), ("timeline_id", self.timeline_id),
                                              ("seq", self.seq), ("ref", self.ref)) if value is not None}

    @classmethod
    def from_json(cls, value: JSON) -> Relation:
        return cls(value["type"], value.get("timeline_id"), value.get("seq"), value.get("ref"))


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
    occurred_at: float
    created_at: float
    revision: int
    state: str = "complete"
    error: str | None = None
    meta: JSON = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Any) -> Beat:
        return cls(row["timeline_id"], int(row["seq"]), row["kind"], row["actor_type"], row["actor_id"],
                   _unpack(row["parts"], row["text"]),
                   tuple(Relation.from_json(r) for r in row["relations"]), row["text"],
                   row["client_ref"], float(row["occurred_at"]),
                   float(row["created_at"]), int(row["revision"]), row["state"], row["error"],
                   dict(row.get("meta") or {}))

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
    link: str | None = None
    root_id: str | None = None
    head_id: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> TimelineInfo:
        return cls(row["id"], row["owner_id"], row["kind"], row["conversation_id"], row["parent_id"],
                   row["parent_seq"], row["title"], row["state"], dict(row["settings"] or {}),
                   int(row["next_seq"]), int(row["revision"]), float(row["created_at"]),
                   None if row["closed_at"] is None else float(row["closed_at"]),
                   row.get("link"), row.get("root_id"), row.get("head_id"))

    @property
    def head(self) -> str:
        """The timeline a conversation's new beats go to."""
        return self.head_id or self.id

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
    # The conversation's current head. When it differs from the head a reader saw last,
    # a retry has replaced the end of the conversation: re-read it instead of applying.
    head: str = ""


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


def _row(conn: Connection, timeline_id: str) -> Any:
    return conn.execute(select(s.timelines).where(s.timelines.c.id == timeline_id)).mappings().first()


@dataclass(frozen=True, slots=True)
class _Segment:
    id: str
    first: int          # the first seq this timeline holds itself
    last: int | None    # the last seq the lineage keeps from it (None: all of them)


def _segments(conn: Connection, row: Any) -> list[_Segment]:
    """The lineage of a timeline, newest first: the timeline itself, then each timeline it
    branched or forked from with the last seq it keeps. Seq numbers never repeat along a
    lineage."""
    segments: list[_Segment] = []
    last: int | None = None
    seen: set[str] = set()
    while True:
        branch = row["link"] in {"branch", "fork"} and row["parent_id"] is not None
        segments.append(_Segment(row["id"], int(row["parent_seq"]) + 1 if branch else 1, last))
        if not branch:
            return segments
        last = int(row["parent_seq"]) if last is None else min(last, int(row["parent_seq"]))
        seen.add(row["id"])
        row = _row(conn, row["parent_id"])
        if row is None or row["id"] in seen or len(segments) >= MAX_LINEAGE:
            raise RuntimeError("A timeline lineage is damaged")


def _lineage(timeline_column: Any, seq_column: Any, segments: Sequence[_Segment]) -> Any:
    return or_(*[timeline_column == x.id if x.last is None else and_(timeline_column == x.id, seq_column <= x.last)
                 for x in segments])


def _holder(segments: Sequence[_Segment], seq: int) -> _Segment | None:
    for x in segments:
        if x.first <= seq and (x.last is None or seq <= x.last):
            return x
    return None


def _check_error(error: str) -> str:
    if not isinstance(error, str) or not _ERROR.match(error):
        raise ValueError("A beat error is a short code such as provider_unavailable, optionally "
                         "followed by ': ' and a safe message of at most 130 characters")
    return error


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
        """Every writer locks a timeline row before its root's row and its derivation rows
        (one lock order)."""
        if not self.store.sqlite:
            conn.execute(select(s.timelines.c.id).where(s.timelines.c.id == timeline_id).with_for_update())

    @staticmethod
    def _bump(conn: Connection, timeline_id: str) -> int:
        """The next revision of the timeline's conversation: branches count on their root."""
        found = conn.execute(select(s.timelines.c.root_id).where(s.timelines.c.id == timeline_id)).first()
        if found is None:
            raise UnknownTimeline(timeline_id)
        counter = found[0] or timeline_id
        row = conn.execute(update(s.timelines).where(s.timelines.c.id == counter)
                           .values(revision=s.timelines.c.revision + 1)
                           .returning(s.timelines.c.revision)).first()
        if row is None:
            raise UnknownTimeline(counter)
        return int(row[0])

    def _touch_parent(self, conn: Connection, child: Any) -> None:
        """Mark the parent's session beat changed so the parent's readers re-read it."""
        if child["parent_id"] is None or child["parent_seq"] is None or child["link"] != "session":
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
                     text: str | None, producer: str, version: str | None, through_seq: int, now: float,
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

    def _finish_beat(self, conn: Connection, timeline_id: str, seq: int, state: str,
                     error: str | None) -> Beat:
        """pending -> complete or failed. Repeating the same change returns the beat."""
        b = s.timeline_beats
        key = and_(b.c.timeline_id == timeline_id, b.c.seq == seq)
        row = conn.execute(select(b).where(key)).mappings().first()
        if row is None:
            raise LookupError(f"No beat {seq}")
        if row["state"] == state and (state == "complete" or row["error"] == error):
            return Beat.from_row(row)
        if row["state"] != "pending":
            raise BeatStateError(f"Beat {seq} is {row['state']}; only a pending beat can become {state}")
        revision = self._bump(conn, timeline_id)
        conn.execute(update(b).where(key).values(state=state, error=error, revision=revision))
        return Beat.from_row({**row, "state": state, "error": error, "revision": revision})

    def _transcript_into_beat(self, conn: Connection, timeline_id: str, seq: int, part: int, text: str, *,
                              producer: str, version: str | None, now: float) -> bool:
        """A transcript of a pending beat becomes the beat's own spoken text: it is the
        message itself, stored once. An empty transcript fails the beat (``no_speech``)."""
        b = s.timeline_beats
        key = and_(b.c.timeline_id == timeline_id, b.c.seq == seq)
        row = conn.execute(select(b).where(key)).mappings().first()
        if row is None or row["state"] != "pending":
            return False
        beat = Beat.from_row(row)
        self._store_ready(conn, timeline_id, seq, part, "transcript", text=None, producer=producer,
                          version=version, through_seq=0, now=now, data={"into_beat": True})
        spoken = text.strip()
        if not spoken:
            if sum(1 for p in beat.parts if p.type == "audio") == 1 \
                    and not any(p.type == "text" and p.spoken for p in beat.parts):
                self._finish_beat(conn, timeline_id, seq, "failed", "no_speech")
            return True
        parts = beat.parts + (Part.of_text(spoken, spoken=True),)
        if len(parts) > MAX_PARTS or sum(len(p.text or "") for p in parts) > MAX_TEXT_CHARS:
            self._finish_beat(conn, timeline_id, seq, "failed", "transcript_too_long")
            return True
        stored, plain = _pack(parts)
        revision = self._bump(conn, timeline_id)
        conn.execute(update(b).where(key).values(parts=stored, text=plain, revision=revision))
        return True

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
                timeline = _row(conn, row["timeline_id"])
                beat = None
                if row["seq"]:
                    beat_row = conn.execute(select(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == row["timeline_id"],
                        s.timeline_beats.c.seq == row["seq"])).mappings().first()
                    beat = Beat.from_row(beat_row) if beat_row else None
                claimed.append(ClaimedDerivation(Derivation.from_row(current), timeline["owner_id"],
                                                 timeline["kind"], token[:36], beat))
            return claimed
        claimed = await self.store.call(operation)
        return [dataclasses.replace(c, beat=await _restore_one(self.store, c.beat)) if c.beat else c
                for c in claimed]

    async def complete(self, claimed: ClaimedDerivation, *, text: str, producer: str,
                       version: str | None = None, through_seq: int | None = None,
                       data: JSON | None = None) -> bool:
        """Store a produced text. ``False`` means the lease was lost and nothing changed.

        A transcript of a pending beat is written into the beat itself (see
        :meth:`OwnerTimelines.append` with ``pending=True``)."""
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
            if item.kind == "transcript" and item.seq and self._transcript_into_beat(
                    conn, item.timeline_id, item.seq, item.part, text, producer=producer, version=version, now=now):
                return True
            self._store_ready(conn, item.timeline_id, item.seq, item.part, item.kind, text=text,
                              producer=producer, version=version, now=now, data=data,
                              through_seq=item.through_seq if through_seq is None else through_seq)
            if item.seq == 0:
                self._touch_parent(conn, _row(conn, item.timeline_id))
            return True
        return await self.store.call(operation)

    async def fail(self, claimed: ClaimedDerivation, error: str) -> bool:
        """Record a failed attempt: retried with backoff until ``max_attempts``. A pending
        beat whose transcript finally fails becomes failed (``transcript_failed``)."""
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
            if final and item.kind == "transcript" and item.seq:
                beat = conn.execute(select(s.timeline_beats.c.state).where(
                    s.timeline_beats.c.timeline_id == item.timeline_id,
                    s.timeline_beats.c.seq == item.seq)).first()
                if beat is not None and beat[0] == "pending":
                    self._finish_beat(conn, item.timeline_id, item.seq, "failed", "transcript_failed")
            return True
        return await self.store.call(operation)

    async def read_for_worker(self, timeline_id: str, *, after_seq: int = 0,
                              limit: int = 500) -> tuple[list[Beat], dict[tuple[int, int, str], Derivation]]:
        """Beats after ``after_seq`` and their derivations, for a producer that holds a
        lease. A conversation is read along its current lineage."""
        def operation(conn: Connection):
            row = _row(conn, timeline_id)
            if row is None:
                raise UnknownTimeline(timeline_id)
            head = _row(conn, row["head_id"]) if row["head_id"] else row
            segments = _segments(conn, head)
            b, d = s.timeline_beats, s.timeline_derivations
            beats = [Beat.from_row(r) for r in conn.execute(select(b).where(
                _lineage(b.c.timeline_id, b.c.seq, segments), b.c.seq > after_seq,
            ).order_by(b.c.seq).limit(limit)).mappings()]
            derivations = {}
            if beats:
                for r in conn.execute(select(d).where(
                        _lineage(d.c.timeline_id, d.c.seq, segments),
                        d.c.seq.between(beats[0].seq, beats[-1].seq))).mappings():
                    item = Derivation.from_row(r)
                    derivations[(item.seq, item.part, item.kind)] = item
            return beats, derivations
        beats, derivations = await self.store.call(operation, write=False)
        return await restore_archived(self.store, beats), derivations

    async def stale_pending(self, *, older_than: float, limit: int = 100) -> list[tuple[str, Beat]]:
        """Beats still ``pending`` that were recorded at least ``older_than`` seconds ago,
        oldest first, each with its timeline's owner: for the host's sweep of requests that
        were never handled (failing them with :meth:`OwnerTimelines.fail_beat`)."""
        def operation(conn: Connection) -> list[tuple[str, Beat]]:
            b, t = s.timeline_beats, s.timelines
            cutoff = self._now(conn) - max(0.0, float(older_than))
            rows = conn.execute(select(b, t.c.owner_id.label("_owner")).join(t, t.c.id == b.c.timeline_id).where(
                b.c.state == "pending", b.c.created_at <= cutoff).order_by(b.c.created_at)
                .limit(max(1, min(int(limit), 500)))).mappings().all()
            return [(row["_owner"], Beat.from_row(row)) for row in rows]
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
    """Timeline operations authorized against one authenticated owner.

    A conversation is addressed by its root timeline id. After a retry its newest beats
    live in a branch (the conversation's *head*); every read and write through the root id
    follows the head's lineage, so callers never handle branch ids. A branch or the root
    can still be read on its own with ``follow_head=False``, for example to analyse the
    failure a retry left behind.
    """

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

    def _view(self, conn: Connection, timeline_id: str, *, follow_head: bool = True) -> tuple[Any, Any, list[_Segment]]:
        """(the timeline asked for, the timeline its reads start from, that one's lineage)."""
        row = self._require(conn, timeline_id)
        head = _row(conn, row["head_id"]) if follow_head and row["head_id"] else row
        return row, head, _segments(conn, head)

    def _root(self, conn: Connection, row: Any) -> Any:
        return row if row["root_id"] is None else self._require(conn, row["root_id"])

    def _write_target(self, conn: Connection, timeline_id: str) -> Any:
        """The locked timeline new beats of ``timeline_id`` go to: its head. Writing to a
        branch a retry has since replaced is refused."""
        for _ in range(5):
            row = self._require(conn, timeline_id)
            root = self._root(conn, row)
            head_id = root["head_id"] or root["id"]
            if row["id"] not in {head_id, root["id"]}:
                raise BeatStateError(f"Timeline {timeline_id} was replaced by a retry; write to {root['id']}")
            head = self._require(conn, head_id, lock=True)
            if self.store.sqlite or (_row(conn, root["id"])["head_id"] or root["id"]) == head_id:
                return head
        raise RuntimeError("The conversation head kept moving")

    def _locate(self, conn: Connection, timeline_id: str, seq: int, *, follow_head: bool = True) -> str:
        """The timeline that holds beat ``seq`` of this timeline's lineage."""
        _, _, segments = self._view(conn, timeline_id, follow_head=follow_head)
        holder = _holder(segments, int(seq))
        if holder is None:
            raise LookupError(f"No beat {seq}")
        return holder.id

    # ------------------------------------------------------------- timelines
    async def create(self, timeline_id: str, kind: TimelineKind, *, conversation_id: str | None = None,
                     title: str | None = None, settings: JSON | None = None) -> TimelineInfo:
        """Create a timeline, or return the existing one if it matches (idempotent)."""
        return await self._create(timeline_id, kind, conversation_id=conversation_id, title=title,
                                  settings=settings)

    async def _create(self, timeline_id: str, kind: str, *, conversation_id: str | None, title: str | None,
                      settings: JSON | None, conn: Connection | None = None) -> TimelineInfo:
        _check_id(timeline_id, "timeline_id")
        if kind not in TIMELINE_KINDS:
            raise ValueError(f"Timeline kind must be one of {sorted(TIMELINE_KINDS)}")
        if title is not None and len(title) > 200:
            raise ValueError("title is at most 200 characters")
        settings = dict(settings or {})
        if "retain_audio" in settings and not isinstance(settings["retain_audio"], bool):
            raise ValueError("settings.retain_audio must be a boolean")

        def operation(conn: Connection) -> TimelineInfo:
            row = _row(conn, timeline_id)
            if row is not None:
                if row["owner_id"] != self.owner_id:
                    raise UnknownTimeline(timeline_id)
                if (row["kind"], row["conversation_id"], row["link"]) != (kind, conversation_id, None):
                    raise ValueError("A timeline with this id already exists with a different kind or conversation")
                return TimelineInfo.from_row(row)
            values = dict(id=timeline_id, owner_id=self.owner_id, kind=kind, conversation_id=conversation_id,
                          parent_id=None, parent_seq=None, link=None, root_id=None, head_id=None,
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
        """This owner's conversations and sessions (not branches), newest first;
        ``parent_id`` lists the sessions of one timeline. Pass ``next_before`` back as
        ``before`` for the next page."""
        limit = max(1, min(int(limit), 500))
        cursor = _decode_cursor(before) if before else None

        def operation(conn: Connection) -> TimelinePage:
            t = s.timelines
            statement = select(t).where(t.c.owner_id == self.owner_id, t.c.root_id.is_(None))
            if kind is not None:
                statement = statement.where(t.c.kind == kind)
            if parent_id is not None:
                row = self._require(conn, parent_id)
                ids = [x.id for x in _segments(conn, _row(conn, row["head_id"]) if row["head_id"] else row)]
                statement = statement.where(t.c.parent_id.in_(ids), t.c.link == "session")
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
            row = self._require(conn, timeline_id)
            ids = [row["head_id"], row["id"]] if row["head_id"] else [row["id"]]
            for identifier in ids:
                self._require(conn, identifier, lock=True)
            merged = {**dict(row["settings"] or {}), **settings}
            revision = self._t._bump(conn, timeline_id)
            conn.execute(update(s.timelines).where(s.timelines.c.id.in_(ids)).values(settings=merged))
            return TimelineInfo.from_row({**row, "settings": merged, "revision": revision})
        return await self.store.call(operation)

    async def delete(self, timeline_id: str) -> int:
        """Delete a timeline with its branches, sessions, beats and derivations. Files are
        not deleted: they belong to the owner's file store. Returns the number of
        timelines removed."""
        def operation(conn: Connection) -> int:
            root = self._require(conn, timeline_id, lock=True)
            if root["root_id"] is not None:
                raise ValueError("Delete the conversation, not one of its branches")
            order, frontier = [root["id"]], [root["id"]]
            while frontier:
                children = [r[0] for r in conn.execute(select(s.timelines.c.id).where(
                    s.timelines.c.parent_id.in_(frontier)))]
                order.extend(children)
                frontier = children
            conn.execute(update(s.timelines).where(s.timelines.c.id == root["id"]).values(head_id=None))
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
                     occurred_at: float | None = None, pending: bool = False,
                     meta: JSON | None = None) -> Beat:
        """Append one beat. Repeating a ``client_ref`` returns the stored beat unchanged.

        Media parts must name a ready file of this owner. An audio part gets a pending
        ``transcript`` unless the beat also has a spoken text part; an image gets a
        pending ``description``; a document file (PDF, text, Office) a pending
        ``extraction``.

        ``meta`` is the host's own small JSON object about the beat (at most
        4,000 characters), stored as given and never interpreted.

        ``pending=True`` records a message the host is still handling, such as a request
        waiting for its answer: finish it with :meth:`complete_beat` or :meth:`fail_beat`.
        The transcript of a pending voice beat becomes the beat's own spoken text.
        """
        parts = tuple(parts)
        relations = tuple(relations)
        self._validate_beat(actor_type, kind, parts, relations, client_ref, actor_id)
        if meta is not None and (not isinstance(meta, dict) or len(
                json.dumps(meta, ensure_ascii=False, default=str)) > MAX_META_CHARS):
            raise ValueError(f"meta is a JSON object of at most {MAX_META_CHARS} characters")

        def operation(conn: Connection) -> Beat:
            return self._append(conn, timeline_id, actor_type, parts, actor_id=actor_id, kind=kind,
                                relations=relations, client_ref=client_ref,
                                occurred_at=occurred_at, pending=pending, meta=meta)
        try:
            return await _restore_one(self.store, await self.store.call(operation))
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
                occurred_at: float | None, pending: bool = False, meta: JSON | None = None) -> Beat:
        timeline = self._write_target(conn, timeline_id)
        target = timeline["id"]
        b = s.timeline_beats
        if client_ref is not None:
            existing = conn.execute(select(b).where(
                _lineage(b.c.timeline_id, b.c.seq, _segments(conn, timeline)),
                b.c.client_ref == client_ref)).mappings().first()
            if existing is not None:
                return Beat.from_row(existing)
        if timeline["state"] != "open":
            raise TimelineClosed(timeline_id)
        parts = self._resolve_media(conn, parts)
        for relation in relations:
            if relation.type in {"references", "session"}:
                self._require(conn, relation.timeline_id or "")
            if relation.type == "reply_to" and not 0 < int(relation.seq or 0) < int(timeline["next_seq"]):
                raise ValueError("reply_to names an existing beat of this conversation")
        now = self._t._now(conn)
        seq = int(timeline["next_seq"])
        revision = self._t._bump(conn, target)
        conn.execute(update(s.timelines).where(s.timelines.c.id == target).values(next_seq=seq + 1))
        stored, text = _pack(parts)
        values = dict(timeline_id=target, seq=seq, kind=kind, actor_type=actor_type, actor_id=actor_id,
                      parts=stored, relations=[r.to_json() for r in relations],
                      text=text, client_ref=client_ref,
                      occurred_at=now if occurred_at is None else float(occurred_at),
                      created_at=now, revision=revision, state="pending" if pending else "complete",
                      error=None, meta=meta or None)
        conn.execute(insert(b).values(**values))
        spoken = any(p.type == "text" and p.spoken for p in parts)
        for index, part in enumerate(parts):
            if part.type == "audio" and not spoken:
                self._t._enqueue(conn, target, seq, index, "transcript", now=now, revision=revision)
            elif part.type == "image":
                self._t._enqueue(conn, target, seq, index, "description", now=now, revision=revision)
            elif part.type == "file" and EXTRACTABLE.match(part.media_type or ""):
                self._t._enqueue(conn, target, seq, index, "extraction", now=now, revision=revision)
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

    async def by_client_ref(self, timeline_id: str, client_ref: str, *, follow_head: bool = True) -> Beat | None:
        def operation(conn: Connection) -> Beat | None:
            _, _, segments = self._view(conn, timeline_id, follow_head=follow_head)
            b = s.timeline_beats
            row = conn.execute(select(b).where(_lineage(b.c.timeline_id, b.c.seq, segments),
                                               b.c.client_ref == client_ref)).mappings().first()
            return Beat.from_row(row) if row else None
        return await _restore_one(self.store, await self.store.call(operation, write=False))

    async def beat(self, timeline_id: str, seq: int, *, follow_head: bool = True) -> Beat | None:
        def operation(conn: Connection) -> Beat | None:
            try:
                holder = self._locate(conn, timeline_id, seq, follow_head=follow_head)
            except LookupError as error:
                if isinstance(error, UnknownTimeline):
                    raise
                return None
            row = conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == holder, s.timeline_beats.c.seq == seq)).mappings().first()
            return Beat.from_row(row) if row else None
        return await _restore_one(self.store, await self.store.call(operation, write=False))

    async def beats(self, timeline_id: str, *, after_seq: int | None = None, before_seq: int | None = None,
                    limit: int = 100, follow_head: bool = True) -> list[Beat]:
        """Beats in ``seq`` order along the conversation's lineage. ``before_seq`` pages
        backwards (the newest first page is ``before_seq=None, after_seq=None``: the latest
        ``limit`` beats)."""
        limit = max(1, min(int(limit), 500))

        def operation(conn: Connection) -> list[Beat]:
            _, _, segments = self._view(conn, timeline_id, follow_head=follow_head)
            b = s.timeline_beats
            statement = select(b).where(_lineage(b.c.timeline_id, b.c.seq, segments))
            if after_seq is not None:
                rows = conn.execute(statement.where(b.c.seq > after_seq).order_by(b.c.seq).limit(limit)).mappings()
                return [Beat.from_row(r) for r in rows]
            if before_seq is not None:
                statement = statement.where(b.c.seq < before_seq)
            newest = conn.execute(statement.order_by(b.c.seq.desc()).limit(limit)).mappings().all()
            return [Beat.from_row(r) for r in reversed(newest)]
        return await restore_archived(self.store, await self.store.call(operation, write=False))

    async def complete_beat(self, timeline_id: str, seq: int) -> Beat:
        """A pending beat was handled. Final: a complete beat never changes state again."""
        return await self._finish(timeline_id, seq, "complete", None)

    async def fail_beat(self, timeline_id: str, seq: int, error: str) -> Beat:
        """A pending beat could not be handled. ``error`` is a short safe code such as
        ``provider_unavailable``, optionally ``code: message for people``. The failure is
        kept for analysis; :meth:`retry` continues the conversation in a branch."""
        return await self._finish(timeline_id, seq, "failed", _check_error(error))

    async def _finish(self, timeline_id: str, seq: int, state: str, error: str | None) -> Beat:
        def operation(conn: Connection) -> Beat:
            holder = self._locate(conn, timeline_id, seq)
            self._require(conn, holder, lock=True)
            return self._t._finish_beat(conn, holder, seq, state, error)
        return await self.store.call(operation)

    async def retry(self, timeline_id: str, seq: int, *, branch_id: str | None = None) -> tuple[TimelineInfo, Beat]:
        """Retry the failed last beat of a conversation.

        The conversation continues in a new branch that keeps every beat before ``seq``
        and holds a pending copy of the failed beat (same parts, actor and ``client_ref``);
        the branch becomes the conversation's head. The failed beat stays where it was,
        with its error, for analysis. Only the last beat can be retried. Repeating a call
        with the same ``branch_id`` returns the same branch and beat.
        """
        branch_id = _check_id(branch_id or "branch-" + secrets.token_hex(12), "branch_id")
        seq = int(seq)

        def operation(conn: Connection) -> tuple[TimelineInfo, Beat]:
            asked = self._require(conn, timeline_id)
            root = self._root(conn, asked)
            existing = _row(conn, branch_id)
            if existing is not None:
                if existing["owner_id"] != self.owner_id or existing["root_id"] != root["id"] \
                        or existing["parent_seq"] != seq - 1:
                    raise ValueError("branch_id is already used by another timeline")
                beat_row = conn.execute(select(s.timeline_beats).where(
                    s.timeline_beats.c.timeline_id == branch_id, s.timeline_beats.c.seq == seq)).mappings().one()
                return TimelineInfo.from_row(existing), Beat.from_row(beat_row)
            if root["link"] == "session":
                raise ValueError("Retry a beat of a conversation, not of a session")
            head = self._write_target(conn, root["id"])
            if head["state"] != "open":
                raise TimelineClosed(root["id"])
            if seq != int(head["next_seq"]) - 1:
                raise BeatStateError("Only the last beat of a conversation can be retried")
            segments = _segments(conn, head)
            holder = _holder(segments, seq)
            if holder is None:
                raise LookupError(f"No beat {seq}")
            failed = Beat.from_row(conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == holder.id, s.timeline_beats.c.seq == seq)).mappings().one())
            if failed.state != "failed":
                raise BeatStateError(f"Beat {seq} is {failed.state}; only a failed beat can be retried")
            keep = _holder(segments, seq - 1) if seq > 1 else None
            parent = keep.id if keep is not None else segments[-1].id
            now = self._t._now(conn)
            conn.execute(insert(s.timelines).values(
                id=branch_id, owner_id=self.owner_id, kind=root["kind"], conversation_id=root["conversation_id"],
                parent_id=parent, parent_seq=seq - 1, link="branch", root_id=root["id"], head_id=None,
                title=None, state="open", settings=dict(head["settings"] or {}), next_seq=seq, revision=1,
                created_at=now, closed_at=None))
            conn.execute(update(s.timelines).where(s.timelines.c.id == root["id"]).values(head_id=branch_id))
            beat = self._append(conn, branch_id, failed.actor_type, failed.parts, actor_id=failed.actor_id,
                                kind=failed.kind, relations=failed.relations, client_ref=failed.client_ref,
                                occurred_at=failed.occurred_at, pending=True,
                                meta=failed.meta)
            return TimelineInfo.from_row(_row(conn, branch_id)), beat
        return await self.store.call(operation)

    async def lineage(self, timeline_id: str) -> list[TimelineInfo]:
        """The timelines the conversation's current view is made of, newest first."""
        def operation(conn: Connection) -> list[TimelineInfo]:
            _, _, segments = self._view(conn, timeline_id)
            return [TimelineInfo.from_row(_row(conn, x.id)) for x in segments]
        return await self.store.call(operation, write=False)

    async def branches(self, timeline_id: str) -> list[TimelineInfo]:
        """Every branch of a conversation, oldest first, including replaced ones."""
        def operation(conn: Connection) -> list[TimelineInfo]:
            root = self._root(conn, self._require(conn, timeline_id))
            return [TimelineInfo.from_row(r) for r in conn.execute(select(s.timelines).where(
                s.timelines.c.root_id == root["id"]).order_by(s.timelines.c.created_at, s.timelines.c.id)).mappings()]
        return await self.store.call(operation, write=False)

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
            existing = _row(conn, session_id)
            if existing is not None:
                asked = self._require(conn, parent_id)
                root = self._root(conn, asked)
                family = {asked["id"], root["id"], root["head_id"]}
                if existing["owner_id"] != self.owner_id or existing["link"] != "session" \
                        or existing["parent_id"] not in family and existing["parent_id"] not in {
                            r[0] for r in conn.execute(select(s.timelines.c.id).where(
                                s.timelines.c.root_id == root["id"]))}:
                    raise UnknownTimeline(session_id)
                beat = None
                if existing["parent_seq"] is not None:
                    beat = Beat.from_row(conn.execute(select(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == existing["parent_id"],
                        s.timeline_beats.c.seq == existing["parent_seq"])).mappings().one())
                return TimelineInfo.from_row(existing), beat
            parent = self._write_target(conn, parent_id)
            inherited = {**dict(parent["settings"] or {}), **dict(settings or {})}
            # Create the child first: the session relation must name an existing timeline.
            conn.execute(insert(s.timelines).values(
                id=session_id, owner_id=self.owner_id, kind=kind, conversation_id=None, parent_id=parent["id"],
                parent_seq=None, link="session", root_id=None, head_id=None, title=title, state="open",
                settings=inherited, next_seq=1, revision=1, created_at=self._t._now(conn), closed_at=None))
            beat = None
            if merge:
                beat = self._append(conn, parent["id"], "system",
                                    (Part("data", data={"session": session_id, "kind": kind}),),
                                    actor_id=actor_id, kind="session",
                                    relations=(Relation("session", session_id),), client_ref=client_ref,
                                    occurred_at=None)
                conn.execute(update(s.timelines).where(s.timelines.c.id == session_id).values(parent_seq=beat.seq))
            return TimelineInfo.from_row(_row(conn, session_id)), beat
        return await self.store.call(operation)

    async def close(self, timeline_id: str, *, summarize: bool = True) -> TimelineInfo:
        """Close a timeline. A closed session queues its short and detailed summaries (its
        transcript is rendered from its beats on demand). Closing again changes nothing."""
        def operation(conn: Connection) -> TimelineInfo:
            row = self._require(conn, timeline_id)
            ids = [row["head_id"], row["id"]] if row["head_id"] else [row["id"]]
            head = self._require(conn, ids[0], lock=True)
            row = self._require(conn, row["id"], lock=True)
            if row["state"] == "closed":
                return TimelineInfo.from_row(row)
            now = self._t._now(conn)
            conn.execute(update(s.timelines).where(s.timelines.c.id.in_(ids)).values(state="closed", closed_at=now))
            last = int(head["next_seq"]) - 1
            if summarize and last > 0 and (row["link"] == "session" or row["kind"] == "speech"):
                for kind in SESSION_SUMMARIES:
                    self._t._enqueue(conn, timeline_id, 0, 0, kind, now=now)
            else:
                self._t._bump(conn, timeline_id)
            fresh = _row(conn, timeline_id)
            self._t._touch_parent(conn, fresh)
            return TimelineInfo.from_row(fresh)
        return await self.store.call(operation)

    # ----------------------------------------------------------- derivations
    async def derivations(self, timeline_id: str, *, seq: int | None = None,
                          kinds: Iterable[str] | None = None, after_seq: int = -1,
                          limit: int = 500, follow_head: bool = True) -> list[Derivation]:
        """Derivations in (seq, part, kind) order along the conversation's lineage. Page
        with ``after_seq`` = the last seq returned: a full page never ends in the middle of
        one beat's derivations."""
        limit = max(1, min(int(limit), 1000))

        def operation(conn: Connection) -> list[Derivation]:
            _, _, segments = self._view(conn, timeline_id, follow_head=follow_head)
            d = s.timeline_derivations
            statement = select(d).where(_lineage(d.c.timeline_id, d.c.seq, segments), d.c.seq > after_seq)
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
                and d.kind in {"transcript", "description", "extraction"} and d.text}
            for beat in beats:
                line = f"{speaker(beat)}: {render_beat_text(beat, derived)}"
                lines.append(line)
                size += len(line) + 1
                while size > max_chars and len(lines) > 1:
                    size -= len(lines.pop(0)) + 1
            after = beats[-1].seq
        return "\n".join(lines)[-max_chars:]

    def _derivation_target(self, conn: Connection, timeline_id: str, seq: int) -> Any:
        """The locked timeline a derivation of ``seq`` belongs to: the one holding the beat,
        or for seq 0 (the whole timeline) the conversation's root."""
        if seq:
            return self._require(conn, self._locate(conn, timeline_id, seq), lock=True)
        row = self._require(conn, timeline_id)
        return self._require(conn, row["root_id"] or row["id"], lock=True)

    async def request(self, timeline_id: str, kind: DerivationKind, *, seq: int = 0, part: int = 0) -> Derivation:
        """Queue (or refresh) a derivation. A refresh keeps the previous text readable."""
        def operation(conn: Connection) -> Derivation:
            target = self._derivation_target(conn, timeline_id, seq)["id"]
            if seq:
                beat = conn.execute(select(s.timeline_beats.c.parts).where(
                    s.timeline_beats.c.timeline_id == target, s.timeline_beats.c.seq == seq)).first()
                if beat is None or not 0 <= part < len(beat[0]):
                    raise LookupError(f"No beat {seq} part {part}")
            elif part:
                raise ValueError("A whole-timeline derivation has part 0")
            self._t._enqueue(conn, target, seq, part, kind, now=self._t._now(conn))
            return Derivation.from_row(conn.execute(select(s.timeline_derivations).where(
                s.timeline_derivations.c.timeline_id == target, s.timeline_derivations.c.seq == seq,
                s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)).mappings().one())
        return await self.store.call(operation)

    async def put_derivation(self, timeline_id: str, kind: DerivationKind, text: str, *, producer: str,
                             seq: int = 0, part: int = 0, version: str | None = None,
                             through_seq: int = 0, data: JSON | None = None) -> Derivation:
        """Store a derivation produced outside the worker, for example a transcript that a
        speech model or the phone already made. A transcript of a pending beat is written
        into the beat itself."""
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"A derivation text must be at most {MAX_TEXT_CHARS} characters")
        if kind not in DERIVATION_KINDS:
            raise ValueError(f"Unknown derivation kind {kind!r}")

        def operation(conn: Connection) -> Derivation:
            row = self._derivation_target(conn, timeline_id, seq)
            target = row["id"]
            if seq and conn.execute(select(s.timeline_beats.c.seq).where(
                    s.timeline_beats.c.timeline_id == target, s.timeline_beats.c.seq == seq)).first() is None:
                raise LookupError(f"No beat {seq}")
            now = self._t._now(conn)
            if not (kind == "transcript" and seq and self._t._transcript_into_beat(
                    conn, target, seq, part, text, producer=producer, version=version, now=now)):
                self._t._store_ready(conn, target, seq, part, kind, text=text, producer=producer,
                                     version=version, through_seq=through_seq, now=now, data=data)
            if seq == 0:
                self._t._touch_parent(conn, row)
            return Derivation.from_row(conn.execute(select(s.timeline_derivations).where(
                s.timeline_derivations.c.timeline_id == target, s.timeline_derivations.c.seq == seq,
                s.timeline_derivations.c.part == part, s.timeline_derivations.c.kind == kind)).mappings().one())
        return await self.store.call(operation)

    async def fail_derivation(self, timeline_id: str, kind: DerivationKind, error: str, *, seq: int = 0,
                              part: int = 0) -> Derivation:
        """Record that a derivation produced outside the worker failed for good (for example
        text to speech run by the host). A previous text stays readable."""
        code = _check_error(error)
        if kind not in DERIVATION_KINDS:
            raise ValueError(f"Unknown derivation kind {kind!r}")

        def operation(conn: Connection) -> Derivation:
            target = self._derivation_target(conn, timeline_id, seq)["id"]
            d = s.timeline_derivations
            key = and_(d.c.timeline_id == target, d.c.seq == seq, d.c.part == part, d.c.kind == kind)
            now = self._t._now(conn)
            revision = self._t._bump(conn, target)
            values = dict(state="failed", lease_owner=None, lease_until=0, last_error=code, revision=revision,
                          updated_at=now)
            if conn.execute(update(d).where(key).values(**values)).rowcount == 0:
                if seq and conn.execute(select(s.timeline_beats.c.seq).where(
                        s.timeline_beats.c.timeline_id == target, s.timeline_beats.c.seq == seq)).first() is None:
                    raise LookupError(f"No beat {seq}")
                conn.execute(insert(d).values(timeline_id=target, seq=seq, part=part, kind=kind, through_seq=0,
                                              attempts=0, retry_at=0, created_at=now, **values))
            return Derivation.from_row(conn.execute(select(d).where(key)).mappings().one())
        return await self.store.call(operation)

    # ---------------------------------------------------------------- reading
    async def changes(self, timeline_id: str, *, after: int = 0, limit: int = 200) -> Changes:
        """Beats and derivations of the conversation's current lineage changed after
        revision ``after``, with the sessions their session beats stand for. When ``more``
        is true, call again with ``revision``. When ``head`` differs from the one seen
        before, a retry replaced the end of the conversation: read it again."""
        limit = max(1, min(int(limit), 1000))

        def operation(conn: Connection) -> Changes:
            row, head, segments = self._view(conn, timeline_id)
            counter = self._root(conn, row)
            b, d = s.timeline_beats, s.timeline_derivations
            beats = [Beat.from_row(r) for r in conn.execute(select(b).where(
                _lineage(b.c.timeline_id, b.c.seq, segments), b.c.revision > after)
                .order_by(b.c.revision, b.c.seq).limit(limit + 1)).mappings()]
            derivations = [Derivation.from_row(r) for r in conn.execute(select(d).where(
                _lineage(d.c.timeline_id, d.c.seq, segments), d.c.revision > after).order_by(d.c.revision)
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
                revision = int(counter["revision"])
            sessions = Timelines._sessions(conn, [x.session_id for x in beats if x.session_id])
            return Changes(TimelineInfo.from_row(row), revision, tuple(beats), tuple(derivations), sessions, more,
                           head["id"])
        changes = await self.store.call(operation, write=False)
        return dataclasses.replace(changes, beats=tuple(await restore_archived(self.store, changes.beats)))

    async def search(self, timeline_id: str, query: str, *, limit: int = 8,
                     include_sessions: bool = True) -> list[SearchHit]:
        """Bounded case-insensitive text match over the conversation's beats and ready
        derivations, newest first. Sessions are searched too. Needs no search index."""
        query = " ".join(str(query).split())[:200]
        if len(query) < 2:
            raise ValueError("Search for at least two characters")
        limit = max(1, min(int(limit), 50))
        pattern = "%" + _escape_like(query.lower()) + "%"

        def operation(conn: Connection) -> list[SearchHit]:
            _, _, segments = self._view(conn, timeline_id)
            b, d = s.timeline_beats, s.timeline_derivations
            beat_scope = _lineage(b.c.timeline_id, b.c.seq, segments)
            derivation_scope = _lineage(d.c.timeline_id, d.c.seq, segments)
            if include_sessions:
                sessions = [r[0] for r in conn.execute(select(s.timelines.c.id).where(
                    s.timelines.c.parent_id.in_([x.id for x in segments]), s.timelines.c.link == "session",
                    s.timelines.c.owner_id == self.owner_id))]
                if sessions:
                    beat_scope = or_(beat_scope, b.c.timeline_id.in_(sessions))
                    derivation_scope = or_(derivation_scope, d.c.timeline_id.in_(sessions))
            hits = [SearchHit(r[0], int(r[1]), "beat", _snippet(r[2], query)) for r in conn.execute(
                select(b.c.timeline_id, b.c.seq, b.c.text).where(
                    beat_scope, func.lower(b.c.text).like(pattern, escape="\\"))
                .order_by(b.c.created_at.desc()).limit(limit))]
            hits += [SearchHit(r[0], int(r[1]), r[3], _snippet(r[2] or "", query)) for r in conn.execute(
                select(d.c.timeline_id, d.c.seq, d.c.text, d.c.kind).where(
                    derivation_scope, d.c.state == "ready", d.c.kind != "briefing",
                    func.lower(d.c.text).like(pattern, escape="\\"))
                .order_by(d.c.updated_at.desc()).limit(limit))]
            return hits[:limit]
        return await self.store.call(operation, write=False)

    async def window(self, timeline_id: str, *, before_seq: int | None = None, limit: int = 100):
        """A page of the conversation's beats (newest first page by default) with their
        derivations, the briefing and the sessions their session beats stand for. Used by
        projections."""
        limit = max(1, min(int(limit), 500))

        def operation(conn: Connection):
            row, _, segments = self._view(conn, timeline_id)
            root = self._root(conn, row)
            b, d = s.timeline_beats, s.timeline_derivations
            statement = select(b).where(_lineage(b.c.timeline_id, b.c.seq, segments))
            if before_seq is not None:
                statement = statement.where(b.c.seq < before_seq)
            beats = [Beat.from_row(r) for r in conn.execute(statement.order_by(b.c.seq.desc()).limit(limit)).mappings()]
            derivations: dict[tuple[int, int, str], Derivation] = {}
            if beats:
                low, high = beats[-1].seq, beats[0].seq
                for r in conn.execute(select(d).where(_lineage(d.c.timeline_id, d.c.seq, segments),
                                                      d.c.seq.between(low, high))).mappings():
                    item = Derivation.from_row(r)
                    derivations[(item.seq, item.part, item.kind)] = item
            briefing = conn.execute(select(d).where(d.c.timeline_id == root["id"], d.c.seq == 0,
                                                    d.c.kind == "briefing")).mappings().first()
            sessions = Timelines._sessions(conn, [x.session_id for x in beats if x.session_id])
            return (TimelineInfo.from_row(row), beats, derivations,
                    Derivation.from_row(briefing) if briefing else None, sessions)
        info, beats, derivations, briefing, sessions = await self.store.call(operation, write=False)
        return info, await restore_archived(self.store, beats), derivations, briefing, sessions


async def restore_archived(store: Any, beats: Sequence[Beat]) -> list[Beat]:
    """The beats with their text back from the history archive where it moved there.

    The archive moves the text of an SDK conversation's beats once the second-last
    summary covers them (see ``continuum_agent.archive``); the beat row and its parts
    stay. Text search does not reach archived text: summaries and derivations cover it.
    """
    beats = list(beats)
    candidates = [b for b in beats if not b.text and any(p.type == "text" for p in b.parts)]
    if not candidates:
        return beats
    wanted = {(b.timeline_id, b.seq) for b in candidates}

    def plan(conn: Connection) -> list[tuple[str, JSON]]:
        c, a = s.conversations, s.archive_segments
        out = []
        for row in conn.execute(select(c.c.id, c.c.timeline_id, c.c.archived_until).where(
                c.c.timeline_id.in_({t for t, _ in wanted}))).mappings():
            seqs = [q for t, q in wanted if t == row["timeline_id"] and q <= int(row["archived_until"])]
            if not seqs:
                continue
            out += [(row["timeline_id"], dict(m)) for m in conn.execute(select(a).where(
                a.c.conversation_id == row["id"], a.c.stream == "messages", a.c.first_id <= max(seqs),
                a.c.last_id >= min(seqs)).order_by(a.c.first_id)).mappings()
                if any(m["first_id"] <= q <= m["last_id"] for q in seqs)]
        return out
    segments = await store.call(plan, write=False)
    if not segments:
        return beats
    reader = getattr(store, "archive_reader", None)
    if reader is None:
        from .errors import ArchiveUnavailable
        raise ArchiveUnavailable("History archive is not configured")
    found: dict[tuple[str, int], JSON] = {}
    for timeline_id, manifest in segments:
        for record in await reader.load(manifest):
            if record["type"] == "beats" and (timeline_id, record["row"]["seq"]) in wanted:
                found[(timeline_id, record["row"]["seq"])] = record["row"]
    out = []
    for beat in beats:
        cold = found.get((beat.timeline_id, beat.seq))
        out.append(beat if cold is None else dataclasses.replace(
            beat, parts=_unpack(cold["parts"], cold["text"]), text=cold["text"]))
    return out


async def _restore_one(store: Any, beat: Beat | None) -> Beat | None:
    return None if beat is None else (await restore_archived(store, [beat]))[0]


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
    return f"[file {label}]\n{derived}" if derived else f"[file {label}]"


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
