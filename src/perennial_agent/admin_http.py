"""The administration HTTP API and page (plain ASGI), for the owner of the deployment.

It serves a :class:`~perennial_agent.Perennial` platform (vendors, keys, models, usage,
prices, budgets), a :class:`~perennial_agent.claude_service.ClaudeAccountsService`, or
both. Every API request carries the bearer token. Without ``allowed_hosts`` only this
machine is served. With it (a container, or a reverse proxy that terminates TLS) a request
must name one of those hosts, so another site cannot reach the API through DNS rebinding.

    GET    /                                   the page (#token=...)
    GET    /perennial-admin.js                 the <perennial-admin> web component
    GET    /api/meta                           which of the two parts are served

    GET    /api/vendors                        POST {"label", "kind"?, "base_url"?, "api_style"?,
                                                     "settings"?}
    PATCH  /api/vendors/{label}                {"base_url"?, "api_style"?, "settings"?}
    DELETE /api/vendors/{label}
    GET    /api/vendors/{label}/keys           POST {"label", "secret"} (never returned)
    PATCH  /api/vendors/{label}/keys/{key}     {"enabled"?, "secret"?, "release"?}
    DELETE /api/vendors/{label}/keys/{key}
    GET    /api/vendors/{label}/models         POST {"model", "context_window"?, "input_modalities"?}
    POST   /api/vendors/{label}/models/refresh
    DELETE /api/vendors/{label}/models?model=ID

    GET    /api/usage?from&to&project&vendor&key&model&group_by=a,b&depth
                                               tokens and costs per group
    GET    /api/prices?vendor&model            POST {"vendor", "model", "prices": {type: "1.25"},
                                                     "currency"?, "valid_from"?, "valid_to"?,
                                                     "service_tier"?, "min_prompt_tokens"?,
                                                     "recurrence"?}
    PATCH  /api/prices/{id}                    {"valid_to"}
    DELETE /api/prices/{id}
    GET    /api/budgets                        POST {"limit", "period", "currency"?, "project"?,
                                                     "vendor"?, "key"?}
    PATCH  /api/budgets/{id}                   {"limit"}
    DELETE /api/budgets/{id}

    GET    /api/accounts                       Claude accounts, sign-in time left, limits, usage
    POST   /api/accounts                       {"label"}
    PATCH  /api/accounts/{id}                  {"label"?, "enabled"?}
    DELETE /api/accounts/{id}
    POST   /api/accounts/{id}/login            {"email"?}: opens the browser on the server
    GET    /api/accounts/{id}/login            {"state"}
    DELETE /api/accounts/{id}/login            cancel
    POST   /api/accounts/{id}/logout
    POST   /api/retry                          {"account"?}: lift usage-limit holds now

    GET    /api/notifications?after=CURSOR     {"notifications", "cursor"}
    POST   /api/notifications/{source}/{id}/ack
    GET    /api/events?after=CURSOR            server-sent events, one per notification
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Sequence
from datetime import datetime
from importlib.resources import files
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote

from .errors import ConfigurationError, ProviderError
from .types import JSON

if TYPE_CHECKING:
    from .claude_service import ClaudeAccountsService
    from .platform import Perennial

MAX_BODY = 16_384
EVENT_POLL_SECONDS = 2.0
_LOOPBACK = {"127.0.0.1", "::1"}
_LOCAL_HOST = re.compile(r"^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
_STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
           "/perennial-admin.js": ("perennial-admin.js", "text/javascript; charset=utf-8")}


class _HTTPError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status, self.message = status, message


class AdminApp:
    def __init__(self, platform: Perennial | None = None,
                 accounts: ClaudeAccountsService | None = None, *, token: str | None = None,
                 allowed_hosts: Sequence[str] = ()) -> None:
        """``allowed_hosts`` are exact ``Host`` header values such as
        ``admin.example.com`` or ``localhost:8766``. The lifespan starts and closes the
        accounts service; the platform is the caller's to open and close."""
        if platform is None and accounts is None:
            raise ValueError("Serve a platform, the Claude accounts, or both")
        if token is not None and len(token) < 16:
            raise ValueError("The token needs at least 16 characters")
        self.platform, self.accounts = platform, accounts
        self.token = token or secrets.token_urlsafe(32)
        self.allowed_hosts = frozenset(host.strip().lower() for host in allowed_hosts if host.strip())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    if self.accounts is not None:
                        await self.accounts.start()
                    await send({"type": "lifespan.startup.complete"})
                else:
                    if self.accounts is not None:
                        await self.accounts.close()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        try:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            self._check_origin(scope.get("client"), headers.get("host", "").lower())
            path, method = scope["path"], scope["method"]
            if method == "GET" and path in _STATIC:
                name, media_type = _STATIC[path]
                content = files("perennial_agent").joinpath("web", name).read_bytes()
                await self._send(send, 200, content, media_type)
                return
            if not secrets.compare_digest(headers.get("authorization", "").encode(),
                                          f"Bearer {self.token}".encode()):
                raise _HTTPError(401, "Missing or wrong token")
            query = {name: values[-1] for name, values in
                     parse_qs(scope.get("query_string", b"").decode("latin-1")).items()}
            if method == "GET" and path == "/api/events":
                await self._events(headers.get("last-event-id") or query.get("after", ""), receive, send)
                return
            body = await _body(receive)
            # Segments are decoded after splitting, so a label may hold an encoded slash.
            raw = scope.get("raw_path") or path.encode()
            parts = [unquote(part) for part in raw.decode("latin-1").split("?")[0].strip("/").split("/")]
            await self._json(send, 200, await self._route(method, parts, query, body))
        except _HTTPError as exc:
            await self._json(send, exc.status, {"error": exc.message})
        except KeyError as exc:
            await self._json(send, 404, {"error": str(exc.args[0])})
        except (ValueError, TypeError, ConfigurationError) as exc:
            await self._json(send, 400, {"error": str(exc)})
        except ProviderError as exc:
            await self._json(send, 502, {"error": str(exc)})
        except RuntimeError as exc:
            await self._json(send, 409, {"error": str(exc)})

    def _check_origin(self, client: Any, host: str) -> None:
        if self.allowed_hosts:
            if host not in self.allowed_hosts:
                raise _HTTPError(403, "This host name is not allowed")
        elif not client or client[0] not in _LOOPBACK or not _LOCAL_HOST.match(host):
            raise _HTTPError(403, "Only this machine may use this")

    # -- routes ------------------------------------------------------------------------

    async def _route(self, method: str, parts: list[str], query: dict[str, str], body: JSON) -> Any:
        if not parts or parts[0] != "api":
            raise _HTTPError(404, "Not found")
        rest = parts[1:]
        if method == "GET" and rest == ["meta"]:
            return {"platform": self.platform is not None, "accounts": self.accounts is not None}
        if rest[:1] == ["notifications"]:
            return await self._notifications(method, rest[1:], query)
        if rest[:1] in (["accounts"], ["retry"]) and self.accounts is not None:
            return await self._accounts(method, rest, body)
        if rest[:1] == ["vendors"] and self.platform is not None:
            return await self._vendors(method, rest[1:], query, body)
        if rest[:1] == ["usage"] and method == "GET" and len(rest) == 1 and self.platform is not None:
            return await self._usage(query)
        if rest[:1] == ["prices"] and self.platform is not None:
            return await self._prices(method, rest[1:], query, body)
        if rest[:1] == ["budgets"] and self.platform is not None:
            return await self._budgets(method, rest[1:], body)
        raise _HTTPError(404, "Not found")

    async def _vendors(self, method: str, rest: list[str], query: dict[str, str], body: JSON) -> Any:
        assert self.platform is not None
        vendors = self.platform.vendors
        match method, rest:
            case "GET", []:
                return {"vendors": await vendors.list()}
            case "POST", []:
                return await vendors.add(_required(body, "label"), **_only(
                    body, {"kind", "base_url", "api_style", "settings"}, also={"label"}))
            case "PATCH", [vendor]:
                return await vendors.update(vendor, **_only(body, {"base_url", "api_style", "settings"}))
            case "DELETE", [vendor]:
                await vendors.remove(vendor)
                return {}
            case "GET", [vendor, "keys"]:
                return {"keys": await vendors.list_keys(vendor)}
            case "POST", [vendor, "keys"]:
                return await vendors.add_key(vendor, _required(body, "label"), _required(body, "secret"))
            case "PATCH", [vendor, "keys", key]:
                changes = _only(body, {"enabled", "secret", "release"})
                for name in ("enabled", "release"):
                    if name in changes and not isinstance(changes[name], bool):
                        raise ValueError(f"{name} must be true or false")
                return await vendors.update_key(vendor, key, **changes)
            case "DELETE", [vendor, "keys", key]:
                await vendors.remove_key(vendor, key)
                return {}
            case "GET", [vendor, "models"]:
                return {"models": await vendors.list_models(vendor)}
            case "POST", [vendor, "models", "refresh"]:
                return {"models": await vendors.refresh_models(vendor)}
            case "POST", [vendor, "models"]:
                options = _only(body, {"context_window", "input_modalities"}, also={"model"})
                if "input_modalities" in options:
                    options["input_modalities"] = tuple(options["input_modalities"])
                return await vendors.set_model(vendor, _required(body, "model"), **options)
            case "DELETE", [vendor, "models"]:
                await vendors.remove_model(vendor, _required(query, "model"))
                return {}
        raise _HTTPError(404, "Not found")

    async def _usage(self, query: dict[str, str]) -> Any:
        assert self.platform is not None
        filters: JSON = {name: query[name] for name in ("project", "vendor", "key", "model") if query.get(name)}
        for parameter, name in (("from", "since"), ("to", "until")):
            if query.get(parameter):
                filters[name] = _moment(query[parameter])
        if "group_by" in query:
            filters["group_by"] = tuple(part for part in query["group_by"].split(",") if part)
        if query.get("depth"):
            filters["depth"] = int(query["depth"])
        return {"usage": await self.platform.usage.costs(**filters)}

    async def _prices(self, method: str, rest: list[str], query: dict[str, str], body: JSON) -> Any:
        assert self.platform is not None
        prices = self.platform.prices
        match method, rest:
            case "GET", []:
                return {"prices": await prices.list(vendor=query.get("vendor"), model=query.get("model"))}
            case "POST", []:
                options = _only(body, {"currency", "valid_from", "valid_to", "service_tier",
                                       "min_prompt_tokens", "recurrence"},
                                also={"vendor", "model", "prices"})
                for name in ("valid_from", "valid_to"):
                    if options.get(name) is not None:
                        options[name] = _moment(options[name])
                if not isinstance(body.get("prices"), dict):
                    raise ValueError("prices maps token types to prices")
                return {"prices": await prices.add(_required(body, "vendor"), _required(body, "model"),
                                                   body["prices"], **options)}
            case "PATCH", [identifier]:
                return await prices.end(identifier, _moment(_required(body, "valid_to")))
            case "DELETE", [identifier]:
                await prices.remove(identifier)
                return {}
        raise _HTTPError(404, "Not found")

    async def _budgets(self, method: str, rest: list[str], body: JSON) -> Any:
        assert self.platform is not None
        budgets = self.platform.budgets
        match method, rest:
            case "GET", []:
                return {"budgets": await budgets.list()}
            case "POST", []:
                options = _only(body, {"currency", "project", "vendor", "key"}, also={"limit", "period"})
                return await budgets.add(limit=_required(body, "limit"),
                                         period=_required(body, "period"), **options)
            case "PATCH", [identifier]:
                return await budgets.update(identifier, limit=_required(body, "limit"))
            case "DELETE", [identifier]:
                await budgets.remove(identifier)
                return {}
        raise _HTTPError(404, "Not found")

    async def _accounts(self, method: str, rest: list[str], body: JSON) -> Any:
        service = self.accounts
        assert service is not None
        match method, rest:
            case "GET", ["accounts"]:
                return {"accounts": await service.list()}
            case "POST", ["accounts"]:
                return await service.add(_required(body, "label"))
            case "PATCH", ["accounts", identifier]:
                enabled = body.get("enabled")
                if enabled is not None and not isinstance(enabled, bool):
                    raise ValueError("enabled must be true or false")
                return await service.update(identifier, label=_text(body, "label"), enabled=enabled)
            case "DELETE", ["accounts", identifier]:
                await service.remove(identifier)
                return {}
            case "POST", ["accounts", identifier, "login"]:
                return await service.start_login(identifier, email=_text(body, "email"))
            case "GET", ["accounts", identifier, "login"]:
                return {"state": service.login_state(identifier)}
            case "DELETE", ["accounts", identifier, "login"]:
                await service.cancel_login(identifier)
                return {"state": service.login_state(identifier)}
            case "POST", ["accounts", identifier, "logout"]:
                return await service.logout(identifier)
            case "POST", ["retry"]:
                await service.retry(_text(body, "account"))
                return {}
        raise _HTTPError(404, "Not found")

    # -- notifications -------------------------------------------------------------------

    async def _listed(self, cursor: str) -> tuple[list[JSON], str]:
        """Notifications of both sources after ``cursor`` ("<accounts id>.<budgets id>")."""
        match = re.fullmatch(r"(\d+)\.(\d+)", cursor or "0.0")
        if match is None:
            raise ValueError("Not a notification cursor")
        after = {"accounts": int(match.group(1)), "budgets": int(match.group(2))}
        found: list[JSON] = []
        if self.accounts is not None:
            found += [{**item, "source": "accounts"} for item in self.accounts.feed.list(after["accounts"])]
        if self.platform is not None:
            found += [{**item, "source": "budgets", "resolved_at": None}
                      for item in await self.platform.budgets.notifications(after["budgets"])]
        items = []
        for item in sorted(found, key=lambda entry: (entry["created_at"], entry["source"], entry["id"])):
            after[item["source"]] = max(after[item["source"]], item["id"])
            items.append({**item, "cursor": f"{after['accounts']}.{after['budgets']}"})
        return items, f"{after['accounts']}.{after['budgets']}"

    async def _notifications(self, method: str, rest: list[str], query: dict[str, str]) -> Any:
        match method, rest:
            case "GET", []:
                items, cursor = await self._listed(query.get("after", ""))
                return {"notifications": items, "cursor": cursor}
            case "POST", [source, identifier, "ack"]:
                number = int(identifier)
                found = False
                if source == "accounts" and self.accounts is not None:
                    found = self.accounts.feed.acknowledge(number)
                elif source == "budgets" and self.platform is not None:
                    found = await self.platform.budgets.acknowledge(number)
                if not found:
                    raise _HTTPError(404, "No such notification")
                return {}
        raise _HTTPError(404, "Not found")

    async def _events(self, cursor: str, receive: Any, send: Any) -> None:
        await self._listed(cursor)  # refuses a bad cursor before the stream starts
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream"), (b"cache-control", b"no-store")]})

        async def disconnected() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        gone = asyncio.create_task(disconnected())
        try:
            while not gone.done():
                items, cursor = await self._listed(cursor)
                chunk = "".join(f"id: {item['cursor']}\ndata: {json.dumps(item)}\n\n" for item in items)
                await send({"type": "http.response.body", "body": chunk.encode() or b": waiting\n\n",
                            "more_body": True})
                await asyncio.wait({gone}, timeout=EVENT_POLL_SECONDS)
        finally:
            gone.cancel()

    async def _json(self, send: Any, status: int, data: Any) -> None:
        await self._send(send, status, json.dumps(data).encode(), "application/json")

    async def _send(self, send: Any, status: int, body: bytes, media_type: str) -> None:
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", media_type.encode()), (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"), (b"x-frame-options", b"DENY")]})
        await send({"type": "http.response.body", "body": body})


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("A time is an ISO 8601 text with a time zone")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "+"))
    if moment.tzinfo is None:
        raise ValueError("A time needs a time zone")
    return moment


def _only(body: JSON, names: set[str], *, also: set[str] = frozenset()) -> JSON:  # type: ignore[assignment]
    """The optional fields of a request; anything unexpected is refused."""
    unknown = body.keys() - names - also
    if unknown:
        raise ValueError(f"Unknown fields: {', '.join(sorted(unknown))}")
    return {name: body[name] for name in names & body.keys()}


def _required(source: dict[str, Any], name: str) -> str:
    value = source.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty text")
    return value.strip()


def _text(body: JSON, name: str) -> str | None:
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"{name} must be a non-empty text")
    return value.strip()


async def _body(receive: Any) -> JSON:
    data = b""
    while True:
        message = await receive()
        data += message.get("body", b"")
        if len(data) > MAX_BODY:
            raise _HTTPError(413, "Request too large")
        if not message.get("more_body"):
            break
    if not data:
        return {}
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ValueError("The body must be a JSON object")
    return parsed
