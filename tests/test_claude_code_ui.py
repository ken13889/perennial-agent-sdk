"""The accounts service, its notifications and its HTTP app, with a fake CLI."""
from __future__ import annotations

import asyncio
import json
import sys
import time

import httpx
import pytest

pytest.importorskip("claude_agent_sdk")

from perennial_agent.admin_http import AdminApp  # noqa: E402
from perennial_agent.claude_service import ClaudeAccountsService  # noqa: E402
from tests.test_async_jobs import until  # noqa: E402
from tests.test_claude_code import endpoint  # noqa: E402

TOKEN = "secret-token-for-tests"
# Plays `claude auth ...`: signed in once the folder holds auth.json.
FAKE_CLI = """
import json, os, pathlib, sys, time
folder = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
state = folder / "auth.json"
command = sys.argv[2]
if command == "status":
    print(state.read_text() if state.is_file() else json.dumps({"loggedIn": False}))
elif command == "login":
    if "slow@example.com" in sys.argv:
        time.sleep(60)
    state.write_text(json.dumps({"loggedIn": True, "email": "me@example.com", "orgId": "o",
        "subscriptionType": "pro", "loginExpiresAt": "2099-01-01T00:00:00Z"}))
elif command == "logout":
    state.unlink(missing_ok=True)
"""


@pytest.fixture
def service(tmp_path):
    script = tmp_path / "fake_cli.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    return ClaudeAccountsService(endpoint(tmp_path).claude_code, cli=[sys.executable, str(script)])


def sign_in(account, *, expires_in):
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + expires_in))
    account.config_dir.mkdir(parents=True, exist_ok=True)
    (account.config_dir / "auth.json").write_text(json.dumps(
        {"loggedIn": True, "email": f"{account.id}@example.com", "orgId": account.id,
         "loginExpiresAt": expires}), encoding="utf-8")


def kinds(items):
    return sorted(item["kind"] for item in items)


async def test_sign_in_and_out(service):
    assert (await service.list())[0]["state"] == "signed_out"
    await service.start_login("default")

    async def done():
        return service.login_state("default") == "succeeded"

    assert await until(done)
    view = (await service.list())[0]
    assert view["state"] == "available" and view["plan"] == "pro"
    assert view["login_seconds_left"] > 86400
    assert (await service.logout("default"))["state"] == "signed_out"


async def test_a_sign_in_can_be_cancelled_and_only_one_runs(service):
    await service.start_login("default", email="slow@example.com")
    with pytest.raises(RuntimeError, match="already open"):
        await service.start_login("default")
    with pytest.raises(ValueError):
        await ClaudeAccountsService(service.settings).start_login("default", email="--console")
    await service.cancel_login("default")
    assert service.login_state("default") == "cancelled"


async def test_notifications_are_told_once_and_resolve(service):
    sign_in(service.accounts.get("default"), expires_in=3600)
    second = service.accounts.add("Second")
    sign_in(second, expires_in=10 * 86400)
    seen = []

    async def forward(notice):
        seen.append(notice["kind"])

    service.on_notification = forward
    assert kinds(await service.check()) == ["login_expiring"]
    assert await service.check() == [] and seen == ["login_expiring"]
    second.limit.block(time.time() + 3600, 900)
    assert kinds(await service.check()) == ["account_exhausted"]
    service.accounts.get("default").limit.block(None, 900)
    assert kinds(await service.check()) == ["all_accounts_exhausted"]
    await service.retry()
    assert kinds(await service.check()) == ["capacity_restored"]
    second.record_usage({"rate_limit_type": "seven_day", "utilization": 0.95, "status": "rejected",
                         "overage_status": "allowed", "resets_at": time.time() + 3600})
    assert kinds(await service.check()) == ["overage_used", "weekly_usage_high"]
    assert len(seen) == 6


async def test_a_failed_delivery_is_owed(service, monkeypatch):
    calls = []

    async def forward(notice):
        calls.append(notice["id"])
        if len(calls) == 1:
            raise ConnectionError("mail server down")

    service.on_notification = forward
    await service.check()  # signed out
    await service.check()
    assert len(calls) == 1, "not hammered"
    later = time.time() + 400
    monkeypatch.setattr(time, "time", lambda: later)
    await service.check()
    await service.check()
    assert len(calls) == 2


async def test_the_http_api_is_local_and_needs_the_token(service):
    app = AdminApp(accounts=service, token=TOKEN)

    def client(address="127.0.0.1", host="127.0.0.1"):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(address, 1)),
                                 base_url=f"http://{host}")

    auth = {"Authorization": f"Bearer {TOKEN}"}
    async with client() as local:
        assert (await local.get("/api/accounts")).status_code == 401
        assert "perennial-admin" in (await local.get("/")).text
        assert "customElements" in (await local.get("/perennial-admin.js")).text
        added = await local.post("/api/accounts", json={"label": "Work"}, headers=auth)
        assert added.json()["id"] == "work"
        patched = await local.patch("/api/accounts/work", json={"enabled": False}, headers=auth)
        assert patched.json()["state"] == "disabled"
        assert (await local.patch("/api/accounts/nope", json={}, headers=auth)).status_code == 404
        assert (await local.post("/api/accounts", json={}, headers=auth)).status_code == 400
        listed = (await local.get("/api/accounts", headers=auth)).json()["accounts"]
        assert [a["id"] for a in listed] == ["default", "work"]
        await service.check()
        notices = (await local.get("/api/notifications", headers=auth)).json()["notifications"]
        assert (await local.post(f"/api/notifications/accounts/{notices[0]['id']}/ack",
                                 headers=auth)).status_code == 200
        assert (await local.delete("/api/accounts/work", headers=auth)).status_code == 200
    async with client(address="192.168.1.5") as remote:
        assert (await remote.get("/api/accounts", headers=auth)).status_code == 403
    async with client(host="evil.example") as rebound:
        assert (await rebound.get("/api/accounts", headers=auth)).status_code == 403


async def test_the_event_stream_ends_when_the_client_leaves(service):
    app = AdminApp(accounts=service, token=TOKEN)
    await service.check()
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
        await app(scope, receive, send)
    assert b"login_expired" in sent[1]["body"]
