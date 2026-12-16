"""What the owner of the Claude accounts should hear about, told once.

A *condition* (an account's sign-in about to expire, every account used up) raises one
notification when it starts and is marked resolved when it ends, so it can be raised
again later. The feed is a file in the per-user config folder: it survives restarts, and
several processes can share it without repeating a notification.
"""
from __future__ import annotations

import builtins
import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

from .types import JSON

KEEP = 200
# A delivery that was claimed and not confirmed is tried again after this long.
DELIVERY_RETRY = 300.0
EXPIRY_WARNING = 86_400.0
WEEKLY_HIGH = 0.9


def _notice(kind: str, level: str, account: str | None, message: str) -> JSON:
    return {"kind": kind, "level": level, "account": account, "message": message}


def conditions(accounts: list[JSON], runs: list[JSON]) -> dict[str, JSON]:
    """The conditions that hold now, by a key that is stable while they last.

    ``accounts`` are the service's account views, ``runs`` the runs that need a person.
    """
    found: dict[str, JSON] = {}
    enabled = [a for a in accounts if a["enabled"]]
    usable = [a for a in enabled if a["state"] == "available"]
    exhausted = bool(enabled) and not usable and any(a["state"] == "limit_reached" for a in enabled)
    if not enabled:
        found["no_enabled_account"] = _notice("no_enabled_account", "error", None,
                                              "No Claude account is enabled.")
    if exhausted:
        found["all_accounts_exhausted"] = _notice(
            "all_accounts_exhausted", "error", None,
            "No Claude account can take a request. Runs are waiting.")
    for account in accounts:
        identifier, label = account["id"], account["label"]
        expires, left = account.get("login_expires_at"), account.get("login_seconds_left")
        if account["state"] == "signed_out" or (left is not None and left <= 0):
            found[f"login_expired:{identifier}"] = _notice(
                "login_expired", "error", identifier, f"{label} is signed out. Sign in again.")
        elif left is not None and left <= EXPIRY_WARNING:
            found[f"login_expiring:{identifier}:{expires}"] = _notice(
                "login_expiring", "warning", identifier,
                f"The sign-in of {label} expires in {max(1, round(left / 3600))} hours.")
        if not account["enabled"]:
            continue
        if account["state"] == "limit_reached" and not exhausted:
            found[f"account_exhausted:{identifier}"] = _notice(
                "account_exhausted", "info", identifier,
                f"{label} reached its usage limit. Other accounts are in use.")
        if account.get("overage"):
            found[f"overage_used:{identifier}"] = _notice(
                "overage_used", "warning", identifier,
                f"{label} served a reply from pay-as-you-go usage, which is billed.")
        for window, entry in account["usage"].items():
            used = entry.get("utilization")
            if window.startswith("seven_day") and isinstance(used, (int, float)) and used >= WEEKLY_HIGH:
                found[f"weekly_usage_high:{identifier}:{window}:{entry.get('resets_at')}"] = _notice(
                    "weekly_usage_high", "warning", identifier,
                    f"{label} has used {used:.0%} of a weekly limit.")
    for run in runs:
        found[f"runs_need_attention:{run['run_id']}:{run['state']}"] = _notice(
            "runs_need_attention", "warning", None,
            f"Run of conversation {run['conversation_id']} is {run['state']}.")
    return found


class NotificationFeed:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextlib.contextmanager
    def _locked(self) -> Iterator[JSON]:
        """The feed's data, written back when the block ends."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        deadline = time.monotonic() + 5
        while True:
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
                break
            except (FileExistsError, PermissionError):
                # Left behind by a process that was killed while writing.
                with contextlib.suppress(OSError):
                    if time.time() - lock.stat().st_mtime > 30:
                        lock.unlink()
                if time.monotonic() > deadline:
                    raise TimeoutError("The notification feed is locked") from None
                time.sleep(0.02)
        try:
            data = self._read()
            yield data
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            lock.unlink(missing_ok=True)

    def _read(self) -> JSON:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {"next": int(data.get("next", 1)), "items": list(data.get("items", []))}

    def sync(self, current: dict[str, JSON]) -> list[JSON]:
        """Record what started and what ended; returns the new notifications."""
        with self._locked() as data:
            new: list[JSON] = []

            def add(key: str, notice: JSON) -> None:
                item = {"id": data["next"], "key": key, **notice, "created_at": time.time(),
                        "resolved_at": None, "acknowledged": False, "delivered": False,
                        "retry_at": 0.0}
                data["next"] += 1
                data["items"].append(item)
                new.append(item)

            open_keys = set()
            restored = False
            for item in data["items"]:
                if item["resolved_at"] is not None:
                    continue
                if item["key"] in current or item["kind"] == "capacity_restored":
                    open_keys.add(item["key"])
                else:
                    item["resolved_at"] = time.time()
                    restored = restored or item["kind"] == "all_accounts_exhausted"
            if restored:
                add(f"capacity_restored:{data['next']}", _notice(
                    "capacity_restored", "info", None, "A Claude account can take requests again."))
            for key, notice in current.items():
                if key not in open_keys:
                    add(key, notice)
            closed = [i for i in data["items"] if i["resolved_at"] is not None]
            drop = {i["id"] for i in closed[:max(0, len(data["items"]) - KEEP)]}
            data["items"] = [i for i in data["items"] if i["id"] not in drop]
            return new

    def list(self, after: int = 0) -> list[JSON]:
        return [item for item in self._read()["items"] if item["id"] > after]

    def acknowledge(self, identifier: int) -> bool:
        with self._locked() as data:
            for item in data["items"]:
                if item["id"] == identifier:
                    item["acknowledged"] = True
                    return True
            return False

    def claim_undelivered(self) -> builtins.list[JSON]:
        with self._locked() as data:
            now = time.time()
            due = [i for i in data["items"] if not i["delivered"] and i["retry_at"] <= now]
            for item in due:
                item["retry_at"] = now + DELIVERY_RETRY
            return [dict(item) for item in due]

    def delivered(self, identifier: int) -> None:
        with self._locked() as data:
            for item in data["items"]:
                if item["id"] == identifier:
                    item["delivered"] = True
