"""The owner's account management, for a user interface: views, sign-in, notifications.

    service = ClaudeAccountsService(settings, sdk=sdk, on_notification=send_email)
    await service.start()     # checks for notifications while the process runs
    ...
    await service.close()

:mod:`perennial_agent.claude_http` puts it behind HTTP. Sign-in is the CLI's own
``auth login``: Anthropic's page opens in the browser on this machine, and no password,
code or token passes through this process.
"""
from __future__ import annotations

import asyncio
import builtins
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import httpx

from .claude_accounts import Account, ClaudeAccounts
from .claude_code import bundled_cli, cli_environment
from .claude_notifications import NotificationFeed, conditions
from .config import ClaudeCodeSettings
from .types import JSON

if TYPE_CHECKING:
    from .sdk import AgentSDK

logger = logging.getLogger("perennial_agent")
STATUS_TTL = 60.0
LOGIN_TIMEOUT = 600.0

Notify = Callable[[JSON], Awaitable[None]]


@dataclass(slots=True)
class _Login:
    state: str = "pending"  # pending, succeeded, failed, cancelled
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task[None] | None = None


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class ClaudeAccountsService:
    def __init__(self, settings: ClaudeCodeSettings | None = None, *, sdk: AgentSDK | None = None,
                 on_notification: Notify | None = None, webhook_url: str | None = None,
                 check_seconds: float = 60.0, cli: Sequence[str] | None = None) -> None:
        self.settings = settings or ClaudeCodeSettings()
        self.accounts = ClaudeAccounts(self.settings)
        self.feed = NotificationFeed(self.accounts.root / "notifications.json")
        self.sdk = sdk
        self.on_notification, self.webhook_url = on_notification, webhook_url
        self.check_seconds = check_seconds
        self._cli = list(cli) if cli else None
        self._status: dict[str, tuple[float, JSON]] = {}
        self._logins: dict[str, _Login] = {}
        self._task: asyncio.Task[None] | None = None

    # -- lifecycle ---------------------------------------------------------------------

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._monitor(), name="claude-accounts-monitor")

    async def close(self) -> None:
        for identifier in list(self._logins):
            await self.cancel_login(identifier)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _monitor(self) -> None:
        while True:
            try:
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("claude_accounts_check_failed",
                               extra={"error_type": type(exc).__name__})
            await asyncio.sleep(self.check_seconds)

    # -- the CLI -----------------------------------------------------------------------

    def _command(self, account: Account, *arguments: str,
                 credential: bool = True) -> tuple[list[str], dict[str, str]]:
        cli = self._cli or [bundled_cli(self.settings)]
        # Hidden variables are removed outright: a subprocess is not merged like the SDK's env.
        env = {name: value for name, value in {
            **os.environ, **cli_environment(self.settings, credential=credential,
                                            account=account)}.items() if value != ""}
        return [*cli, *arguments], env

    async def _run(self, account: Account, *arguments: str) -> tuple[int, str]:
        command, env = self._command(account, *arguments)
        process = await asyncio.create_subprocess_exec(
            *command, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(30):
                output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return process.returncode or 0, output.decode("utf-8", errors="replace")

    async def status(self, account: Account, *, fresh: bool = False) -> JSON:
        """``claude auth status`` of one account; the last answer if the CLI fails."""
        cached = self._status.get(account.id)
        if cached and not fresh and time.monotonic() - cached[0] < STATUS_TTL:
            return cached[1]
        try:
            _, output = await self._run(account, "auth", "status", "--json")
            data = json.loads(output)
            if not isinstance(data, dict):
                raise ValueError("unexpected status")
        except (OSError, TimeoutError, ValueError):
            return cached[1] if cached else {}
        self._status[account.id] = (time.monotonic(), data)
        return data

    # -- views -------------------------------------------------------------------------

    async def view(self, account: Account) -> JSON:
        status = await self.status(account)
        hold = account.limit.state()
        now = time.time()
        held = hold is not None and (hold["resets_at"] is None or hold["resets_at"] > now)
        signed_out = status.get("loggedIn") is False or account.signed_out()
        expires = _timestamp(status.get("loginExpiresAt"))
        usage = account.usage()
        login = self._logins.get(account.id)
        return {
            "id": account.id, "label": account.label, "enabled": account.enabled,
            "email": status.get("email"), "plan": status.get("subscriptionType"),
            "organization": status.get("orgId"),
            "state": ("disabled" if not account.enabled else "signed_out" if signed_out
                      else "limit_reached" if held else "available"),
            "login_expires_at": expires,
            "login_seconds_left": None if expires is None else max(0.0, expires - now),
            "next_try": hold["next_try"] if held and hold else None,
            "limit_resets_at": hold["resets_at"] if held and hold else None,
            "overage": bool(held and hold and hold["overage"])
                       or any(entry.get("overage") for entry in usage.values()),
            "usage": usage,
            "login": login.state if login else None,
        }

    async def list(self) -> list[JSON]:
        views = list(await asyncio.gather(*(self.view(a) for a in self.accounts.list())))
        # Two folders signed in to one subscription share its limit.
        seen: dict[tuple[str, str], str] = {}
        for view in views:
            key = (view["email"], view["organization"])
            view["duplicate_of"] = seen.get(key) if view["email"] else None
            seen.setdefault(key, view["id"])
        return views

    # -- actions -----------------------------------------------------------------------

    async def add(self, label: str) -> JSON:
        return await self.view(self.accounts.add(label))

    async def update(self, identifier: str, *, label: str | None = None,
                     enabled: bool | None = None) -> JSON:
        return await self.view(self.accounts.update(identifier, label=label, enabled=enabled))

    async def remove(self, identifier: str) -> None:
        await self.cancel_login(identifier)
        self.accounts.remove(identifier)
        self._status.pop(identifier, None)
        self._logins.pop(identifier, None)

    async def retry(self, identifier: str | None = None) -> None:
        """After a manual reset: lift the hold and, with an SDK, resume the waiting runs."""
        self.accounts.clear_limits(identifier)
        if self.sdk is not None:
            await self.sdk._wake_usage_limited()

    async def start_login(self, identifier: str, *, email: str | None = None) -> JSON:
        account = self.accounts.get(identifier)
        if any(login.state == "pending" for login in self._logins.values()):
            raise RuntimeError("A sign-in is already open; finish or cancel it first")
        if email is not None and (email.startswith("-") or "@" not in email):
            raise ValueError("Not an email address")
        arguments = ["auth", "login", "--claudeai", *(["--email", email] if email else [])]
        command, env = self._command(account, *arguments, credential=False)
        # stdin stays open: at its end the CLI would give up waiting for the browser.
        process = await asyncio.create_subprocess_exec(
            *command, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        login = _Login(process=process)
        self._logins[identifier] = login
        login.task = asyncio.create_task(self._finish_login(account, login))
        return {"state": login.state}

    async def _finish_login(self, account: Account, login: _Login) -> None:
        assert login.process is not None
        try:
            async with asyncio.timeout(LOGIN_TIMEOUT):
                code = await login.process.wait()
        except TimeoutError:
            code = -1
        finally:
            if login.process.returncode is None:
                login.process.kill()
                await login.process.wait()
        if code == 0:
            # Possibly another subscription now: the old figures and hold are not its own.
            account.clear_state()
            await self.status(account, fresh=True)
        if login.state == "pending":
            login.state = "succeeded" if code == 0 else "failed"

    def login_state(self, identifier: str) -> str | None:
        login = self._logins.get(identifier)
        return login.state if login else None

    async def cancel_login(self, identifier: str) -> None:
        login = self._logins.get(identifier)
        if login is None or login.state != "pending":
            return
        login.state = "cancelled"
        if login.process is not None and login.process.returncode is None:
            login.process.kill()
        if login.task is not None:
            await asyncio.gather(login.task, return_exceptions=True)

    async def logout(self, identifier: str) -> JSON:
        account = self.accounts.get(identifier)
        code, _ = await self._run(account, "auth", "logout")
        if code != 0:
            raise RuntimeError("Sign-out failed")
        account.clear_state()
        await self.status(account, fresh=True)
        return await self.view(account)

    # -- notifications -----------------------------------------------------------------

    async def check(self) -> builtins.list[JSON]:
        """Raise what is new and deliver what is owed. Returns the new notifications."""
        runs: builtins.list[JSON] = []
        if self.sdk is not None:
            for state in ("needs_recovery", "failed"):
                runs += await self.sdk.as_system().list_runs(state=state)
        new = self.feed.sync(conditions(await self.list(), runs))
        await self._deliver()
        return new

    async def _deliver(self) -> None:
        if self.on_notification is None and self.webhook_url is None:
            return
        for item in self.feed.claim_undelivered():
            notice = {k: item[k] for k in ("id", "kind", "level", "account", "message", "created_at")}
            try:
                async with asyncio.timeout(30):
                    if self.on_notification is not None:
                        await self.on_notification(notice)
                    if self.webhook_url is not None:
                        async with httpx.AsyncClient() as client:
                            (await client.post(self.webhook_url, json=notice)).raise_for_status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("claude_notification_delivery_failed",
                               extra={"error_type": type(exc).__name__})
                continue
            with contextlib.suppress(OSError):
                self.feed.delivered(item["id"])
