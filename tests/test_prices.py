"""Price rules and the costs computed from the usage totals."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import insert

from perennial_agent import Perennial
from perennial_agent import schema as s
from perennial_agent.prices import PriceTable

# A Monday.
MONDAY = datetime(2026, 3, 2, tzinfo=UTC)


@pytest_asyncio.fixture
async def platform(config):
    async with Perennial(config) as instance:
        await instance.vendors.add("work", base_url="https://api.example.com/v1")
        yield instance


async def used(platform, moment: datetime, token_type: str = "input", tokens: int = 1_000_000,
               **fields) -> None:
    values = {"bucket": int(moment.timestamp()), "project": "acme.web", "vendor": "work",
              "key": "main", "model": "m", "service_tier": "default", "prompt_band": 0,
              "token_type": token_type, "tokens": tokens, **fields}
    await platform._store.call(lambda c: c.execute(insert(s.usage_totals).values(**values)))


async def cost(platform, **filters) -> dict:
    [row] = await platform.usage.costs(group_by=(), **filters)
    return row


async def test_a_new_price_applies_from_its_date_and_past_usage_keeps_the_old(platform):
    await used(platform, MONDAY)
    await used(platform, MONDAY + timedelta(days=10))
    await platform.prices.add("work", "m", {"input": "2"})
    assert (await cost(platform))["cost"] == {"USD": "4"}
    await platform.prices.add("work", "m", {"input": "1.5"}, valid_from=MONDAY + timedelta(days=5))
    assert (await cost(platform))["cost"] == {"USD": "3.5"}
    with pytest.raises(ValueError, match="later valid_from"):
        await platform.prices.add("work", "m", {"input": "9"})


async def test_a_discount_window_lies_on_the_base_price(platform):
    for day in range(3):
        await used(platform, MONDAY + timedelta(days=day))
    await platform.prices.add("work", "m", {"input": "10"})
    [discount] = await platform.prices.add("work", "m", {"input": "1"}, valid_from=MONDAY + timedelta(days=1),
                                           valid_to=MONDAY + timedelta(days=2))
    assert (await cost(platform))["cost"] == {"USD": "21"}
    ended = await platform.prices.end(discount["id"], MONDAY + timedelta(days=3))
    assert ended["valid_to"].startswith("2026-03-05")
    assert (await cost(platform))["cost"] == {"USD": "12"}
    await platform.prices.remove(discount["id"])
    assert (await cost(platform))["cost"] == {"USD": "30"}


async def test_nightly_discounts_follow_their_time_zone_and_weekdays(platform):
    # 22:00-06:00 in Rome (UTC+1 in March), starting on Mondays only.
    await platform.prices.add("work", "m", {"input": "10"})
    await platform.prices.add("work", "m", {"input": "1"}, recurrence={
        "start": "22:00", "end": "06:00", "timezone": "Europe/Rome", "weekdays": [0]})
    moments = {
        MONDAY.replace(hour=20, minute=45): "10",  # Monday 21:45 in Rome
        MONDAY.replace(hour=21): "1",              # Monday 22:00
        MONDAY.replace(day=3, hour=4, minute=45): "1",  # Tuesday 05:45, the Monday window
        MONDAY.replace(day=3, hour=5): "10",       # Tuesday 06:00
        MONDAY.replace(day=3, hour=22): "10",      # Tuesday night
        MONDAY.replace(hour=2): "10",              # early Monday belongs to Sunday
    }
    for number, (moment, price) in enumerate(moments.items()):
        await used(platform, moment, model="m", project=f"p{number}")
        assert (await cost(platform, project=f"p{number}"))["cost"] == {"USD": price}, moment


async def test_tiers_sizes_fallbacks_and_unpriced_counts(platform):
    await platform.prices.add("work", "m", {"input": "2", "output": "8", "cache_write": "3"})
    await platform.prices.add("work", "m", {"input": "1"}, service_tier="flex")
    await platform.prices.add("work", "m", {"input": "4"}, min_prompt_tokens=200_000)
    await used(platform, MONDAY, prompt_band=0)
    await used(platform, MONDAY, prompt_band=256_000)
    await used(platform, MONDAY, service_tier="flex")
    await used(platform, MONDAY, "reasoning")
    await used(platform, MONDAY, "cache_write_30m")
    await used(platform, MONDAY, "cache_read", 500)
    await used(platform, MONDAY, "unreported", 2)
    row = await cost(platform)
    assert row["cost"] == {"USD": str(2 + 4 + 1 + 8 + 3)}
    assert row["unpriced"] == {"cache_read": 500} and row["unreported_calls"] == 2
    assert "unreported" not in row["tokens"]


async def test_costs_group_by_project_and_keep_currencies_apart(platform):
    await platform.prices.add("work", "m", {"input": "1"})
    await platform.prices.add("work", "other", {"input": Decimal("0.123456")}, currency="EUR")
    await used(platform, MONDAY, project="acme.web", tokens=1)
    await used(platform, MONDAY, project="acme.app", model="other")
    rows = await platform.usage.costs(project="acme", group_by=("project",))
    assert [(r["project"], r["cost"]) for r in rows] == [
        ("acme.app", {"EUR": "0.123456"}), ("acme.web", {"USD": "0.000001"})]
    assert (await cost(platform, project="acme"))["cost"] == {"USD": "0.000001", "EUR": "0.123456"}


@pytest.mark.parametrize(("change", "match"), [
    ({"prices": {"input": 1.5}}, "decimal"), ({"prices": {"input": "-1"}}, "between"),
    ({"prices": {"tokens": "1"}}, "token types"), ({"prices": {}}, "token types"),
    ({"currency": "usd"}, "currency"), ({"min_prompt_tokens": 1000}, "min_prompt_tokens"),
    ({"valid_from": datetime(2026, 1, 1)}, "time zone"),
    ({"valid_from": datetime(2026, 1, 1, 0, 1, tzinfo=UTC)}, "15-minute"),
    ({"valid_from": MONDAY, "valid_to": MONDAY}, "after"),
    ({"recurrence": {"start": "22:00", "end": "22:00", "timezone": "UTC"}}, "recurrence"),
    ({"recurrence": {"start": "22:00", "end": "06:00", "timezone": "Mars/Base"}}, "time zone"),
    ({"recurrence": {"start": "22:00", "end": "06:00", "timezone": "UTC", "weekdays": []}}, "weekdays"),
])
async def test_a_rule_that_could_not_be_applied_is_refused(platform, change, match):
    arguments = {"prices": {"input": "1"}, **change}
    with pytest.raises(ValueError, match=match):
        await platform.prices.add("work", "m", arguments.pop("prices"), **arguments)
    assert await platform.prices.list() == []


async def test_rules_need_a_vendor_and_all_of_one_call_or_none(platform):
    with pytest.raises(KeyError, match="No vendor"):
        await platform.prices.add("unknown", "m", {"input": "1"})
    await platform.prices.add("work", "m", {"output": "1"})
    with pytest.raises(ValueError):
        await platform.prices.add("work", "m", {"input": "1", "output": "2"})
    assert [r["token_type"] for r in await platform.prices.list(vendor="work")] == ["output"]
    assert PriceTable([]).find(vendor="work", model="m", service_tier="", prompt_band=0,
                               token_type="input", bucket=0) is None
