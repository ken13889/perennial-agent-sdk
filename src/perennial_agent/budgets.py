"""Spending alerts: a limit per day, week or month on the estimated cost of some usage.

A budget watches a project subtree, a vendor, one of its keys, or everything. Crossing 50,
80 or 100% of the limit raises one alert per period, kept in the database so restarts and
several processes never repeat it. Alerts only: nothing is ever blocked. Periods are UTC;
a week starts on Monday.
"""
from __future__ import annotations

import builtins
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from . import schema as s
from .notify import DELIVERY_RETRY, Notify, send_notice
from .prices import currency_code, decimal_amount, money
from .types import JSON
from .usage import Usage, check_project

if TYPE_CHECKING:
    from .store import Store

PERIODS = ("day", "week", "month")
THRESHOLDS = (50, 80, 100)
MAX_LIMIT = Decimal(1_000_000_000)


def period_start(period: str, moment: datetime) -> datetime:
    day = moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1) if period == "month" else day


def _limit(value: object) -> str:
    number = decimal_amount(value, MAX_LIMIT, "A budget limit")
    if number <= 0:
        raise ValueError("A budget limit is above zero")
    return money(number)


def _scope(budget: JSON) -> str:
    parts = [f"{name} {budget[name]}" for name in ("project", "vendor", "key") if budget[name]]
    return ", ".join(parts) or "all usage"


