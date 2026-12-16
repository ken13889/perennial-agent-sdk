"""The owner's Claude subscriptions for the ``claude_code`` backend.

One person, one machine: every account is the owner's own, signed in through the CLI's
own flow. Each has its own CLI config folder, which holds its sign-in, its sessions,
its usage-limit hold and the last usage the CLI reported. Nothing here reads or stores
a password or token.

The list is per user (``ClaudeCodeSettings.config_dir``), so every project on the machine
sees the same accounts and the same holds. The account ``default`` is ``config_dir``
itself; added accounts live in ``config_dir/accounts/<id>``. Several accounts need
``auth="login"``; with the other modes the single credential is the only account.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from .config import ClaudeCodeSettings
from .errors import ConfigurationError, GenerationDeferred
from .types import JSON

DEFAULT_ACCOUNT = "default"
# A reset time that is already past must not turn into an immediate retry loop.
MIN_LIMIT_WAIT = 30.0


def _read(path: Path) -> JSON:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: JSON) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temporary, path)


def private_folder(path: Path) -> Path:
    """Create ``path`` with a ``.gitignore`` that ignores everything in it, so a project's
    git never picks up sign-in, sessions or replies. A folder that exists is left as it is."""
    if not path.exists():
        path.mkdir(parents=True)
        (path / ".gitignore").write_text("# Created by perennial_agent: local state, never commit.\n*\n",
                                         encoding="utf-8")
    return path


class UsageLimit:
    """One account's limit, shared by every process that uses the account.

    While it holds, no CLI is started for the account. ``next_try`` is when one request
    may be let through again; :meth:`clear` lifts the hold at once.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def state(self) -> JSON | None:
        data = _read(self.path)
        try:
            return {"next_try": float(data["next_try"]), "resets_at": data.get("resets_at"),
                    "overage": bool(data.get("overage"))}
        except (ValueError, TypeError, KeyError):
            return None

    def wait(self) -> float:
        """Seconds until a request may be sent; 0 without a hold or with a probe due."""
        state = self.state()
        return max(0.0, state["next_try"] - time.time()) if state else 0.0

    def admit(self, probe_seconds: float) -> None:
        """Raise while the hold is in force; otherwise claim the next probe."""
        state = self.state()
        if state is None:
            return
        wait = state["next_try"] - time.time()
        if wait > 0:
            # Capped so a waiting run looks again soon after the hold is cleared by hand.
            raise GenerationDeferred("provider_usage_limit", min(wait, probe_seconds))
        _write(self.path, {**state, "next_try": time.time() + probe_seconds})

    def block(self, resets_at: float | None, probe_seconds: float, *, overage: bool = False) -> float:
        """Start or renew the hold; returns the seconds until a run should look again."""
        now = time.time()
        until = probe_seconds if resets_at is None else max(MIN_LIMIT_WAIT, resets_at - now)
        # A probe of a rejected limit costs nothing. A probe while extra usage is on
        # would be billed, so an overage hold waits for the reset itself.
        wait = until if overage and resets_at is not None else min(until, probe_seconds)
        _write(self.path, {"next_try": now + wait, "resets_at": resets_at, "overage": overage})
        return min(wait, probe_seconds)

    def clear(self) -> bool:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    label: str
    enabled: bool
    config_dir: Path

    @property
    def limit(self) -> UsageLimit:
        return UsageLimit(self.config_dir / "usage_limit.json")

    def usage(self) -> JSON:
        """The last reported figures per limit window, ``{window: {"status",
        "utilization", "resets_at", "observed_at"}}``. A window past its reset is
        dropped: its figures no longer say anything."""
        now = time.time()
        return {window: entry for window, entry in _read(self.config_dir / "usage.json").items()
                if isinstance(entry, dict)
                and not (isinstance(entry.get("resets_at"), (int, float)) and entry["resets_at"] <= now)}

    def signed_out(self) -> bool:
        """A request found the account signed out, and none has succeeded since."""
        return (self.config_dir / "signed_out").is_file()

    def mark_signed_out(self, signed_out: bool) -> None:
        marker = self.config_dir / "signed_out"
        if signed_out:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        else:
            marker.unlink(missing_ok=True)

    def clear_state(self) -> None:
        """Forget the hold, the figures and the signed-out mark (after a new sign-in)."""
        self.limit.clear()
        (self.config_dir / "usage.json").unlink(missing_ok=True)
        self.mark_signed_out(False)

    def record_usage(self, rate: JSON) -> None:
        """Keep one rate-limit report of the CLI (``RateLimitInfo`` as a dict)."""
        window = str(rate.get("rate_limit_type") or "unknown")
        overage = (bool((rate.get("raw") or {}).get("isUsingOverage"))
                   or rate.get("status") == "rejected"
                   and rate.get("overage_status") in {"allowed", "allowed_warning"})
        _write(self.config_dir / "usage.json", {**self.usage(), window: {
            "overage": overage,
            "status": rate.get("status"), "utilization": rate.get("utilization"),
            "resets_at": rate.get("resets_at"), "observed_at": time.time()}})


