"""The administration API over a platform: access rules, vendors to costs, notifications."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import insert

from perennial_agent import AdminApp, Perennial, SecretBox
from perennial_agent import schema as s
from perennial_agent.blobcrypt import Keyring
from perennial_agent.serve import serve_command

TOKEN = "admin-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "sk-admin-0000000000-WXYZ"


@pytest_asyncio.fixture
async def platform(config):
    box = SecretBox(Keyring({"a": b"a" * 32}, "a"))
    async with Perennial(config, secrets=box, budget_check_seconds=3600) as instance:
        yield instance


def client(app, *, address: str = "127.0.0.1", host: str = "localhost") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(address, 1)),
                             base_url=f"http://{host}", headers=AUTH)


async def ok(response_coroutine) -> dict:
    response = await response_coroutine
    assert response.status_code == 200, response.text
    return response.json()


async def used(platform, model: str = "vendor/model:1") -> None:
    values = {"bucket": int(datetime.now(UTC).timestamp() // 900) * 900, "project": "acme.web",
              "vendor": "work", "key": "main", "model": model, "service_tier": "",
              "prompt_band": 0, "token_type": "input", "tokens": 3_000_000}
    await platform._store.call(lambda c: c.execute(insert(s.usage_totals).values(**values)))


async def test_vendors_to_costs_and_budget_alerts(platform):
    app = AdminApp(platform, token=TOKEN)
    async with client(app) as api:
        assert await ok(api.get("/api/meta")) == {"platform": True, "accounts": False}
        await ok(api.post("/api/vendors", json={"label": "work", "base_url": "https://api.example.com/v1"}))
        added = await api.post("/api/vendors/work/keys", json={"label": "main", "secret": SECRET})
        assert added.status_code == 200 and SECRET not in added.text
        keys = await api.get("/api/vendors/work/keys")
        assert SECRET not in keys.text and keys.json()["keys"][0]["hint"] == "WXYZ"
        off = await ok(api.patch("/api/vendors/work/keys/main", json={"enabled": False}))
        assert off["enabled"] is False
        await ok(api.post("/api/vendors/work/models", json={"model": "vendor/model:1", "context_window": 8192}))
        assert (await ok(api.get("/api/vendors/work/models")))["models"][0]["context_window"] == 8192

        await ok(api.post("/api/prices", json={"vendor": "work", "model": "vendor/model:1",
                                               "prices": {"input": "2"}}))
        [rule] = (await ok(api.get("/api/prices?vendor=work")))["prices"]
        await used(platform)
        [row] = (await ok(api.get("/api/usage?project=acme&group_by=project,model")))["usage"]
        assert row["cost"] == {"USD": "6"} and row["project"] == "acme.web"
        assert (await ok(api.get("/api/usage?from=2999-01-01T00:00:00Z")))["usage"] == []
        # A "+02:00" offset arrives as a space when the query is not escaped.
        assert (await api.get("/api/usage?from=2999-01-01T00:00:00+02:00")).status_code == 200
        ended = await ok(api.patch(f"/api/prices/{rule['id']}", json={"valid_to": "2999-01-01T00:00:00Z"}))
        assert ended["valid_to"].startswith("2999")

        budget = await ok(api.post("/api/budgets", json={"project": "acme", "limit": "5", "period": "day"}))
        assert budget["spent"] == "6"
        await platform.check_budgets()
        listed = await ok(api.get("/api/notifications"))
        [alert] = listed["notifications"]
        assert alert["source"] == "budgets" and alert["threshold"] == 100 and listed["cursor"] == f"0.{alert['id']}"
        assert (await ok(api.get(f"/api/notifications?after={listed['cursor']}")))["notifications"] == []
        await ok(api.post(f"/api/notifications/budgets/{alert['id']}/ack"))
        assert (await api.post("/api/notifications/accounts/1/ack")).status_code == 404
        await ok(api.patch(f"/api/budgets/{budget['id']}", json={"limit": "100"}))
        await ok(api.delete(f"/api/budgets/{budget['id']}"))
        await ok(api.delete(f"/api/prices/{rule['id']}"))
        await ok(api.delete("/api/vendors/work/models?model=vendor%2Fmodel%3A1"))
        await ok(api.delete("/api/vendors/work/keys/main"))
        await ok(api.delete("/api/vendors/work"))
        assert (await ok(api.get("/api/vendors")))["vendors"] == []


@pytest.mark.parametrize(("method", "path", "body", "status"), [
    ("GET", "/api/vendors/nobody/keys", None, 404),
    ("GET", "/api/accounts", None, 404),
    ("GET", "/api/nothing", None, 404),
    ("POST", "/api/vendors", {"label": "w", "base_url": "ftp://x"}, 400),
    ("POST", "/api/vendors", {"label": "w", "base_url": "https://x.example", "extra": 1}, 400),
    ("POST", "/api/vendors", [1], 400),
    ("POST", "/api/budgets", {"limit": "1"}, 400),
    ("POST", "/api/prices", {"vendor": "w", "model": "m", "prices": "1"}, 400),
    ("GET", "/api/usage?group_by=secret", None, 400),
    ("GET", "/api/usage?from=2026-01-01", None, 400),
    ("GET", "/api/notifications?after=abc", None, 400),
    ("GET", "/api/events?after=abc", None, 400),
])
async def test_a_bad_request_says_what_is_wrong(platform, method, path, body, status):
    async with client(AdminApp(platform, token=TOKEN)) as api:
        response = await api.request(method, path, content=None if body is None else json.dumps(body))
        assert response.status_code == status and response.json()["error"], response.text


async def test_who_may_call(platform):
    local = AdminApp(platform, token=TOKEN)
    async with client(local, address="172.17.0.1") as bridge:
        assert (await bridge.get("/api/vendors")).status_code == 403
    exposed = AdminApp(platform, token=TOKEN, allowed_hosts=["Admin.example.com", "localhost:8766"])
    for host in ("admin.example.com", "localhost:8766"):
        async with client(exposed, address="172.17.0.1", host=host) as api:
            assert (await api.get("/api/vendors")).status_code == 200
            wrong = await api.get("/api/vendors", headers={"Authorization": "Bearer nope"})
            assert wrong.status_code == 401
    async with client(exposed, host="evil.example") as rebound:
        assert (await rebound.get("/api/vendors")).status_code == 403
        assert (await rebound.get("/")).status_code == 403
    with pytest.raises(ValueError, match="16"):
        AdminApp(platform, token="short")
    with pytest.raises(ValueError, match="platform"):
        AdminApp()


async def test_the_event_stream_sends_budget_alerts(platform):
    await platform.vendors.add("work", base_url="https://api.example.com/v1")
    await platform.prices.add("work", "m", {"input": "1"})
    await platform.budgets.add(limit="1", period="day")
    await used(platform, "m")
    await platform.check_budgets()
    sent, leave = [], asyncio.Event()

    async def receive():
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            leave.set()

    scope = {"type": "http", "method": "GET", "path": "/api/events", "query_string": b"",
             "client": ("127.0.0.1", 1),
             "headers": [(b"host", b"localhost"), (b"authorization", f"Bearer {TOKEN}".encode())]}
    async with asyncio.timeout(5):
        await AdminApp(platform, token=TOKEN)(scope, receive, send)
    assert sent[1]["body"].startswith(b"id: 0.") and b"budget_threshold" in sent[1]["body"]


def test_serving_beyond_this_machine_needs_allowed_hosts(monkeypatch):
    from perennial_agent import ConfigurationError

    monkeypatch.delenv("PERENNIAL_ADMIN_ALLOWED_HOSTS", raising=False)
    with pytest.raises(ConfigurationError, match="ALLOWED_HOSTS"):
        serve_command(["--host", "0.0.0.0"])