class Budgets:
    """The budgets of one database and the alerts they raised."""

    def __init__(self, store: Store, usage: Usage) -> None:
        self.store = store
        self.usage = usage

    async def add(self, *, limit: str | int | Decimal, period: str, currency: str = "USD",
                  project: str | None = None, vendor: str | None = None,
                  key: str | None = None) -> JSON:
        if period not in PERIODS:
            raise ValueError("period is day, week or month")
        if key and not vendor:
            raise ValueError("A key belongs to a vendor: name both")
        row: JSON = {"id": str(uuid4()), "project": check_project(project), "vendor": vendor or "",
                     "key": key or "", "period": period, "currency": currency_code(currency),
                     "amount": _limit(limit)}

        def operation(conn: Connection) -> None:
            if vendor and conn.scalar(select(s.vendors.c.id).where(s.vendors.c.label == vendor)) is None:
                raise KeyError(f"No vendor named {vendor}")
            conn.execute(insert(s.budgets).values(created_at=self.store._now(conn), **row))
        await self.store.call(operation)
        return await self._status(row, datetime.now(UTC))

    async def _budgets(self) -> builtins.list[JSON]:
        return await self.store.call(lambda conn: [dict(r) for r in conn.execute(
            select(s.budgets).order_by(s.budgets.c.created_at, s.budgets.c.id)).mappings()], write=False)

    async def list(self) -> builtins.list[JSON]:
        """Every budget with what its current period has cost so far."""
        now = datetime.now(UTC)
        return [await self._status(row, now) for row in await self._budgets()]

    async def _status(self, budget: JSON, now: datetime) -> JSON:
        start = period_start(budget["period"], now)
        rows = await self.usage.costs(
            project=budget["project"] or None, vendor=budget["vendor"] or None,
            key=budget["key"] or None, since=start, group_by=())
        row = rows[0] if rows else {"cost": {}, "unpriced": {}}
        spent = Decimal(row["cost"].get(budget["currency"], "0"))
        return {"id": budget["id"], "project": budget["project"], "vendor": budget["vendor"],
                "key": budget["key"], "period": budget["period"], "currency": budget["currency"],
                "limit": budget["amount"], "spent": money(spent),
                "fraction": float(spent / Decimal(budget["amount"])),
                "period_start": start.isoformat(),
                # Tokens without a price rule are not in `spent`.
                "has_unpriced": bool(row["unpriced"])}

    async def update(self, budget_id: str, *, limit: str | int | Decimal) -> JSON:
        """Change the limit; its thresholds are watched again against the new one."""
        value = _limit(limit)

        def operation(conn: Connection) -> None:
            if not conn.execute(update(s.budgets).where(s.budgets.c.id == budget_id)
                                .values(amount=value)).rowcount:
                raise KeyError("No such budget")
        await self.store.call(operation)
        return next(b for b in await self.list() if b["id"] == budget_id)

    async def remove(self, budget_id: str) -> None:
        def operation(conn: Connection) -> None:
            conn.execute(delete(s.budget_alerts).where(s.budget_alerts.c.budget_id == budget_id))
            if not conn.execute(delete(s.budgets).where(s.budgets.c.id == budget_id)).rowcount:
                raise KeyError("No such budget")
        await self.store.call(operation)

    # -- alerts -----------------------------------------------------------------------

    async def check(self) -> builtins.list[JSON]:
        """Raise the alerts that are due now and return them. A period that jumps past
        several thresholds raises the highest one only."""
        now = datetime.now(UTC)
        raised = []
        for budget in await self._budgets():
            status = await self._status(budget, now)
            spent, limit = Decimal(status["spent"]), Decimal(status["limit"])
            crossed = [t for t in THRESHOLDS if spent * 100 >= limit * t]
            if not crossed:
                continue
            alert = await self._raise(budget, status, int(period_start(budget["period"], now).timestamp()),
                                      crossed[-1])
            if alert is not None:
                raised.append(alert)
        return raised

    async def _raise(self, budget: JSON, status: JSON, start: int, threshold: int) -> JSON | None:
        table = s.budget_alerts
        message = (f"The {budget['period']} budget for {_scope(budget)} reached {threshold}%: "
                   f"{status['spent']} of {status['limit']} {status['currency']} (estimate).")
        if status["has_unpriced"]:
            message += " Some usage has no price and is not included."

        def operation(conn: Connection) -> JSON | None:
            same = (table.c.budget_id == budget["id"], table.c.period_start == start,
                    table.c.amount == budget["amount"])
            if conn.scalar(select(table.c.id).where(*same, table.c.threshold >= threshold).limit(1)):
                return None
            statement = (sqlite_insert if self.store.sqlite else pg_insert)(table).values(
                budget_id=budget["id"], period_start=start, amount=budget["amount"],
                threshold=threshold, message=message, created_at=self.store._now(conn),
                acknowledged=False, delivered=False, retry_at=0.0)
            # Another process may have raised it between the read and this insert.
            if not conn.execute(statement.on_conflict_do_nothing()).rowcount:
                return None
            row = conn.execute(select(table).where(*same, table.c.threshold == threshold)).mappings().one()
            return _notice(dict(row))
        return await self.store.call(operation)

    async def notifications(self, after: int = 0) -> builtins.list[JSON]:
        table = s.budget_alerts
        return await self.store.call(lambda conn: [
            {**_notice(dict(row)), "acknowledged": row["acknowledged"]} for row in conn.execute(
                select(table).where(table.c.id > after).order_by(table.c.id)).mappings()], write=False)

    async def acknowledge(self, identifier: int) -> bool:
        table = s.budget_alerts
        return bool(await self.store.call(lambda conn: conn.execute(
            update(table).where(table.c.id == identifier).values(acknowledged=True)).rowcount))

    async def deliver(self, on_notification: Notify | None, webhook_url: str | None) -> None:
        """Send what is owed to the host, at least once each."""
        if on_notification is None and webhook_url is None:
            return
        table = s.budget_alerts

        def claim(conn: Connection) -> builtins.list[JSON]:
            now = self.store._now(conn)
            due = table.c.retry_at <= now
            claimed = []
            for row in conn.execute(select(table).where(table.c.delivered.is_(False), due)
                                    .order_by(table.c.id)).mappings().all():
                # Claimed one by one, so two processes never take the same alert.
                if conn.execute(update(table).where(table.c.id == row["id"], due)
                                .values(retry_at=now + DELIVERY_RETRY)).rowcount:
                    claimed.append(dict(row))
            return claimed

        async def delivered(identifier: int) -> None:
            await self.store.call(lambda conn: conn.execute(
                update(table).where(table.c.id == identifier).values(delivered=True)))

        for row in await self.store.call(claim):
            if await send_notice(_notice(row), on_notification, webhook_url):
                await delivered(row["id"])


def _notice(row: JSON) -> JSON:
    return {"id": row["id"], "kind": "budget_threshold",
            "level": "error" if row["threshold"] >= 100 else "warning" if row["threshold"] >= 80 else "info",
            "budget": row["budget_id"], "threshold": row["threshold"], "message": row["message"],
            "created_at": row["created_at"]}
