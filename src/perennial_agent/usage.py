"""Token usage as running totals: what was used, never what it cost.

Each model call adds its tokens to one row per token type, keyed by 15-minute UTC bucket,
project, vendor, key, model, service tier and prompt size band. The write shares the
transaction of the ``model.usage.recorded`` event, so both happen or neither does. Totals
have no tie to conversations and survive their archiving and deletion. They are estimates:
calls in flight during a crash are missed, and embedding calls are not counted.

Token types do not overlap, so they can be summed and priced one by one: ``input``,
``cache_read``, ``cache_write`` (``cache_write_5m``, ``_30m``, ``_1h``, ``_12h`` when the
provider says how long the cache lives), ``output``, ``reasoning``, ``input_audio`` and
``output_audio``. ``unreported`` counts calls whose provider reported no usage.

A project is a dot path such as ``acme.website.checkout``; a query on ``acme`` includes
everything below it.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from . import schema as s
from .types import JSON

if TYPE_CHECKING:
    from .generation import UsageRecord
    from .store import Store

logger = logging.getLogger(__name__)

BUCKET_SECONDS = 900
# A call belongs to the highest of these that its prompt exceeds (0: none).
PROMPT_BANDS = (32_000, 128_000, 200_000, 256_000, 272_000, 512_000)
GROUPS = ("project", "vendor", "key", "model", "service_tier", "prompt_band", "day")
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CACHE_LIFETIMES = {
    "ttl_30m_tokens": "cache_write_30m", "ttl_12h_tokens": "cache_write_12h",
    "ephemeral_5m_input_tokens": "cache_write_5m", "ephemeral_1h_input_tokens": "cache_write_1h"}
_KNOWN_DETAILS = frozenset({
    "cached_tokens", "cache_write_tokens", "cache_write_tokens_details", "audio_tokens",
    "text_tokens", "image_tokens", "reasoning_tokens", "accepted_prediction_tokens",
    "rejected_prediction_tokens"})
_reported_unknown: set[str] = set()


def check_project(project: str | None) -> str:
    """The stored form of a project path; ``""`` for none."""
    if project is None or project == "":
        return ""
    if (not isinstance(project, str) or len(project) > 200 or len(project.split(".")) > 8
            or not all(_SEGMENT.match(part) for part in project.split("."))):
        raise ValueError("A project is up to 8 dot-separated names of letters, digits, _ and -")
    return project


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _mapping(value: object) -> JSON:
    return value if isinstance(value, dict) else {}


def _first(*values: object) -> int:
    return next((_count(value) for value in values if value is not None), 0)


def token_types(usage: JSON) -> dict[str, int]:
    """A provider's usage object as non-overlapping token counts (zeros left out).

    Understands the OpenAI shapes (Chat Completions and Responses, also used by
    OpenRouter and most compatible servers), DeepSeek's cache fields and the Claude Code
    backend. Cache reads and writes and audio are part of the reported input total;
    reasoning and audio are part of the reported output total."""
    total_in = _first(usage.get("prompt_tokens"), usage.get("input_tokens"))
    total_out = _first(usage.get("completion_tokens"), usage.get("output_tokens"))
    input_details = _mapping(usage.get("prompt_tokens_details", usage.get("input_tokens_details")))
    output_details = _mapping(usage.get("completion_tokens_details",
                                        usage.get("output_tokens_details")))
    for details in (input_details, output_details):
        for name in details.keys() - _KNOWN_DETAILS - _reported_unknown:
            _reported_unknown.add(name)
            logger.warning("unknown_usage_field", extra={"field": str(name)[:64]})
    cache_read = _first(input_details.get("cached_tokens"), usage.get("cached_tokens"),
                        usage.get("prompt_cache_hit_tokens"), usage.get("cache_read_input_tokens"))
    cache_write = _first(input_details.get("cache_write_tokens"),
                         usage.get("cache_creation_input_tokens"))
    lifetimes = {**_mapping(usage.get("cache_creation")),
                 **_mapping(input_details.get("cache_write_tokens_details"))}
    result = {kind: _count(lifetimes.get(name)) for name, kind in _CACHE_LIFETIMES.items()}
    result["cache_write"] = max(0, cache_write - sum(result.values()))
    audio_in = _count(input_details.get("audio_tokens"))
    audio_out = _count(output_details.get("audio_tokens"))
    reasoning = _count(output_details.get("reasoning_tokens"))
    result.update(
        cache_read=cache_read, input_audio=audio_in, output_audio=audio_out, reasoning=reasoning,
        input=max(0, total_in - cache_read - cache_write - audio_in),
        # A provider that reports reasoning outside its output total keeps both whole.
        output=total_out - audio_out if reasoning + audio_out > total_out
        else total_out - reasoning - audio_out)
    return {kind: count for kind, count in result.items() if count > 0}


def prompt_band(input_tokens: int) -> int:
    return max((band for band in PROMPT_BANDS if input_tokens > band), default=0)


def add_call(store: Store, conn: Connection, usage: UsageRecord) -> str:
    """Add one call to the totals inside the caller's transaction; returns its project."""
    project = conn.scalar(select(s.runs.c.project).where(s.runs.c.id == usage.run_id)) or ""
    if not usage.model_invoked:
        return project
    counts = dict(usage.token_types)
    if usage.usage_source == "unavailable":
        if usage.status != "success":
            return project
        counts = {"unreported": 1}
    bucket = int(store._now(conn) // BUCKET_SECONDS) * BUCKET_SECONDS
    table = s.usage_totals
    insert = sqlite_insert if store.sqlite else pg_insert
    # In a fixed order, so concurrent calls lock shared rows the same way.
    for kind, count in sorted(counts.items()):
        statement = insert(table).values(
            bucket=bucket, project=project, vendor=usage.vendor, key=usage.key,
            model=usage.model[:200], service_tier=usage.service_tier,
            prompt_band=prompt_band(usage.input_tokens or 0), token_type=kind, tokens=count)
        conn.execute(statement.on_conflict_do_update(
            index_elements=list(table.primary_key),
            set_={"tokens": table.c.tokens + statement.excluded.tokens}))
    return project


class Usage:
    """Queries over the totals of one database."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def totals(self, *, project: str | None = None, vendor: str | None = None,
                     key: str | None = None, model: str | None = None,
                     since: datetime | None = None, until: datetime | None = None,
                     group_by: Sequence[str] = ("vendor", "model"),
                     depth: int | None = None) -> list[JSON]:
        """Summed tokens per group: ``[{<group>: value, ..., "tokens": {type: count}}]``.

        ``project`` covers that path and everything below it. ``since`` (inclusive) and
        ``until`` (exclusive) are aware datetimes, applied to the 15-minute buckets.
        ``depth`` cuts project paths to that many names, to roll subprojects up."""
        rows = await self._rows(group_by, depth, ("token_type",), project=project, vendor=vendor,
                                key=key, model=model, since=since, until=until)
        groups: dict[tuple, dict[str, int]] = {}
        for values, row in rows:
            tokens = groups.setdefault(values, {})
            tokens[row["token_type"]] = tokens.get(row["token_type"], 0) + int(row["tokens"])
        return [{**dict(zip(group_by, values, strict=True)), "tokens": tokens}
                for values, tokens in sorted(groups.items())]

    async def costs(self, *, project: str | None = None, vendor: str | None = None,
                    key: str | None = None, model: str | None = None,
                    since: datetime | None = None, until: datetime | None = None,
                    group_by: Sequence[str] = ("vendor", "model"),
                    depth: int | None = None) -> list[JSON]:
        """What the usage costs by today's price rules (``prices``), per group:
        ``{<group>: value, ..., "tokens", "cost": {currency: text}, "unpriced": {type:
        count}, "unreported_calls"}``. Amounts are decimal text; currencies are never
        converted. Takes the arguments of :meth:`totals`."""
        from .prices import MILLION, PriceTable, load_rules, money

        priced_by = ("bucket", "vendor", "model", "service_tier", "prompt_band", "token_type")
        rows = await self._rows(group_by, depth, priced_by, project=project, vendor=vendor,
                                key=key, model=model, since=since, until=until)
        table = PriceTable(await self.store.call(load_rules, write=False))
        groups: dict[tuple, JSON] = {}
        for values, row in rows:
            group = groups.setdefault(values, {"tokens": {}, "cost": {}, "unpriced": {},
                                               "unreported_calls": 0})
            kind, count = row["token_type"], int(row["tokens"])
            if kind == "unreported":
                group["unreported_calls"] += count
                continue
            group["tokens"][kind] = group["tokens"].get(kind, 0) + count
            rule = table.find(**{name: row[name] for name in priced_by})
            if rule is None:
                group["unpriced"][kind] = group["unpriced"].get(kind, 0) + count
            else:
                currency = rule["currency"]
                group["cost"][currency] = group["cost"].get(currency, Decimal(0)) \
                    + count * Decimal(rule["price"]) / MILLION
        for group in groups.values():
            group["cost"] = {currency: money(value) for currency, value in group["cost"].items()}
        return [{**dict(zip(group_by, values, strict=True)), **group}
                for values, group in sorted(groups.items())]

    async def _rows(self, group_by: Sequence[str], depth: int | None, detail: tuple[str, ...], *,
                    project: str | None, vendor: str | None, key: str | None, model: str | None,
                    since: datetime | None, until: datetime | None) -> list[tuple[tuple, JSON]]:
        """Sums over the group and detail columns, each with its group's values."""
        unknown = set(group_by) - set(GROUPS)
        if unknown:
            raise ValueError(f"group_by accepts {', '.join(GROUPS)}")
        if depth is not None and depth < 1:
            raise ValueError("depth must be at least 1")
        table = s.usage_totals
        conditions = []
        if project:
            path = check_project(project)
            conditions.append(or_(table.c.project == path,
                                  func.substr(table.c.project, 1, len(path) + 1) == path + "."))
        for column, value in ((table.c.vendor, vendor), (table.c.key, key), (table.c.model, model)):
            if value is not None:
                conditions.append(column == value)
        for moment, condition in ((since, table.c.bucket.__ge__), (until, table.c.bucket.__lt__)):
            if moment is not None:
                if moment.tzinfo is None:
                    raise ValueError("since and until need a time zone")
                conditions.append(condition(int(moment.timestamp())))
        columns = {name: (table.c.bucket // 86400).label("day") if name == "day" else table.c[name]
                   for name in (*group_by, *detail)}
        query = select(*columns.values(), func.sum(table.c.tokens).label("tokens")) \
            .where(*conditions).group_by(*columns.values())
        rows = await self.store.call(
            lambda conn: [dict(row) for row in conn.execute(query).mappings()], write=False)

        def shown(name: str, value: Any) -> Any:
            if name == "day":
                return datetime.fromtimestamp(int(value) * 86400, UTC).date().isoformat()
            if name == "project" and depth is not None:
                return ".".join(value.split(".")[:depth])
            return value
        return [(tuple(shown(name, row[name]) for name in group_by), row) for row in rows]
