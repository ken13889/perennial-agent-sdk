"""Budgets: what a period has cost, one alert per threshold, and their delivery."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import insert

from perennial_agent import Perennial
from perennial_agent import schema as s
from perennial_agent.budgets import period_start


def now_bucket() -> int:
    return int(datetime.now(UTC).timestamp() // 900) * 900


@pytest_asyncio.fixture
async def received():
    return []


@pytest_asyncio.fixture
async def platform(config, received):
    async def keep(notice):
        received.append(notice)

    async with Perennial(config, on_notification=keep, budget_check_seconds=3600) as instance:
        await instance.vendors.add("work", base_url="https://api.example.com/v1")
        await instance.prices.add("work", "m", {"input": "1"})
        # Let the monitor's first pass finish before the test raises anything.
        await asyncio.sleep(0.05)
        yield instance


async def used(platform, dollars: int, *, project: str = "acme.web", token_type: str = "input") -> None:
    async def operation():
        def add(conn):
            table = s.usage_totals
            values = {"bucket": now_bucket(), "project": project, "vendor": "work", "key": "main",
                      "model": "m", "service_tier": "", "prompt_band": 0, "token_type": token_type}
            existing = conn.execute(table.select().where(*[table.c[k] == v for k, v in values.items()])).first()
            if existing:
                conn.execute(table.update().where(*[table.c[k] == v for k, v in values.items()])
                             .values(tokens=table.c.tokens + dollars * 1_000_000))
            else:
                conn.execute(insert(table).values(tokens=dollars * 1_000_000, **values))
        await platform._store.call(add)
    await operation()


def test_periods_start_in_utc():
    moment = datetime(2026, 3, 5, 13, 45, tzinfo=UTC)  # a Thursday
    assert [period_start(p, moment).day for p in ("day", "week", "month")] == [5, 2, 1]


async def test_each_threshold_alerts_once_and_is_delivered(platform, received):
    budget = await platform.budgets.add(project="acme", limit="10", period="month")
    assert budget["spent"] == "0" and budget["fraction"] == 0
    await used(platform, 4)
    assert await platform.check_budgets() == []
    await used(platform, 1)
    [half] = await platform.check_budgets()
    assert (half["threshold"], half["level"]) == (50, "info") and "5 of 10 USD" in half["message"]
    assert await platform.check_budgets() == []
    await used(platform, 6)
    [full] = await platform.check_budgets()  # past 80 and 100 at once: only the highest
    assert (full["threshold"], full["level"]) == (100, "error")
    assert [n["threshold"] for n in received] == [50, 100]
    assert [n["threshold"] for n in await platform.budgets.notifications(after=half["id"])] == [100]
    assert await platform.budgets.acknowledge(half["id"]) and not await platform.budgets.acknowledge(999)
    assert [n["acknowledged"] for n in await platform.budgets.notifications()] == [True, False]


async def test_a_new_limit_is_watched_again_and_removal_clears_alerts(platform):
    budget = await platform.budgets.add(limit=10, period="day")
    await used(platform, 10)
    assert [a["threshold"] for a in await platform.check_budgets()] == [100]
    updated = await platform.budgets.update(budget["id"], limit="12")
    assert updated["limit"] == "12"
    assert [a["threshold"] for a in await platform.check_budgets()] == [80]
    await platform.budgets.remove(budget["id"])
    assert await platform.budgets.list() == [] and await platform.budgets.notifications() == []


async def test_budgets_watch_only_their_scope_and_say_when_usage_is_unpriced(platform):
    await platform.budgets.add(project="acme.app", limit="1", period="week")
    await platform.budgets.add(vendor="work", key="other", limit="1", period="week")
    await used(platform, 100, project="acme.web")
    assert await platform.check_budgets() == []
    await used(platform, 1, project="acme.app")
    await used(platform, 1, project="acme.app", token_type="output")
    [alert] = await platform.check_budgets()
    assert "project acme.app" in alert["message"] and "no price" in alert["message"]


async def test_a_delivery_that_fails_is_tried_again_later(config):
    attempts = []

    async def fail(notice):
        attempts.append(notice)
        raise RuntimeError("down")

    async with Perennial(config, on_notification=fail, budget_check_seconds=3600) as platform:
        await asyncio.sleep(0.05)
        await platform.vendors.add("work", base_url="https://api.example.com/v1")
        await platform.prices.add("work", "m", {"input": "1"})
        await platform.budgets.add(limit=1, period="day")
        await used(platform, 1)
        await platform.check_budgets()
        await platform.check_budgets()  # claimed: not again before the retry delay
        assert len(attempts) == 1
        await platform._store.call(lambda c: c.execute(s.budget_alerts.update().values(retry_at=0)))
        await platform.check_budgets()
        assert len(attempts) == 2


async def test_the_platform_looks_at_budgets_by_itself(config):
    received = []

    async def keep(notice):
        received.append(notice)

    async with Perennial(config, on_notification=keep, budget_check_seconds=0.02) as platform:
        await platform.vendors.add("work", base_url="https://api.example.com/v1")
        await platform.prices.add("work", "m", {"input": "1"})
        await platform.budgets.add(limit=1, period="month")
        await used(platform, 1)
        for _ in range(200):
            if received:
                break
            await asyncio.sleep(0.02)
    assert [n["kind"] for n in received] == ["budget_threshold"]


@pytest.mark.parametrize(("change", "error", "match"), [
    ({"period": "year"}, ValueError, "period"), ({"limit": "0"}, ValueError, "above zero"),
    ({"limit": 1.5}, ValueError, "decimal"), ({"currency": "usd"}, ValueError, "currency"),
    ({"key": "main"}, ValueError, "vendor"), ({"vendor": "nobody"}, KeyError, "No vendor"),
    ({"project": "a..b"}, ValueError, "project"),
])
async def test_a_budget_that_cannot_be_watched_is_refused(platform, change, error, match):
    with pytest.raises(error, match=match):
        await platform.budgets.add(**{"limit": "1", "period": "day", **change})
