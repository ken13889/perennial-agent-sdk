"""One object per application that owns the vendors and builds agents on them.

An agent is an :class:`~perennial_agent.AgentSDK`: one profile (vendor, model, tools) that
serves many conversations. Declare the agents at startup, under the same names, so that
unfinished runs can be resumed after a restart.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Sequence
from typing import Any

from .budgets import Budgets
from .config import SDKConfig
from .notify import Notify
from .prices import Prices
from .providers import VendorBinding
from .sdk import AgentSDK
from .secretbox import SecretBox, SecretKeeper
from .store import Store
from .types import JSON
from .usage import Usage
from .vendors import CLAUDE_SUBSCRIPTION, Vendors, _label

logger = logging.getLogger("perennial_agent")


class Perennial:
    def __init__(self, config: SDKConfig, *, secrets: SecretKeeper | None = None,
                 on_notification: Notify | None = None, webhook_url: str | None = None,
                 budget_check_seconds: float = 60.0) -> None:
        """Budget alerts go to ``on_notification`` and ``webhook_url``, looked for every
        ``budget_check_seconds`` while the platform is open."""
        if budget_check_seconds <= 0:
            raise ValueError("budget_check_seconds must be above zero")
        self._on_notification, self._webhook_url = on_notification, webhook_url
        self._budget_check_seconds = budget_check_seconds
        self._monitor: asyncio.Task[None] | None = None
        self._config = config.model_copy(deep=True)
        self._store = Store(self._config.database)
        self.vendors = Vendors(self._store, secrets or SecretBox.from_env())
        self.usage = Usage(self._store)
        self.prices = Prices(self._store)
        self.budgets = Budgets(self._store, self.usage)
        self._agents: dict[str, AgentSDK] = {}
        self._building = asyncio.Lock()
        self._started = self._closed = False

    async def __aenter__(self) -> Perennial:
        if self._closed:
            raise RuntimeError("A closed platform cannot be restarted")
        if not self._started:
            if self._config.database.auto_migrate:
                await self._store.migrate()
            await self._store.check_schema()
            self._started = True
            self._monitor = asyncio.create_task(self._watch_budgets(), name="budget-monitor")
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._monitor is not None:
            self._monitor.cancel()
            await asyncio.gather(self._monitor, return_exceptions=True)
        agents, self._agents = list(self._agents.values()), {}
        results = await asyncio.gather(*(agent.close() for agent in agents), return_exceptions=True)
        await self._store.close()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def check_budgets(self) -> list[JSON]:
        """Raise the budget alerts due now and deliver what is owed."""
        raised = await self.budgets.check()
        await self.budgets.deliver(self._on_notification, self._webhook_url)
        return raised

    async def _watch_budgets(self) -> None:
        while True:
            try:
                await self.check_budgets()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("budget_check_failed", extra={"error_type": type(exc).__name__})
            await asyncio.sleep(self._budget_check_seconds)

    async def agent(self, name: str, *, vendor: str, model: str,
                    fallbacks: Sequence[tuple[str, str]] = (),
                    endpoint_options: JSON | None = None, profile_revision: str = "1",
                    **sdk_options: Any) -> AgentSDK:
        """The started agent ``name`` on one of a vendor's models; the same arguments give
        the same instance. ``fallbacks`` are ``(vendor, model)`` pairs tried when the
        endpoint is unavailable. ``sdk_options`` are ``AgentSDK`` arguments (tools, hooks,
        callbacks); bump ``profile_revision`` when they change."""
        if not self._started or self._closed:
            raise RuntimeError("Use the platform inside `async with`")
        _label(name, "agent")
        if "partition" in sdk_options:
            raise ValueError("The platform chooses the partition of an agent")
        choices = [(vendor, model), *fallbacks]
        endpoints = [await self.vendors.endpoint(v, m, **(endpoint_options or {})) for v, m in choices]
        profile = json.dumps([choices, endpoint_options or {}, profile_revision], sort_keys=True,
                             default=str)
        partition = f"{name}-{hashlib.sha256(profile.encode()).hexdigest()[:16]}"
        async with self._building:
            if partition in self._agents:
                return self._agents[partition]
            bindings = [VendorBinding(v, None if (await self.vendors.get(v))["kind"] == CLAUDE_SUBSCRIPTION
                                      else await self.vendors.keys(v, endpoint.base_url))
                        for (v, _), endpoint in zip(choices, endpoints, strict=True)]
            config = self._config.model_copy(update={
                "model": endpoints[0], "model_fallbacks": tuple(endpoints[1:])})
            agent = AgentSDK(config, partition=partition, profile_revision=profile_revision,
                             vendors=bindings, **sdk_options)
            await agent.__aenter__()
            self._agents[partition] = agent
            return agent

    async def move_all(self, source: AgentSDK, target: AgentSDK, *, limit: int = 100) -> JSON:
        """Hand up to ``limit`` idle conversations of ``source`` to ``target``.

        Use it after changing an agent's tools: start the new agent (a new
        ``profile_revision``), then call this until ``remaining`` is 0. Busy conversations
        stay where they are. Returns ``{"moved": [...], "busy": [...], "remaining": n}``.
        """
        return await target.as_system().reconfigure_partitions(
            expected_partition=source.partition,
            expected_fingerprint=source.profile_fingerprint, limit=limit)

    async def move(self, conversation_id: str, *, source: AgentSDK, target: AgentSDK) -> JSON:
        """Hand an idle conversation to another agent, for example one on another model."""
        return await target.as_system().reconfigure_partition(
            conversation_id, expected_partition=source.partition,
            expected_fingerprint=source.profile_fingerprint)
