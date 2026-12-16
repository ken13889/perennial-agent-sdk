"""Model vendors: where models are served, the keys to reach them and what they offer.

A *vendor* is a label chosen by the user for one endpoint (``openai-work``) or for the
Claude subscriptions signed in on this machine. Keys are stored sealed (``secretbox``),
bound to the vendor's base URL, and are never returned. ``VendorKeys`` picks the key of
each request: a conversation stays on one key, so the provider's prompt cache keeps
working, and moves only while that key is rate limited or refused.
"""
from __future__ import annotations

import builtins
import hashlib
import re
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Connection

from . import schema as s
from .config import ClaudeCodeSettings, EndpointConfig
from .errors import ConfigurationError, ProviderError
from .providers import KeyLease
from .secretbox import KEY_FILE_VARIABLE, SecretKeeper
from .store import Store
from .types import JSON, current_generation

OPENAI_COMPATIBLE = "openai_compatible"
CLAUDE_SUBSCRIPTION = "claude_subscription"
API_STYLES = ("chat", "responses")
CLAUDE_MODELS = ("haiku", "opus", "sonnet")
RATE_LIMIT_HOLD_SECONDS = 60.0
REFUSED_HOLD_SECONDS = 3600.0
# Where /models answers state a context window (OpenRouter, vLLM and others).
_CONTEXT_FIELDS = ("context_length", "context_window", "max_model_len")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _label(value: str, what: str) -> str:
    if not isinstance(value, str) or not _LABEL.match(value):
        raise ValueError(f"A {what} label is 1-64 letters, digits, _ . or -, starting with a letter or digit")
    return value


def _secret_context(vendor_id: str, key_id: str, base_url: str) -> str:
    return "\0".join(("vendor-key", vendor_id, key_id, base_url.rstrip("/")))


