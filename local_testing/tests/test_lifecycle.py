"""End-to-end lifecycle, assurance, evidence, provenance and resource tests.

Runs use the scripted offline model against the real observer and real authorization
ASGI applications. Durable boundaries are exercised with barriers and direct state
inspection, never paid inference or fixed sleeps.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

import httpx
import pytest
from continuum_observer.approvals import PromotionService
from continuum_observer.contracts import ActionEnvelope, ArtifactRef
from continuum_observer.errors import Conflict, Forbidden

from local_testing.app import create_app
from local_testing.engine import ScriptedModel, read_json, run_experiment, save_json
from local_testing.review import (
    CREDENTIALS,
    HUMAN_REVIEWER,
    SELF_TEST_REVIEWER,
    ArtifactHost,
    UnsupportedProfile,
    credential_inventory,
    decide,
    download_evidence,
    expected_request_id,
    export_status,
    preread_profile,
    read_evidence,
    request_review,
    review_detail,
    review_submission_key,
    stack,
)
from local_testing.state import AppState, WorkflowConflict


async def _offline_run(root):
    return await run_experiment(root, repetitions=1, offline=True)


async def _reviewed(root):
    await _offline_run(root)
    return await request_review(root)


# -- R1: authoritative observer assurance ----------------------------------
@pytest.mark.asyncio
async def test_assurance_is_declared_and_complete_through_the_observer(tmp_path):
    root = tmp_path / "run-0000000000aa"
    summary = await _offline_run(root)
    assurance = summary["assurance"]
    assert assurance["policy_declared"] is True
    assert assurance["status"] == "complete"
    assert assurance["effective_inputs"] == "complete"
    assert assurance["terminal_events"] == "complete"
    assert summary["comparison"]["assurance_policy_sha256"] == assurance["policy_sha256"]
    assert assurance["assessment_ids"] == summary["comparison"]["assurance_assessment_ids"]
    # The real observer policy row exists under the observer's identity.
    async with stack(root) as (observer, *_rest):
        rows = await observer.store.list("assurance_policies", "demo-owner", limit=10)
        assert len(rows) == 1
        assert rows[0].data["requirements"]["effective_inputs"] == "required"
        assert rows[0].data["policy_sha256"] == assurance["policy_sha256"]


@pytest.mark.asyncio
async def test_missing_capture_blocks_strict_review(tmp_path):
    root = tmp_path / "run-0000000000ab"
    await _offline_run(root)
    # Remove every retained effective-input observation: the authoritative service now
    # sees expected attempts with no matching capture.
    async with stack(root) as (observer, artifacts, *_rest):
        records = [record for record in await observer.store.list(
            "observation_records", "demo-owner", limit=200)
            if record.data.get("kind") == "input"]
        assert records
        import sqlite3

        connection = sqlite3.connect(f"file:{(root / 'experiment/observer.db').as_posix()}"
                                     "?mode=rw", uri=True, timeout=30)
        try:
            connection.executemany(
                "DELETE FROM observation_records WHERE owner_id=? AND id=?",
                [("demo-owner", record.id) for record in records])
            connection.commit()
        finally:
            connection.close()
    summary = await request_review(root)
    assert summary["phase"] == "blocked"
    assert summary["assurance"]["effective_inputs"] != "complete"
    assert "approval" not in summary
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_corrupt_capture_is_rejected_before_review(tmp_path):
    root = tmp_path / "run-0000000000ac"
    await _offline_run(root)
    # Corrupt one retained capture artifact after the assessment was produced.
    async with stack(root) as (observer, artifacts, *_rest):
        records = [record for record in await observer.store.list(
            "observation_records", "demo-owner", limit=100)
            if record.data.get("kind") == "input"]
        assert records
        reference = ArtifactRef.model_validate(records[0].data["payload"])
        path = artifacts._path("demo-owner", reference.sha256)
    path.write_bytes(b"tampered")
    result = await request_review(root)
    assert result["phase"] == "blocked"
    assert "approval" not in result
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_summary_flag_cannot_bypass_the_service(tmp_path):
    root = tmp_path / "run-0000000000ad"
    summary = await _offline_run(root)
    summary["assurance"]["status"] = "complete"
    summary["assurance"]["effective_inputs"] = "complete"
    summary["assurance"]["terminal_events"] = "complete"
    save_json(root / "summary.json", summary)
    async with stack(root) as (observer, artifacts, *_rest):
        for record in await observer.store.list("observation_records", "demo-owner", limit=100):
            if record.data.get("kind") == "input":
                reference = ArtifactRef.model_validate(record.data["payload"])
                artifacts._path("demo-owner", reference.sha256).unlink()
                break
    result = await request_review(root)
    assert result["phase"] == "blocked"
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_uneven_ingestion_is_not_masked_by_surplus(tmp_path):
    root = tmp_path / "run-0000000000ae"
    await _offline_run(root)
    # Remove every ingested event for one conversation only.
    import sqlite3

    async with stack(root) as (observer, artifacts, *_rest):
        records = await observer.store.list("ingested_events", "demo-owner", limit=1000)
        victim = records[0].data["event"]["conversation_id"]
        removed = [record for record in records
                   if record.data["event"]["conversation_id"] == victim]
        assert removed
    connection = sqlite3.connect(f"file:{(root / 'experiment/observer.db').as_posix()}"
                                 "?mode=rw", uri=True, timeout=30)
    try:
        connection.executemany(
            "DELETE FROM ingested_events WHERE owner_id=? AND id=?",
            [("demo-owner", record.id) for record in removed])
        connection.commit()
    finally:
        connection.close()
    result = await request_review(root)
    assert result["phase"] == "blocked"
    assert result["assurance"]["terminal_events"] != "complete"
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_review_and_dispatch_reverify_evidence(tmp_path):
    root = tmp_path / "run-0000000000af"
    summary = await _reviewed(root)
    assert summary["phase"] == "awaiting_review"
    # Corrupt an evidence artifact bound to the pending action; submission already
    # happened, so a decision must fail closed rather than promote.
    async with stack(root) as (observer, artifacts, *_rest):
        records = [record for record in await observer.store.list(
            "observation_records", "demo-owner", limit=100)
            if record.data.get("kind") == "input"]
        reference = ArtifactRef.model_validate(records[0].data["payload"])
        path = artifacts._path("demo-owner", reference.sha256)
    path.write_bytes(b"tampered")
    with pytest.raises((Conflict, Forbidden, httpx.HTTPStatusError)):
        await decide(root, "approved", simulated=True)
    assert not (root / "deployment.json").exists()


# -- R5: authoritative reconciliation --------------------------------------
@pytest.mark.asyncio
async def test_denied_state_survives_review_retry(tmp_path):
    root = tmp_path / "run-0000000000ba"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    await decide(root, "denied", simulated=False)
    retried = await request_review(root)
    assert retried["phase"] == "denied"
    assert retried["approval"]["state"] == "denied"
    assert retried["approval"]["request_id"] == request_id
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_retry_after_approval_and_lost_receipt(tmp_path):
    root = tmp_path / "run-0000000000bb"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    await decide(root, "approved", simulated=True)
    # The effect is retained; a later reconcile must not dispatch again.
    retried = await request_review(root)
    assert retried["phase"] == "succeeded"
    assert retried["approval"]["request_id"] == request_id
    assert read_json(root / "deployment.json")["physical_effects"] == 1
    calls = retried["model_calls"]
    assert calls == summary["model_calls"]  # zero new inference


@pytest.mark.asyncio
async def test_binding_conflict_and_stable_identity(tmp_path):
    root = tmp_path / "run-0000000000bc"
    summary = await _reviewed(root)
    key = review_submission_key(root.name, 1)
    assert summary["submission_key"] == key
    assert summary["expected_request_id"] == expected_request_id(key)
    state = AppState(tmp_path / "state")
    state.initialize()
    state.create(root.name, "awaiting_review")
    token = state.acquire(root.name, kind="review")
    state.bind_submission(token, root.name, 1, submission_key=key,
                          expected_request_id=expected_request_id(key),
                          binding_sha256="b")
    with pytest.raises(WorkflowConflict):
        state.bind_submission(token, root.name, 1, submission_key=key,
                              expected_request_id=expected_request_id(key),
                              binding_sha256="other")
    state.release(token)
    state.close()


@pytest.mark.asyncio
async def test_human_and_self_test_provenance_are_distinct_and_immutable(tmp_path):
    simulated_root = tmp_path / "run-0000000000bd"
    await _reviewed(simulated_root)
    simulated = await decide(simulated_root, "approved", simulated=True)
    assert simulated["phase"] == "succeeded"
    assert simulated["review_provenance"] == "self_test"
    replay = await decide(simulated_root, "approved", simulated=False)
    assert replay["review_provenance"] == "self_test"
    assert replay["approval"]["state"] == "approved"

    human_root = tmp_path / "run-0000000000be"
    await _reviewed(human_root)
    human = await decide(human_root, "denied", simulated=False)
    assert human["review_provenance"] == "human"
    assert human["approval"]["state"] == "denied"


# -- evidence --------------------------------------------------------------
@pytest.mark.asyncio
async def test_exact_evidence_and_download(tmp_path):
    root = tmp_path / "run-0000000000ca"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    detail = await review_detail(root, request_id)
    assert detail["action"]["request_id"] == request_id
    evidence = detail["action"]["evidence"]
    assert evidence
    text = await read_evidence(root, request_id, evidence[0]["artifact_id"])
    assert text["content_utf8"]
    assert "ca_" not in json.dumps(text)
    body = await download_evidence(root, request_id, evidence[0]["artifact_id"])
    assert len(body) == evidence[0]["byte_size"]
    assert hashlib.sha256(body).hexdigest() == evidence[0]["sha256"]


@pytest.mark.asyncio
async def test_evidence_reader_enforces_owner_and_membership(tmp_path):
    root = tmp_path / "run-0000000000cb"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    detail = await review_detail(root, request_id)
    action = ActionEnvelope.model_validate(detail["action"])
    reference = ArtifactRef.model_validate(detail["action"]["evidence"][0])
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
        host = ArtifactHost(artifacts, root / "deployment.json")
        other = principals["human"].model_copy(update={"owner_id": "someone-else"})
        with pytest.raises(Forbidden):
            await host.read_evidence(other, action, reference, max_bytes=1_000_000)
        unknown = ArtifactRef(artifact_id="artifact:missing", sha256="0" * 64,
                              media_type="application/json", byte_size=1)
        with pytest.raises(Forbidden):
            await host.read_evidence(principals["human"], action, unknown, max_bytes=1_000_000)


# -- R6: profile provisioning ----------------------------------------------
@pytest.mark.asyncio
async def test_prior_profile_is_provisioned_without_changing_decisions(tmp_path):
    root = tmp_path / "run-0000000000cc"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    await decide(root, "approved", simulated=True)
    # Drop the new reviewer identities from a copy, simulating a prior-profile store.
    import shutil
    import sqlite3

    prior = tmp_path / "prior"
    shutil.copytree(root, prior)
    connection = sqlite3.connect(prior / "authorization.db")
    connection.execute("DELETE FROM principals WHERE principal_id IN (?, ?)",
                       (HUMAN_REVIEWER, SELF_TEST_REVIEWER))
    connection.commit()
    connection.close()
    (prior / "authorization-profile.json").unlink(missing_ok=True)
    assert preread_profile(prior)["exists"] is True
    detail = await review_detail(prior, request_id)
    assert detail["receipt"]["state"] == "approved"
    assert (prior / "authorization-profile.json").is_file()
    # The retained effect is unchanged and the decision keeps its provenance.
    assert read_json(prior / "deployment.json")["physical_effects"] == 1


def test_unknown_profile_is_rejected_without_mutation(tmp_path):
    import sqlite3

    root = tmp_path / "foreign"
    root.mkdir()
    connection = sqlite3.connect(root / "authorization.db")
    connection.execute("CREATE TABLE principals (owner_id TEXT, principal_id TEXT)")
    connection.execute("CREATE TABLE actions (owner_id TEXT, canonical TEXT)")
    connection.execute("CREATE TABLE resource_grants (owner_id TEXT)")
    connection.execute("CREATE TABLE reviewer_groups (owner_id TEXT)")
    connection.execute("CREATE TABLE api_credentials (owner_id TEXT)")
    connection.commit()
    connection.close()
    before = (root / "authorization.db").read_bytes()
    with pytest.raises(UnsupportedProfile):
        preread_profile(root)
    assert (root / "authorization.db").read_bytes() == before


# -- R7: credentials -------------------------------------------------------
@pytest.mark.asyncio
async def test_credentials_reuse_and_origin_retirement(tmp_path):
    CREDENTIALS.reset()
    root = tmp_path / "run-0000000000da"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    await review_detail(root, request_id)
    first = CREDENTIALS.stats()
    await review_detail(root, request_id)
    second = CREDENTIALS.stats()
    assert second["issued"] == first["issued"]  # reused across stack opens
    assert second["active"] <= second["capacity"]
    inventory = credential_inventory(root)
    assert inventory["active"] >= 1
    assert "expire" in inventory["policy"]


@pytest.mark.asyncio
async def test_retirement_targets_the_originating_database(tmp_path):
    CREDENTIALS.reset()
    CREDENTIALS.max_entries = 64
    first_root = tmp_path / "run-0000000000db"
    second_root = tmp_path / "run-0000000000dc"
    await _reviewed(first_root)
    await _reviewed(second_root)
    databases = {entry.database for entry in CREDENTIALS._entries.values()}
    assert len(databases) >= 2
    target = sorted(databases)[0]
    await CREDENTIALS.retire_database(target)
    assert not any(entry.database == target for entry in CREDENTIALS._entries.values())
    CREDENTIALS.reset()
    CREDENTIALS.max_entries = 16


@pytest.mark.asyncio
async def test_model_adapters_are_closed(tmp_path):
    ScriptedModel.instances.clear()
    root = tmp_path / "run-0000000000dd"
    await _offline_run(root)
    assert ScriptedModel.instances
    assert all(model.closed for model in ScriptedModel.instances)


@pytest.mark.asyncio
async def test_export_visibility_is_honest(tmp_path):
    root = tmp_path / "run-0000000000de"
    await _reviewed(root)
    status = export_status(root)
    assert status["configured"] is False
    assert status["reason"] == "not_configured"
    assert status["pending"] > 0


# -- state fences ----------------------------------------------------------
def test_live_owner_survives_second_instance(tmp_path):
    a = AppState(tmp_path)
    a.initialize()
    a.create("run-000000000001", "queued")
    token = a.acquire("run-000000000001", kind="review")
    b = AppState(tmp_path)
    assert b.initialize() == []
    assert b.operation_active("run-000000000001")
    with pytest.raises(WorkflowConflict):
        b.acquire("run-000000000001", kind="review")
    a.release(token)
    a.close()
    b.close()


def test_expiry_recovery_invalidates_stale_fence(tmp_path):
    now = [1000.0]
    a = AppState(tmp_path, lease_seconds=10, clock=lambda: now[0])
    a.initialize()
    a.create("run-000000000002", "queued")
    token = a.acquire("run-000000000002", kind="review")
    now[0] += 20
    b = AppState(tmp_path, lease_seconds=10, clock=lambda: now[0])
    assert b.initialize() == ["run-000000000002"]
    with pytest.raises(WorkflowConflict):
        a.transition(token, "awaiting_review")
    a.close()
    b.close()


def test_renewal_keeps_a_long_operation_alive(tmp_path):
    now = [1000.0]
    a = AppState(tmp_path, lease_seconds=10, clock=lambda: now[0])
    a.initialize()
    a.create("run-000000000003", "queued")
    token = a.acquire("run-000000000003", kind="review")
    for _ in range(5):
        now[0] += 8
        assert a.renew(token)
    assert a.operation_active("run-000000000003")
    a.close()


# -- API -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_api_exposes_operation_contract_and_rejects_terminal_retry(tmp_path, monkeypatch):
    gate = asyncio.Event()
    original = PromotionService.submit_for_review

    async def paused(self, context, package):
        await gate.wait()
        return await original(self, context, package)

    monkeypatch.setattr(PromotionService, "submit_for_review", paused)
    app = create_app(tmp_path / "data")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        html = await client.get("/")
        token = re.search(r"const token='([^']+)'", html.text).group(1)
        headers = {"X-Lab-Token": token}
        started = await client.post("/api/runs", headers=headers,
                                    json={"offline": True, "repetitions": 1})
        run_id = started.json()["run_id"]
        deadline = asyncio.get_running_loop().time() + 180
        while True:
            view = (await client.get(f"/api/runs/{run_id}")).json()
            if view["phase"] == "review_submitting" and view["operation_active"]:
                break
            assert asyncio.get_running_loop().time() < deadline, view["phase"]
            await asyncio.sleep(0.1)
        busy = await client.post(f"/api/runs/{run_id}/review", headers=headers, json={})
        assert busy.status_code == 409
        assert view["can_retry_review"] is False
        gate.set()
        while True:
            view = (await client.get(f"/api/runs/{run_id}")).json()
            if view["phase"] == "awaiting_review":
                break
            assert asyncio.get_running_loop().time() < deadline, view["phase"]
            await asyncio.sleep(0.1)
        assert view["operation_active"] is False
        denied = await client.post(f"/api/runs/{run_id}/decision", headers=headers,
                                   json={"decision": "denied"})
        assert denied.status_code == 200
        after = (await client.get(f"/api/runs/{run_id}")).json()
        assert after["phase"] == "denied"
        # A terminal denial is never reopened by a retry.
        retry = await client.post(f"/api/runs/{run_id}/review", headers=headers, json={})
        assert retry.status_code == 409


@pytest.mark.asyncio
async def test_browser_never_receives_authorization_tokens(tmp_path):
    app = create_app(tmp_path / "data")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/")
        assert "ca_" not in page.text and "Bearer" not in page.text
        assert "__LAB_TOKEN__" not in page.text
