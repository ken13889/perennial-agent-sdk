"""Offline acceptance checks; these tests never contact a model endpoint."""
import re

import httpx
import pytest

from local_testing.app import create_app
from local_testing.engine import read_json, run_experiment
from local_testing.review import OWNER, decide, request_review, stack


@pytest.mark.asyncio
async def test_complete_offline_workflow_and_restart(tmp_path):
    root = tmp_path / "run-000000000001"
    result = await run_experiment(root, repetitions=2, offline=True)
    assert result["comparison"]["baseline"]["success_rate"] == 0.5
    assert result["comparison"]["candidate"]["success_rate"] == 1
    assert len(result["trials"]) == 8
    assert len({t["environment_id"] for t in result["trials"]}) == 8
    assert all(t["tool_used"] for t in result["trials"])
    assert result["model_calls"] == 16
    assert (root / "inputs/perennial-agent-sdk.zip").is_file()
    assert "MODEL_API_KEY" in read_json(root / "inputs/binding.json")["credential_reference"]
    result = await request_review(root)
    assert result["state"] == "awaiting_review"
    assert result["approval"]["state"] == "pending"
    assert not (root / "deployment.json").exists()
    # Reopen all stores/clients in separate service instances for every call.
    result = await decide(root, "approved", simulated=True)
    assert result["state"] == "succeeded"
    assert result["approval"]["execution_state"] == "succeeded"
    await decide(root, "approved", simulated=True)
    assert read_json(root / "deployment.json")["physical_effects"] == 1
    with pytest.raises(ValueError):
        await decide(root, "denied")
    async with stack(root) as (observer, artifacts, *_rest):
        captures = await observer.store.list("observation_records", OWNER, limit=200)
        ingested = await observer.store.list("ingested_events", OWNER, limit=1000)
        effective = 0
        for record in captures:
            if record.data.get("kind") != "input":
                continue
            ref = record.data["payload"]
            body = await artifacts.get(OWNER, __import__(
                "perennial_observer.contracts", fromlist=["ArtifactRef"]).ArtifactRef(
                    **{key: ref[key] for key in ("artifact_id", "sha256", "media_type",
                                                 "byte_size")}))
            if __import__("json").loads(body).get("kind") == "perennial.effective_request":
                effective += 1
        assert effective == 16
        assert len(ingested) > 16
        purposes = await observer.store.list("purpose_registry", OWNER, limit=100)
        assert all(r.data["purpose"] == "evaluation_trial" for r in purposes)


@pytest.mark.asyncio
async def test_denial_prevents_publication(tmp_path):
    root = tmp_path / "run-000000000002"
    await run_experiment(root, repetitions=1, offline=True)
    await request_review(root)
    result = await decide(root, "denied", simulated=True)
    assert result["approval"]["state"] == "denied"
    assert not (root / "deployment.json").exists()
    with pytest.raises(ValueError):
        await decide(root, "approved")


@pytest.mark.asyncio
async def test_browser_token_origin_and_path_boundaries(tmp_path):
    app = create_app(tmp_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        html = await client.get("/")
        assert html.status_code == 200 and "__LAB_TOKEN__" not in html.text
        token = re.search(r"const token='([^']+)'", html.text).group(1)
        assert (await client.post("/api/runs", json={"offline": True})).status_code == 403
        headers = {"X-Lab-Token": token, "Origin": "https://untrusted.invalid"}
        assert (await client.post("/api/runs", headers=headers, json={"offline": True})).status_code == 403
        assert (await client.get("/", headers={"Host": "untrusted.invalid"})).status_code == 403
        assert (await client.get("/api/runs/run-nope/traces")).status_code == 404
        assert (await client.post("/api/runs", headers={"X-Lab-Token": token},
                                 json={"repetitions": 99, "offline": True})).status_code == 422
        assert (await client.get("/api/runs")).json() == []