class Vendors:
    """The vendor registry of one database."""

    def __init__(self, store: Store, box: SecretKeeper | None) -> None:
        self.store = store
        self.box = box

    def _box(self) -> SecretKeeper:
        if self.box is None:
            raise ConfigurationError(f"API keys need a master key: set {KEY_FILE_VARIABLE}")
        return self.box

    # -- vendors -------------------------------------------------------------------

    async def add(self, label: str, *, kind: str = OPENAI_COMPATIBLE, base_url: str | None = None,
                  api_style: str = "chat", settings: JSON | None = None) -> JSON:
        _label(label, "vendor")
        if kind == OPENAI_COMPATIBLE:
            if base_url is None or api_style not in API_STYLES:
                raise ValueError("An openai_compatible vendor needs a base_url and api_style chat or responses")
            EndpointConfig(base_url=base_url)
            if settings:
                raise ValueError("settings apply to claude_subscription vendors")
        elif kind == CLAUDE_SUBSCRIPTION:
            if base_url is not None:
                raise ValueError("A claude_subscription vendor has no base_url")
            api_style = "claude_code"
            ClaudeCodeSettings.model_validate(settings or {})
        else:
            raise ValueError(f"kind is {OPENAI_COMPATIBLE} or {CLAUDE_SUBSCRIPTION}")

        def operation(conn: Connection) -> None:
            if conn.scalar(select(s.vendors.c.id).where(s.vendors.c.label == label)) is not None:
                raise ValueError(f"A vendor named {label} exists already")
            vendor_id, now = str(uuid4()), self.store._now(conn)
            conn.execute(insert(s.vendors).values(
                id=vendor_id, label=label, kind=kind, api_style=api_style, settings=settings or {},
                base_url=base_url.rstrip("/") if base_url else None, created_at=now))
            if kind == CLAUDE_SUBSCRIPTION:
                for model in CLAUDE_MODELS:
                    conn.execute(insert(s.vendor_models).values(
                        vendor_id=vendor_id, model=model, context_window=None,
                        input_modalities=["text"], source="manual", created_at=now))
        await self.store.call(operation)
        return await self.get(label)

    @staticmethod
    def _row(conn: Connection, label: str) -> JSON:
        row = conn.execute(select(s.vendors).where(s.vendors.c.label == label)).mappings().first()
        if row is None:
            raise KeyError(f"No vendor named {label}")
        return dict(row)

    async def _vendor(self, label: str) -> JSON:
        return await self.store.call(lambda c: self._row(c, label), write=False)

    async def list(self) -> builtins.list[JSON]:
        def operation(conn: Connection) -> builtins.list[JSON]:
            counts: dict[str, int] = {vendor_id: count for vendor_id, count in conn.execute(
                select(s.vendor_keys.c.vendor_id, func.count()).group_by(s.vendor_keys.c.vendor_id))}
            return [_public_vendor(dict(row), counts.get(row["id"], 0)) for row in
                    conn.execute(select(s.vendors).order_by(s.vendors.c.label)).mappings()]
        return await self.store.call(operation, write=False)

    async def get(self, label: str) -> JSON:
        for vendor in await self.list():
            if vendor["label"] == label:
                return vendor
        raise KeyError(f"No vendor named {label}")

    async def update(self, label: str, *, base_url: str | None = None,
                     api_style: str | None = None, settings: JSON | None = None) -> JSON:
        def operation(conn: Connection) -> None:
            row = self._row(conn, label)
            claude = row["kind"] == CLAUDE_SUBSCRIPTION
            values: JSON = {}
            if base_url is not None:
                if claude:
                    raise ValueError("A claude_subscription vendor has no base_url")
                EndpointConfig(base_url=base_url)
                if base_url.rstrip("/") != row["base_url"]:
                    if conn.scalar(select(func.count()).select_from(s.vendor_keys)
                                   .where(s.vendor_keys.c.vendor_id == row["id"])):
                        raise ValueError("Keys are bound to their URL: remove them before changing "
                                         "base_url, then enter them again")
                    values["base_url"] = base_url.rstrip("/")
            if api_style is not None:
                if claude or api_style not in API_STYLES:
                    raise ValueError("api_style is chat or responses, for openai_compatible vendors")
                values["api_style"] = api_style
            if settings is not None:
                if not claude:
                    raise ValueError("settings apply to claude_subscription vendors")
                ClaudeCodeSettings.model_validate(settings)
                values["settings"] = settings
            if values:
                conn.execute(update(s.vendors).where(s.vendors.c.id == row["id"]).values(**values))
        await self.store.call(operation)
        return await self.get(label)

    async def remove(self, label: str) -> None:
        def operation(conn: Connection) -> None:
            vendor_id = self._row(conn, label)["id"]
            for table in (s.vendor_keys, s.vendor_models):
                conn.execute(delete(table).where(table.c.vendor_id == vendor_id))
            conn.execute(delete(s.vendors).where(s.vendors.c.id == vendor_id))
        await self.store.call(operation)

    # -- keys ------------------------------------------------------------------------

    async def add_key(self, vendor: str, label: str, secret: str) -> JSON:
        _label(label, "key")
        _check_secret(secret)
        box = self._box()

        def operation(conn: Connection) -> JSON:
            row = self._row(conn, vendor)
            if row["kind"] != OPENAI_COMPATIBLE:
                raise ValueError("Claude subscriptions are signed in, not configured with keys")
            if conn.scalar(select(s.vendor_keys.c.id).where(
                    s.vendor_keys.c.vendor_id == row["id"], s.vendor_keys.c.label == label)):
                raise ValueError(f"{vendor} has a key named {label} already")
            key_id = str(uuid4())
            values = {"id": key_id, "vendor_id": row["id"], "label": label,
                      "secret": box.seal(secret, _secret_context(row["id"], key_id, row["base_url"])),
                      "hint": _hint(secret), "enabled": True, "held_until": None,
                      "held_reason": None, "created_at": self.store._now(conn)}
            conn.execute(insert(s.vendor_keys).values(**values))
            return _public_key(values, values["created_at"])
        return await self.store.call(operation)

    async def list_keys(self, vendor: str) -> builtins.list[JSON]:
        def operation(conn: Connection) -> builtins.list[JSON]:
            row = self._row(conn, vendor)
            now = self.store._now(conn)
            return [_public_key(dict(key), now) for key in conn.execute(
                select(s.vendor_keys).where(s.vendor_keys.c.vendor_id == row["id"])
                .order_by(s.vendor_keys.c.created_at, s.vendor_keys.c.label)).mappings()]
        return await self.store.call(operation, write=False)

    async def update_key(self, vendor: str, label: str, *, enabled: bool | None = None,
                         secret: str | None = None, release: bool = False) -> JSON:
        """Enable or disable a key, replace its secret, or lift a hold early."""
        box = None
        if secret is not None:
            _check_secret(secret)
            box = self._box()

        def operation(conn: Connection) -> None:
            row = self._row(conn, vendor)
            key_id = self._key_id(conn, row["id"], label)
            values: JSON = {}
            if enabled is not None:
                values["enabled"] = enabled
            if secret is not None and box is not None:
                values["secret"] = box.seal(secret, _secret_context(row["id"], key_id, row["base_url"]))
                values["hint"] = _hint(secret)
            if release or secret is not None:
                values.update(held_until=None, held_reason=None)
            if values:
                conn.execute(update(s.vendor_keys).where(s.vendor_keys.c.id == key_id).values(**values))
        await self.store.call(operation)
        return next(key for key in await self.list_keys(vendor) if key["label"] == label)

    async def remove_key(self, vendor: str, label: str) -> None:
        def operation(conn: Connection) -> None:
            key_id = self._key_id(conn, self._row(conn, vendor)["id"], label)
            conn.execute(delete(s.vendor_keys).where(s.vendor_keys.c.id == key_id))
        await self.store.call(operation)

    @staticmethod
    def _key_id(conn: Connection, vendor_id: str, label: str) -> str:
        key_id = conn.scalar(select(s.vendor_keys.c.id).where(
            s.vendor_keys.c.vendor_id == vendor_id, s.vendor_keys.c.label == label))
        if key_id is None:
            raise KeyError(f"No key named {label}")
        return key_id

    async def rewrap_secrets(self) -> int:
        """Wrap every data key with the active master key; returns how many changed."""
        box = self._box()

        def operation(conn: Connection) -> int:
            changed = 0
            rows = conn.execute(select(
                s.vendor_keys.c.id, s.vendor_keys.c.secret, s.vendor_keys.c.vendor_id,
                s.vendors.c.base_url).join(s.vendors, s.vendors.c.id == s.vendor_keys.c.vendor_id)).all()
            for key_id, sealed, vendor_id, base_url in rows:
                wrapped = box.rewrap(sealed, _secret_context(vendor_id, key_id, base_url))
                if wrapped != sealed:
                    conn.execute(update(s.vendor_keys).where(s.vendor_keys.c.id == key_id)
                                 .values(secret=wrapped))
                    changed += 1
            return changed
        return await self.store.call(operation)

    # -- models ------------------------------------------------------------------------

    async def set_model(self, vendor: str, model: str, *, context_window: int | None = None,
                        input_modalities: tuple[str, ...] = ("text",)) -> JSON:
        """Add a model by hand, or correct what a listing said about it."""
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            raise ValueError("A model id is 1-200 characters")
        modalities = sorted(set(input_modalities))
        EndpointConfig(model=model, context_window=context_window,
                       input_modalities=frozenset(modalities))

        def operation(conn: Connection) -> None:
            vendor_id = self._row(conn, vendor)["id"]
            values = {"context_window": context_window, "input_modalities": modalities, "source": "manual"}
            where = (s.vendor_models.c.vendor_id == vendor_id, s.vendor_models.c.model == model)
            if not conn.execute(update(s.vendor_models).where(*where).values(**values)).rowcount:
                conn.execute(insert(s.vendor_models).values(
                    vendor_id=vendor_id, model=model, created_at=self.store._now(conn), **values))
        await self.store.call(operation)
        return await self.model(vendor, model)

    async def list_models(self, vendor: str) -> builtins.list[JSON]:
        def operation(conn: Connection) -> builtins.list[JSON]:
            vendor_id = self._row(conn, vendor)["id"]
            return [_public_model(dict(row)) for row in conn.execute(
                select(s.vendor_models).where(s.vendor_models.c.vendor_id == vendor_id)
                .order_by(s.vendor_models.c.model)).mappings()]
        return await self.store.call(operation, write=False)

    async def model(self, vendor: str, model: str) -> JSON:
        for entry in await self.list_models(vendor):
            if entry["model"] == model:
                return entry
        raise KeyError(f"{vendor} has no model {model}: refresh its models or add it")

    async def remove_model(self, vendor: str, model: str) -> None:
        def operation(conn: Connection) -> None:
            vendor_id = self._row(conn, vendor)["id"]
            if not conn.execute(delete(s.vendor_models).where(
                    s.vendor_models.c.vendor_id == vendor_id,
                    s.vendor_models.c.model == model)).rowcount:
                raise KeyError(f"{vendor} has no model {model}")
        await self.store.call(operation)

    async def refresh_models(self, vendor: str, *, client: httpx.AsyncClient | None = None) -> builtins.list[JSON]:
        """Read ``GET {base_url}/models``. Listed models that disappeared are removed;
        models added or corrected by hand stay as they are."""
        row = await self._vendor(vendor)
        if row["kind"] != OPENAI_COMPATIBLE:
            return await self.list_models(vendor)
        lease = await (await self.keys(vendor, row["base_url"])).acquire(set())
        if lease is None:
            raise ConfigurationError(f"{vendor} has no usable API key")
        headers = {"Authorization": "Bearer " + lease.secret} if lease.secret else {}
        own = client is None
        client = client or httpx.AsyncClient(timeout=30, follow_redirects=False)
        try:
            response = await client.get(row["base_url"] + "/models", headers=headers)
            if response.status_code >= 400:
                raise ProviderError("The vendor did not list its models", status_code=response.status_code)
            entries = response.json()["data"]
            found = {entry["id"]: _context_window(entry) for entry in entries
                     if isinstance(entry.get("id"), str) and 0 < len(entry["id"]) <= 200}
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError(f"The vendor did not list its models ({type(exc).__name__}); "
                                "add them by hand") from None
        finally:
            if own:
                await client.aclose()

        def operation(conn: Connection) -> None:
            vendor_id, now = row["id"], self.store._now(conn)
            table = s.vendor_models
            manual = set(conn.scalars(select(table.c.model).where(
                table.c.vendor_id == vendor_id, table.c.source == "manual")))
            conn.execute(delete(table).where(table.c.vendor_id == vendor_id, table.c.source == "listed"))
            for model, window in found.items():
                if model not in manual:
                    conn.execute(insert(table).values(
                        vendor_id=vendor_id, model=model, context_window=window,
                        input_modalities=["text"], source="listed", created_at=now))
        await self.store.call(operation)
        return await self.list_models(vendor)

    # -- runtime -------------------------------------------------------------------------

    async def endpoint(self, vendor: str, model: str, **options: Any) -> EndpointConfig:
        """The endpoint configuration of one of a vendor's models. ``options`` are other
        ``EndpointConfig`` fields (timeouts, ``extra_body``, rate limits)."""
        fixed = {"base_url", "model", "api_key", "api_style"} & options.keys()
        if fixed:
            raise ValueError(f"The vendor decides {sorted(fixed)}")
        row = await self._vendor(vendor)
        entry = await self.model(vendor, model)
        values: JSON = {"model": model, "api_style": row["api_style"],
                        "context_window": entry["context_window"],
                        "input_modalities": frozenset(entry["input_modalities"])}
        if row["kind"] == CLAUDE_SUBSCRIPTION:
            values["claude_code"] = ClaudeCodeSettings.model_validate(row["settings"])
        else:
            values["base_url"] = row["base_url"]
        return EndpointConfig(**{**values, **options})

    async def keys(self, vendor: str, base_url: str) -> VendorKeys:
        """The key source of requests sent to ``base_url`` for this vendor."""
        return VendorKeys(self, (await self._vendor(vendor))["id"], base_url)