class ClaudeAccounts:
    """The account list. Read from disk on each call, so several processes agree."""

    def __init__(self, settings: ClaudeCodeSettings | None = None) -> None:
        self.settings = settings or ClaudeCodeSettings()
        self.root = Path(self.settings.config_dir).expanduser().resolve()
        self.path = self.root / "accounts.json"

    @property
    def several_allowed(self) -> bool:
        return self.settings.auth == "login"

    def _entries(self) -> list[JSON]:
        entries = [e for e in _read(self.path).get("accounts", [])
                   if isinstance(e, dict) and isinstance(e.get("id"), str)]
        if not any(e["id"] == DEFAULT_ACCOUNT for e in entries):
            entries.insert(0, {"id": DEFAULT_ACCOUNT})
        return entries

    def _account(self, entry: JSON) -> Account:
        identifier = entry["id"]
        folder = self.root if identifier == DEFAULT_ACCOUNT else self.root / "accounts" / identifier
        return Account(identifier, str(entry.get("label") or identifier),
                       bool(entry.get("enabled", True)), folder)

    def list(self) -> list[Account]:
        entries = self._entries()
        if not self.several_allowed:
            entries = [e for e in entries if e["id"] == DEFAULT_ACCOUNT]
        return [self._account(e) for e in entries]

    def get(self, identifier: str) -> Account:
        for account in self.list():
            if account.id == identifier:
                return account
        raise KeyError(f"Unknown Claude account {identifier!r}")

    def add(self, label: str) -> Account:
        """Register another account. Sign it in next (``claude-code login --account``)."""
        if not self.several_allowed:
            raise ConfigurationError("Several Claude accounts need auth='login'")
        base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32] or "account"
        entries = self._entries()
        taken = {e["id"] for e in entries}
        identifier, number = base, 2
        # A removed account's folder is deleted, but never adopt one that is still there.
        while identifier in taken or (self.root / "accounts" / identifier).exists():
            identifier, number = f"{base}-{number}", number + 1
        entry = {"id": identifier, "label": label, "enabled": True}
        private_folder(self.root)
        _write(self.path, {"accounts": [*entries, entry]})
        return self._account(entry)

    def update(self, identifier: str, *, label: str | None = None,
               enabled: bool | None = None) -> Account:
        self.get(identifier)
        entries = self._entries()
        for entry in entries:
            if entry["id"] == identifier:
                if label is not None:
                    entry["label"] = label
                if enabled is not None:
                    entry["enabled"] = enabled
        _write(self.path, {"accounts": entries})
        return self.get(identifier)

    def remove(self, identifier: str) -> None:
        """Forget an added account and delete its folder, sign-in and sessions."""
        if identifier == DEFAULT_ACCOUNT:
            raise ValueError("The default account cannot be removed; disable it instead")
        account = self.get(identifier)
        _write(self.path, {"accounts": [e for e in self._entries() if e["id"] != identifier]})
        shutil.rmtree(account.config_dir, ignore_errors=True)

    def clear_limits(self, identifier: str | None = None) -> bool:
        """Lift the usage-limit hold of one account, or of all. True if one was held."""
        accounts = self.list() if identifier is None else [self.get(identifier)]
        return any([account.limit.clear() for account in accounts])

    def choose(self, *, current: str | None, load: dict[str, int], last_used: dict[str, float],
               exclude: Collection[str] = ()) -> Account | None:
        """The account for the next request of a conversation, or ``None`` if all are held.

        A conversation stays on ``current`` (its prompt cache is there) until that
        account is held or nearly full and another is not. A new conversation goes to
        an account that is not nearly full, with the fewest requests running, then the
        most room, then the weekly limit that resets soonest.
        """
        enabled = [a for a in self.list() if a.enabled]
        if not enabled:
            raise ConfigurationError("No Claude account is enabled")
        usable = [a for a in enabled if a.id not in exclude and a.limit.wait() == 0]
        if not usable:
            return None

        def key(account: Account) -> tuple[bool, bool, int, int, float, float]:
            usage = account.usage()
            used = max((float(e["utilization"]) for e in usage.values()
                        if isinstance(e.get("utilization"), (int, float))), default=0.0)
            weekly = min((float(e["resets_at"]) for window, e in usage.items()
                          if window.startswith("seven_day")
                          and isinstance(e.get("resets_at"), (int, float))), default=float("inf"))
            # A held account whose probe is due comes after every account without a hold.
            return (account.limit.state() is not None, used >= self.settings.switch_threshold,
                    load.get(account.id, 0), int(used * 4), weekly, last_used.get(account.id, 0.0))

        best = min(usable, key=key)
        for account in usable:
            if account.id == current and key(account)[:2] <= key(best)[:2]:
                return account
        return best

    def next_wait(self, probe_seconds: float) -> float:
        """When a run that found every account held should look again."""
        waits = [math.ceil(a.limit.wait()) for a in self.list() if a.enabled]
        return min([probe_seconds, *[max(MIN_LIMIT_WAIT, w) for w in waits]])
