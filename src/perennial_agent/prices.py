"""Price rules and the cost of the usage totals. Costs are computed when asked, never stored.

A rule prices one token type of one vendor's model, per million tokens, from ``valid_from``
until ``valid_to`` (either may be open). It can be limited to a service tier, to prompts
above a size band, and to a recurring window such as a nightly off-peak discount. Changing
a price is adding a rule: the usage totals are never rewritten.

Of the rules that apply to a count, the first difference in this order wins: the exact token
type before its parent (``cache_write_30m`` falls back to ``cache_write``, ``reasoning`` to
``output``), the call's service tier before any tier, the largest prompt size, a recurring
window before a plain rule, and the latest ``valid_from``. A count no rule covers is
reported as unpriced, not as free. Times apply to the 15-minute bucket of the usage.
"""
from __future__ import annotations

import builtins
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete, insert, select, update
from sqlalchemy.engine import Connection

from . import schema as s
from .types import JSON
from .usage import BUCKET_SECONDS, PROMPT_BANDS

if TYPE_CHECKING:
    from .store import Store

TOKEN_TYPES = ("input", "cache_read", "cache_write", "cache_write_5m", "cache_write_30m",
               "cache_write_1h", "cache_write_12h", "output", "reasoning", "input_audio",
               "output_audio")
_PARENTS = {**{name: "cache_write" for name in TOKEN_TYPES if name.startswith("cache_write_")},
            "reasoning": "output"}
MILLION = Decimal(1_000_000)
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):(00|15|30|45)$")


