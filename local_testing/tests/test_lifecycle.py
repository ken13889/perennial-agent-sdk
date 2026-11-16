"""End-to-end lifecycle, evidence, provenance and resource tests for the local app.

All runs use the scripted offline model. Durable boundaries are exercised with barriers
and direct state inspection, never paid inference or fixed sleeps.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

import httpx
import pytest
from continuum_authorization.identity import Principal
from continuum_observer.approvals import PromotionService
from continuum_observer.contracts import ActionEnvelope, ArtifactRef

from local_testing.app import create_app
from local_testing.engine import ScriptedModel, read_json, run_experiment, save_json
from local_testing.review import (
    CREDENTIALS,
    HUMAN_REVIEWER,
    SELF_TEST_REVIEWER,
    ArtifactHost,
    credential_inventory,
    decide,
    download_evidence,
    expected_request_id,
    export_status,
    read_evidence,
    request_review,
    review_detail,
    review_submission_key,
    stack,
)
from local_testing.state import AppState, WorkflowConflict


def _offline_run(root):
    return run_experiment(root, repetitions=1, offline=True)


async def _reviewed(root):
    await _offline_run(root)
    return await request_review(root)


@pytest.mark.asyncio
async def test_capture_failure_blocks_strict_review(tmp_path, monkeypatch):
    from continuum_observer.agents import capture as capture_module

    async def fail(self, context, request):
        raise RuntimeError("simulated capture failure")

    monkeypatch.setattr(capture_module.EffectiveInputCapture, "record", fail)
    root = tmp_path / "run-0000000000aa"
    summary = await _offline_run(root)
    assert summary["assurance"]["status"] == "incomplete"
    summary = await request_review(root)
    assert summary["state"] == "blocked" and summary["phase"] == "blocked"
    assert "approval" not in summary
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_incomplete_assurance_cannot_be_promoted(tmp_path):
    root = tmp_path / "run-0000000000bb"
    summary = await _offline_run(root)
    summary["assurance"]["status"] = "incomplete"
    summary["assurance"]["reasons"] = ["synthetic gap"]
    save_json(root / "summary.json", summary)
    result = await request_review(root)
    assert result["phase"] == "blocked"
    assert "synthetic gap" in result["blocked_reason"]
    assert not (root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_review_retry_reuses_identity_with_zero_inference(tmp_path):
    root = tmp_path / "run-0000000000cc"
    summary = await _reviewed(root)
    assert summary["phase"] == "awaiting_review"
    request_id = summary["approval"]["request_id"]
    calls = summary["model_calls"]
    # Retry/reconcile the exact retained review: same request, no new inference.
    again = await request_review(root)
    assert again["approval"]["request_id"] == request_id
    assert again["submission_key"] == review_submission_key(root.name, 1)
    assert again["model_calls"] == calls
    traces = [read_json(path) for path in (root / "agents").glob("*/trace.json")]
    assert len(traces) == 4 and all(trace["tool_used"] for trace in traces)


@pytest.mark.asyncio
async def test_exact_evidence_and_download(tmp_path):
    root = tmp_path / "run-0000000000dd"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    detail = await review_detail(root, request_id)
    assert detail["action"]["request_id"] == request_id
    assert detail["local_review_url"] == f"/runs/{root.name}/review"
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
    root = tmp_path / "run-0000000000ee"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    detail = await review_detail(root, request_id)
    action = ActionEnvelope.model_validate(detail["action"])
    reference = ArtifactRef.model_validate(detail["action"]["evidence"][0])
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        host = ArtifactHost(artifacts, root / "deployment.json")
        other = Principal(owner_id="someone-else", principal_id="x", role="human",
                          scopes=frozenset({"review"}))
        with pytest.raises(Exception):
            await host.read_evidence(other, action, reference, max_bytes=1_000_000)
        unknown = ArtifactRef(artifact_id="artifact:missing", sha256="0" * 64,
                              media_type="application/json", byte_size=1)
        with pytest.raises(Exception):
            await host.read_evidence(principals["human"], action, unknown, max_bytes=1_000_000)


@pytest.mark.asyncio
async def test_human_and_self_test_provenance_are_distinct_and_immutable(tmp_path):
    simulated_root = tmp_path / "run-0000000000f1"
    await _reviewed(simulated_root)
    simulated = await decide(simulated_root, "approved", simulated=True)
    assert simulated["phase"] == "succeeded"
    assert simulated["review_provenance"] == "self_test"
    # Replaying with the opposite flag neither rewrites provenance nor the decision.
    replay = await decide(simulated_root, "approved", simulated=False)
    assert replay["review_provenance"] == "self_test"
    assert replay["approval"]["state"] == "approved"

    human_root = tmp_path / "run-0000000000f2"
    await _reviewed(human_root)
    human = await decide(human_root, "denied", simulated=False)
    assert human["review_provenance"] == "human"
    assert human["approval"]["state"] == "denied"
    assert not (human_root / "deployment.json").exists()


@pytest.mark.asyncio
async def test_export_visibility_is_honest(tmp_path):
    root = tmp_path / "run-0000000000f3"
    await _reviewed(root)
    status = export_status(root)
    assert status["configured"] is False
    assert status["reason"] == "not_configured"
    assert status["pending"] > 0  # real pending backlog, never marked delivered


@pytest.mark.asyncio
async def test_credentials_are_bounded_and_reused(tmp_path):
    root = tmp_path / "run-0000000000f4"
    summary = await _reviewed(root)
    request_id = summary["approval"]["request_id"]
    await review_detail(root, request_id)
    first = CREDENTIALS.stats()
    await review_detail(root, request_id)
    second = CREDENTIALS.stats()
    assert second["issued"] == first["issued"]  # reused, not re-minted per stack open
    assert second["active"] <= 32
    inventory = credential_inventory(root)
    assert inventory["active"] >= 1
    assert "expire" in inventory["policy"]


@pytest.mark.asyncio
async def test_model_adapters_are_closed(tmp_path):
    ScriptedModel.instances.clear()
    root = tmp_path / "run-0000000000f5"
    await _offline_run(root)
    assert ScriptedModel.instances
    assert all(model.closed for model in ScriptedModel.instances)


def test_review_keys_are_run_qualified():
    one = review_submission_key("run-000000000001", 1)
    two = review_submission_key("run-000000000002", 1)
    assert one != two
    assert expected_request_id(one) != expected_request_id(two)
    assert review_submission_key("run-000000000001", 2) != one


def test_submission_binding_conflict_is_rejected(tmp_path):
    state = AppState(tmp_path)
    state.initialize()
    state.create("run-000000000001", "queued")
    state.bind_submission("run-000000000001", 1, submission_key="k", expected_request_id="r",
                          binding_sha256="a")
    with pytest.raises(WorkflowConflict):
        state.bind_submission("run-000000000001", 1, submission_key="k", expected_request_id="r",
                              binding_sha256="b")
    state.close()


def test_restart_recovers_operation_into_retryable(tmp_path):
    first = AppState(tmp_path)
    first.initialize()
    first.create("run-000000000001", "queued")
    first.claim("run-000000000001", kind="review")
    first.set_phase("run-000000000001", "review_submitting")
    first.close()
    # A new process starts: the abandoned operation becomes an explicit retryable phase.
    second = AppState(tmp_path)
    recovered = second.initialize()
    assert "run-000000000001" in recovered
    assert second.get("run-000000000001")["phase"] == "review_retryable"
    assert second.operation_active("run-000000000001") is False
    second.close()


@pytest.mark.asyncio
async def test_api_exposes_operation_contract_while_submission_is_paused(tmp_path, monkeypatch):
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
        deadline = asyncio.get_running_loop().time() + 120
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
        assert (await client.get(f"/runs/{run_id}/review")).status_code == 200


@pytest.mark.asyncio
async def test_browser_never_receives_authorization_tokens(tmp_path):
    app = create_app(tmp_path / "data")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        page = await client.get("/")
        assert "ca_" not in page.text and "Bearer" not in page.text
        assert "__LAB_TOKEN__" not in page.text
