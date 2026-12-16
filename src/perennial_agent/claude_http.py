"""HTTP for :class:`~perennial_agent.claude_service.ClaudeAccountsService` (plain ASGI).

For the machine's owner only. A request must come from this machine, name it as a local
host (so another site cannot reach it through DNS rebinding) and, for the API, carry the
token. Serve it on 127.0.0.1.

    GET    /                                 a page for local testing (#token=...)
    GET    /claude-accounts.js               the <claude-accounts> web component
    GET    /api/accounts                     accounts, sign-in time left, limits, usage
    POST   /api/accounts                     {"label"}
    PATCH  /api/accounts/{id}                {"label"?, "enabled"?}
    DELETE /api/accounts/{id}
    POST   /api/accounts/{id}/login          {"email"?}: opens the browser on this machine
    GET    /api/accounts/{id}/login          {"state"}
    DELETE /api/accounts/{id}/login          cancel
    POST   /api/accounts/{id}/logout
    POST   /api/retry                        {"account"?}: lift usage-limit holds now
    GET    /api/notifications?after=ID
    POST   /api/notifications/{id}/ack
    GET    /api/events?after=ID              server-sent events, one per notification
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs

from .claude_service import ClaudeAccountsService
from .types import JSON

MAX_BODY = 16_384
EVENT_POLL_SECONDS = 2.0
_LOOPBACK = {"127.0.0.1", "::1"}
_LOCAL_HOST = re.compile(r"^(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$")
_STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
           "/claude-accounts.js": ("claude-accounts.js", "text/javascript; charset=utf-8")}


class _HTTPError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status, self.message = status, message


class ClaudeAccountsApp:
    def __init__(self, service: ClaudeAccountsService, *, token: str | None = None) -> None:
        self.service = service
        self.token = token or secrets.token_urlsafe(32)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await self.service.start()
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await self.service.close()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        try:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            client = scope.get("client")
            if (not client or client[0] not in _LOOPBACK
                    or not _LOCAL_HOST.match(headers.get("host", ""))):
                raise _HTTPError(403, "Only this machine may use this")
            path, method = scope["path"], scope["method"]
            if method == "GET" and path in _STATIC:
                name, media_type = _STATIC[path]
                content = files("perennial_agent").joinpath("web", name).read_bytes()
                await self._send(send, 200, content, media_type)
                return
            if not secrets.compare_digest(headers.get("authorization", "").encode(),
                                          f"Bearer {self.token}".encode()):
                raise _HTTPError(401, "Missing or wrong token")
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            if method == "GET" and path == "/api/events":
                await self._events(_after(query), receive, send)
                return
            body = await _body(receive)
            await self._json(send, 200, await self._route(method, path, query, body))
        except _HTTPError as exc:
            await self._json(send, exc.status, {"error": exc.message})
        except KeyError as exc:
            await self._json(send, 404, {"error": str(exc.args[0])})
        except ValueError as exc:
            await self._json(send, 400, {"error": str(exc)})
        except RuntimeError as exc:
            await self._json(send, 409, {"error": str(exc)})

    async def _route(self, method: str, path: str, query: dict[str, list[str]], body: JSON) -> Any:
        service = self.service
        parts = path.strip("/").split("/")
        if parts[0] != "api":
            raise _HTTPError(404, "Not found")
        match method, parts[1:]:
            case "GET", ["accounts"]:
                return {"accounts": await service.list()}
            case "POST", ["accounts"]:
                return await service.add(_text(body, "label", required=True) or "")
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
            case "GET", ["notifications"]:
                return {"notifications": service.feed.list(_after(query))}
            case "POST", ["notifications", identifier, "ack"]:
                if not service.feed.acknowledge(int(identifier)):
                    raise _HTTPError(404, "No such notification")
                return {}
        raise _HTTPError(404, "Not found")

    async def _events(self, after: int, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream"), (b"cache-control", b"no-store")]})

        async def disconnected() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        gone = asyncio.create_task(disconnected())
        try:
            while not gone.done():
                chunk = b""
                for item in self.service.feed.list(after):
                    after = item["id"]
                    chunk += f"id: {after}\ndata: {json.dumps(item)}\n\n".encode()
                await send({"type": "http.response.body", "body": chunk or b": waiting\n\n",
                            "more_body": True})
                await asyncio.wait({gone}, timeout=EVENT_POLL_SECONDS)
        finally:
            gone.cancel()

    async def _json(self, send: Any, status: int, data: Any) -> None:
        await self._send(send, status, json.dumps(data).encode(), "application/json")

    async def _send(self, send: Any, status: int, body: bytes, media_type: str) -> None:
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", media_type.encode()), (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]})
        await send({"type": "http.response.body", "body": body})


def _after(query: dict[str, list[str]]) -> int:
    return int(query.get("after", ["0"])[0])


def _text(body: JSON, name: str, *, required: bool = False) -> str | None:
    value = body.get(name)
    if value is None and not required:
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