def decimal_amount(value: object, maximum: Decimal, what: str) -> Decimal:
    """An amount of money from the host. Floats are refused: they cannot hold most
    amounts exactly."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError(f"{what} is a decimal string, int or Decimal")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{what} is not a number: {value!r}") from None
    if not number.is_finite() or number < 0 or number > maximum:
        raise ValueError(f"{what} is between 0 and {maximum}")
    return number


def currency_code(currency: object) -> str:
    if not isinstance(currency, str) or not _CURRENCY.match(currency):
        raise ValueError("currency is a 3-letter code such as USD")
    return currency


def money(value: Decimal) -> str:
    text = f"{value:.12f}".rstrip("0").rstrip(".")
    return text or "0"


def _boundary(moment: datetime | None, name: str) -> int | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        raise ValueError(f"{name} needs a time zone")
    seconds = moment.timestamp()
    if seconds < 0 or seconds % BUCKET_SECONDS:
        raise ValueError(f"{name} falls on a 15-minute step")
    return int(seconds)


def _recurrence(value: Mapping[str, Any] | None) -> JSON | None:
    if value is None:
        return None
    unknown = set(value) - {"start", "end", "timezone", "weekdays"}
    start, end = value.get("start"), value.get("end")
    if unknown or not isinstance(start, str) or not isinstance(end, str) \
            or not _CLOCK.match(start) or not _CLOCK.match(end) or start == end:
        raise ValueError("A recurrence has different start and end times (HH:MM on 15-minute steps), "
                         "a timezone and optional weekdays (0 is Monday)")
    zone = value.get("timezone")
    try:
        ZoneInfo(str(zone))
    except (KeyError, ValueError, OSError):
        raise ValueError(f"Unknown time zone: {zone!r}") from None
    days = value.get("weekdays", range(7))
    if not days or any(isinstance(d, bool) or d not in range(7) for d in days):
        raise ValueError("weekdays are numbers from 0 (Monday) to 6")
    return {"start": start, "end": end, "timezone": zone, "weekdays": sorted(set(days))}


def _in_window(recurrence: JSON, bucket: int) -> bool:
    local = datetime.fromtimestamp(bucket, UTC).astimezone(ZoneInfo(recurrence["timezone"]))
    clock, start, end = local.strftime("%H:%M"), recurrence["start"], recurrence["end"]
    day = local
    if start < end:
        if not start <= clock < end:
            return False
    elif clock < end:
        day = local - timedelta(days=1)  # a window over midnight belongs to the day it began
    elif clock < start:
        return False
    return day.weekday() in recurrence["weekdays"]


class PriceTable:
    """The rules of one database read once, to price many counts."""

    def __init__(self, rules: list[JSON]) -> None:
        self._rules: dict[tuple[str, str, str], list[JSON]] = {}
        for rule in rules:
            self._rules.setdefault((rule["vendor"], rule["model"], rule["token_type"]), []).append(rule)

    def find(self, *, vendor: str, model: str, service_tier: str, prompt_band: int,
             token_type: str, bucket: int) -> JSON | None:
        for name in (token_type, _PARENTS.get(token_type)):
            candidates = [
                rule for rule in self._rules.get((vendor, model, name or ""), ())
                if rule["service_tier"] in ("", service_tier)
                and rule["min_prompt_tokens"] <= prompt_band
                and (rule["valid_from"] is None or rule["valid_from"] <= bucket)
                and (rule["valid_to"] is None or bucket < rule["valid_to"])
                and (rule["recurrence"] is None or _in_window(rule["recurrence"], bucket))]
            if candidates:
                return max(candidates, key=lambda r: (
                    r["service_tier"] != "", r["min_prompt_tokens"], r["recurrence"] is not None,
                    r["valid_from"] or 0, r["created_at"]))
        return None


def _public(rule: JSON) -> JSON:
    def moment(value: int | None) -> str | None:
        return None if value is None else datetime.fromtimestamp(value, UTC).isoformat()
    return {"id": rule["id"], "vendor": rule["vendor"], "model": rule["model"],
            "token_type": rule["token_type"], "price": rule["price"], "currency": rule["currency"],
            "service_tier": rule["service_tier"], "min_prompt_tokens": rule["min_prompt_tokens"],
            "valid_from": moment(rule["valid_from"]), "valid_to": moment(rule["valid_to"]),
            "recurrence": rule["recurrence"]}


def load_rules(conn: Connection) -> list[JSON]:
    return [dict(row) for row in conn.execute(select(s.price_rules)).mappings()]


class Prices:
    """The price rules of one database."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def add(self, vendor: str, model: str, prices: Mapping[str, str | int | Decimal], *,
                  currency: str = "USD", valid_from: datetime | None = None,
                  valid_to: datetime | None = None, service_tier: str = "",
                  min_prompt_tokens: int = 0,
                  recurrence: Mapping[str, Any] | None = None) -> builtins.list[JSON]:
        """One rule per entry of ``prices`` (token type to price per million tokens), all
        or none. Without ``valid_from`` a rule also prices past usage."""
        if not prices or set(prices) - set(TOKEN_TYPES):
            raise ValueError(f"prices maps token types to prices: {', '.join(TOKEN_TYPES)}")
        currency_code(currency)
        if min_prompt_tokens not in (0, *PROMPT_BANDS):
            raise ValueError(f"min_prompt_tokens is 0 or one of {PROMPT_BANDS}")
        if not isinstance(model, str) or not 0 < len(model) <= 200 or len(service_tier) > 32:
            raise ValueError("A model id is 1-200 characters, a service tier at most 32")
        start, end = _boundary(valid_from, "valid_from"), _boundary(valid_to, "valid_to")
        if start is not None and end is not None and end <= start:
            raise ValueError("valid_to is after valid_from")
        common: JSON = {
            "vendor": vendor, "model": model, "currency": currency, "valid_from": start,
            "valid_to": end, "service_tier": service_tier, "min_prompt_tokens": min_prompt_tokens,
            "recurrence": _recurrence(recurrence)}
        checked = {kind: money(decimal_amount(value, MILLION, "A price per million tokens"))
                   for kind, value in prices.items()}
        table = s.price_rules

        def operation(conn: Connection) -> builtins.list[JSON]:
            if conn.scalar(select(s.vendors.c.id).where(s.vendors.c.label == vendor)) is None:
                raise KeyError(f"No vendor named {vendor}")
            existing = load_rules(conn)
            added = []
            for kind, value in checked.items():
                rule = {**common, "token_type": kind, "price": value}
                same = ("vendor", "model", "token_type", "service_tier", "min_prompt_tokens",
                        "valid_from", "recurrence")
                if any(all(old[name] == rule[name] for name in same) for old in existing):
                    raise ValueError(f"A {kind} rule with the same scope and start exists: "
                                     "remove it, or give the new price a later valid_from")
                rule.update(id=str(uuid4()), created_at=self.store._now(conn))
                conn.execute(insert(table).values(**rule))
                added.append(_public(rule))
            return added
        return await self.store.call(operation)

    async def list(self, *, vendor: str | None = None,
                   model: str | None = None) -> builtins.list[JSON]:
        rules = await self.store.call(load_rules, write=False)
        rules.sort(key=lambda r: (r["vendor"], r["model"], r["token_type"],
                                  r["valid_from"] or 0, r["created_at"]))
        return [_public(rule) for rule in rules
                if vendor in (None, rule["vendor"]) and model in (None, rule["model"])]

    async def end(self, rule_id: str, valid_to: datetime) -> JSON:
        """Stop a rule from ``valid_to`` on; usage before it keeps its price."""
        end = _boundary(valid_to, "valid_to")
        table = s.price_rules

        def operation(conn: Connection) -> JSON:
            row = conn.execute(select(table).where(table.c.id == rule_id)).mappings().first()
            if row is None:
                raise KeyError("No such price rule")
            if row["valid_from"] is not None and end is not None and end <= row["valid_from"]:
                raise ValueError("valid_to is after valid_from")
            conn.execute(update(table).where(table.c.id == rule_id).values(valid_to=end))
            return _public({**dict(row), "valid_to": end})
        return await self.store.call(operation)

    async def remove(self, rule_id: str) -> None:
        """Delete a rule entered by mistake: past costs change with it."""
        def operation(conn: Connection) -> None:
            if not conn.execute(delete(s.price_rules).where(s.price_rules.c.id == rule_id)).rowcount:
                raise KeyError("No such price rule")
        await self.store.call(operation)
