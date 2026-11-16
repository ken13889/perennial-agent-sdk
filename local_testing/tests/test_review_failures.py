"""Real origin-store cleanup and stable local review errors (N1/N2)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from continuum_authorization.errors import AuthorizationError

from local_testing import review
from local_testing.app import create_app
from local_testing.engine import run_experiment


@pytest.fixture
async def pool(monkeypatch):
    credentials = review.CredentialPool(max_entries=5)
    monkeypatch.setattr(review, "CREDENTIALS", credentials)
    yield credentials
    await credentials.retire_all()


async def open_store(root: Path):
    (root / "experiment").mkdir(parents=True, exist_ok=True)
    async with review.stack(root):
        pass


@pytest.mark.asyncio
async def test_eviction_and_teardown_revoke_in_real_origins(tmp_path, pool):
    first, second = tmp_path / "first", tmp_path / "second"
    await open_store(first)
    old = list(pool._entries.values())
    assert review.credential_inventory(first)["active"] == 5
    await open_store(second)
    assert review.credential_inventory(first)["revoked"] == 5
    assert review.credential_inventory(first)["active"] == 0
    assert review.credential_inventory(second)["active"] == pool.stats()["active"] == 5
    async with review._origin(old[0].database) as (backend, _):
        with pytest.raises(AuthorizationError) as rejected:
            await backend.authenticate(old[0].token)
        assert rejected.value.code == "unauthenticated"
    result = await review.revoke_process_credentials()
    assert result == {"databases": 1, "revoked": 10, "failed": 0, "remaining": 0}
    assert pool.stats()["active"] == pool.stats()["retiring"] == 0
    assert review.credential_inventory(second)["revoked"] == 5
    assert review.credential_inventory(second)["active"] == 0
    await pool.retire_all()  # repeated teardown neither reissues nor re-revokes.
    assert pool.revoked == 10


@pytest.mark.asyncio
async def test_failed_revoke_blocks_issuance_and_recovers(tmp_path, pool, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    await open_store(first)
    original = review._origin
    identities = {entry.key_id for entry in pool._entries.values()}

    @asynccontextmanager
    async def unavailable(database):
        raise OSError("test store is unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(review, "_origin", unavailable)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="capacity is exhausted"):
            await open_store(second)
        assert pool.issued == 5
        assert pool.stats()["active"] == review.credential_inventory(first)["active"] == 5
        assert pool.stats()["retiring"] == 5
        assert len(pool._entries) + len(pool._retiring) == pool.max_entries
        assert {entry.key_id for entry in pool._retiring} == identities
        assert review.credential_inventory(second)["retained"] == 0
    monkeypatch.setattr(review, "_origin", original)
    # Normal admission retries pending retirement and recovers the capacity.
    await open_store(second)
    assert pool.stats()["retiring"] == 0
    assert review.credential_inventory(first)["revoked"] == 5
    assert pool.stats()["active"] == 5


@pytest.mark.asyncio
async def test_rotation_revokes_previous_real_keys(tmp_path, pool):
    root = tmp_path / "rotation"
    pool.ttl_seconds = 60  # inside the proactive refresh margin, without sleeping.
    await open_store(root)
    await open_store(root)
    inventory = review.credential_inventory(root)
    assert (inventory["active"], inventory["revoked"], inventory["retained"]) == (5, 5, 10)
    assert pool.rotated == 5 and pool.failed == 0
    assert pool.stats()["retiring"] == 0


@pytest.mark.asyncio
async def test_cancelled_cleanup_retains_all_keys(tmp_path, pool, monkeypatch):
    root = tmp_path / "cancellation"
    await open_store(root)
    original = review._origin
    started = asyncio.Event()
    finished = asyncio.Event()

    @asynccontextmanager
    async def paused(database):
        started.set()
        try:
            await asyncio.Event().wait()
            yield  # pragma: no cover
        finally:
            finished.set()

    monkeypatch.setattr(review, "_origin", paused)
    task = asyncio.create_task(pool.retire_all())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    assert pool.stats()["active"] == pool.stats()["retiring"] == 5
    monkeypatch.setattr(review, "_origin", original)
    assert (await pool.retire_all())["remaining"] == 0
    assert review.credential_inventory(root)["revoked"] == 5


@pytest.mark.asyncio
async def test_removed_key_clears_pending_retirement(tmp_path, pool, monkeypatch):
    import sqlite3

    root = tmp_path / "removed"
    await open_store(root)
    entry = next(iter(pool._entries.values()))
    # A separate authorized cleanup may remove a credential while this process is
    # retaining its pending retirement. Only this disposable fixture is modified.
    connection = sqlite3.connect(root / "authorization.db")
    try:
        connection.execute("DELETE FROM api_credentials WHERE key_id=?", (entry.key_id,))
        connection.commit()
    finally:
        connection.close()
    pool._queue_retirement(entry)
    pool._entries.pop((entry.database, entry.principal_id, entry.kind))
    assert await pool._retire(entry)
    assert entry.state == "not_found" and entry not in pool._retiring


@pytest.mark.asyncio
async def test_app_shutdown_revokes_durable_keys(tmp_path, pool):
    root = tmp_path / "run-0000000000ee"
    await run_experiment(root, repetitions=1, offline=True)
    await review.request_review(root)
    app = create_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        detail = await client.get(f"/api/runs/{root.name}/review")
        assert detail.status_code == 200
        assert review.credential_inventory(root)["active"] == 5
    inventory = review.credential_inventory(root)
    assert inventory["active"] == 0 and inventory["revoked"] == 5
    assert pool.failed == 0 and pool.stats()["retiring"] == 0


@pytest.mark.asyncio
async def test_real_evidence_error_bodies_are_stable(tmp_path, pool, caplog):
    root = tmp_path / "run-0000000000ef"
    await run_experiment(root, repetitions=1, offline=True)
    await review.request_review(root)
    app = create_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for route in ("evidence", "download"):
            response = await client.get(f"/api/runs/{root.name}/review/{route}/artifact:foreign")
            assert response.status_code == 409
            assert response.json() == {"detail": "Evidence is unavailable for this review"}
        detail = (await client.get(f"/api/runs/{root.name}/review")).json()
        artifact = detail["action"]["evidence"][0]["artifact_id"]
        for route in ("evidence", "download"):
            response = await client.get(f"/api/runs/{root.name}/review/{route}/{artifact}")
            assert response.status_code == 200
    assert "HTTPStatusError" in caplog.text  # diagnostics stay in server logs.


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["evidence/artifact:missing", "download/artifact:missing", ""])
async def test_internal_failures_do_not_escape_review_api(tmp_path, monkeypatch, route):
    from local_testing import app as app_module
    from local_testing.engine import save_json

    root = tmp_path / "run-0000000000ed"
    save_json(root / "summary.json", {"run_id": root.name, "phase": "awaiting_review",
                                      "approval": {"request_id": "request"}})

    async def broken(*args, **kwargs):
        raise RuntimeError("internal database path and sensitive diagnostic")

    for name in ("read_evidence", "download_evidence", "review_detail"):
        monkeypatch.setattr(app_module, name, broken)
    app = create_app(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/runs/{root.name}/review" + ("/" + route if route else ""))
    assert response.status_code == 409
    expected = "Evidence is unavailable for this review" if route else "Review detail is unavailable"
    assert response.json() == {"detail": expected}