class VendorKeys:
    """Chooses the key of each request of one vendor (see ``providers.KeySource``)."""

    def __init__(self, vendors: Vendors, vendor_id: str, base_url: str) -> None:
        self.vendors, self.vendor_id, self.base_url = vendors, vendor_id, base_url

    def _rows(self, conn: Connection) -> builtins.list[JSON]:
        return [dict(row) for row in conn.execute(
            select(s.vendor_keys).where(s.vendor_keys.c.vendor_id == self.vendor_id)).mappings()]

    async def acquire(self, excluded: set[str]) -> KeyLease | None:
        store = self.vendors.store
        rows, now = await store.call(lambda c: (self._rows(c), store._now(c)), write=False)
        if not rows:
            return KeyLease("", None)  # a vendor without keys, such as a local server
        usable = [row for row in rows if row["enabled"] and row["id"] not in excluded
                  and (row["held_until"] is None or row["held_until"] <= now)]
        if not usable:
            return None
        scope = current_generation.get()
        conversation = scope.conversation_id if scope is not None else ""
        # Rendezvous hashing: stable per conversation, spread over conversations, and a
        # held key moves only its own conversations.
        row = max(usable, key=lambda r: hashlib.sha256(f"{conversation}\0{r['id']}".encode()).digest())
        secret = self.vendors._box().open(
            row["secret"], _secret_context(self.vendor_id, row["id"], self.base_url))
        return KeyLease(row["id"], secret, row["label"])

    async def limited(self, lease: KeyLease, retry_after_seconds: float | None) -> None:
        await self._hold(lease, max(1.0, retry_after_seconds or RATE_LIMIT_HOLD_SECONDS), "rate_limited")

    async def refused(self, lease: KeyLease) -> None:
        await self._hold(lease, REFUSED_HOLD_SECONDS, "refused")

    async def wait_seconds(self) -> float | None:
        """Until the first rate-limited key is free again; ``None`` when none will be."""
        store = self.vendors.store
        rows, now = await store.call(lambda c: (self._rows(c), store._now(c)), write=False)
        waits = [max(0.0, row["held_until"] - now) for row in rows
                 if row["enabled"] and row["held_reason"] == "rate_limited"]
        return min(waits) if waits else None

    async def _hold(self, lease: KeyLease, seconds: float, reason: str) -> None:
        if not lease.id:
            return
        store = self.vendors.store
        await store.call(lambda c: c.execute(update(s.vendor_keys).where(s.vendor_keys.c.id == lease.id)
                         .values(held_until=store._now(c) + seconds, held_reason=reason)))


def _check_secret(secret: str) -> None:
    if not isinstance(secret, str) or not secret.strip() or secret != secret.strip() \
            or len(secret) > 4096 or not secret.isprintable() or not secret.isascii():
        raise ValueError("An API key is printable ASCII without surrounding spaces")


def _hint(secret: str) -> str:
    return secret[-4:] if len(secret) >= 12 else ""


def _context_window(entry: JSON) -> int | None:
    for field in _CONTEXT_FIELDS:
        value = entry.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1024:
            return value
    return None


def _public_vendor(row: JSON, key_count: int) -> JSON:
    return {"label": row["label"], "kind": row["kind"], "base_url": row["base_url"],
            "api_style": row["api_style"], "settings": row["settings"], "keys": key_count}


def _public_key(row: JSON, now: float) -> JSON:
    held = row["held_until"] is not None and row["held_until"] > now
    return {"label": row["label"], "hint": row["hint"], "enabled": row["enabled"],
            "held_until": row["held_until"] if held else None,
            "held_reason": row["held_reason"] if held else None}


def _public_model(row: JSON) -> JSON:
    return {"model": row["model"], "context_window": row["context_window"],
            "input_modalities": list(row["input_modalities"]), "source": row["source"]}
