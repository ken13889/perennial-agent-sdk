"""Exercise the running app over real HTTP; defaults to the offline model.

Polling uses the durable operation contract (``operation_active`` and ``phase``), never
``state != running``. A paused finalization is not a failure and is polled through.
"""
import argparse
import asyncio
import json
import re
import time

import httpx

TERMINAL = {"not_eligible", "blocked", "failed", "denied", "succeeded", "effect_uncertain",
            "cancelled", "expired"}
RETRYABLE = {"review_retryable", "interrupted"}


async def main(live=False, simulate_review=False):
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8768", timeout=30) as client:
        page = await client.get("/")
        page.raise_for_status()
        token = re.search(r"const token='([^']+)'", page.text).group(1)
        headers = {"X-Lab-Token": token}
        response = await client.post("/api/runs", headers=headers,
                                     json={"offline": not live, "repetitions": 2})
        response.raise_for_status()
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 600
        while True:
            response = await client.get("/api/runs/" + run_id)
            response.raise_for_status()
            summary = response.json()
            if summary["phase"] in TERMINAL or summary["phase"] == "awaiting_review":
                break
            if summary["phase"] in RETRYABLE and not summary["operation_active"]:
                await client.post(f"/api/runs/{run_id}/review", headers=headers, json={})
            if time.monotonic() >= deadline:
                raise TimeoutError("The app is still running; inspect it without submitting duplicate work")
            await asyncio.sleep(1)
        assert summary["phase"] == "awaiting_review", summary.get("review_error", summary["phase"])
        assert summary["comparison"]["eligible"]
        assert summary["assurance"]["status"] == "complete"
        review = (await client.get(f"/api/runs/{run_id}/review")).json()
        assert review["action"]["request_id"] == summary["approval"]["request_id"]
        evidence = review["action"]["evidence"]
        text = await client.get(f"/api/runs/{run_id}/review/evidence/{evidence[0]['artifact_id']}")
        assert text.status_code == 200 and text.json()["content_utf8"]
        download = await client.get(f"/api/runs/{run_id}/review/download/{evidence[0]['artifact_id']}")
        assert download.status_code == 200 and len(download.content) == evidence[0]["byte_size"]
        deep = await client.get(f"/runs/{run_id}/review")
        assert deep.status_code == 200 and "Local review deep link" in deep.text
        if simulate_review:
            response = await client.post(f"/api/runs/{run_id}/decision", headers=headers,
                                         json={"decision": "approved", "simulated": True})
            response.raise_for_status()
            summary = response.json()
            assert summary["phase"] == "succeeded"
            assert summary["review_provenance"] == "self_test"
        traces = (await client.get(f"/api/runs/{run_id}/traces")).json()
        assert len(traces) == 8 and all(t["tool_used"] for t in traces)
        assert all(t["publication"]["drained"] for t in traces)
        print(json.dumps({"run_id": run_id, "phase": summary["phase"], "mode": summary["mode"],
                          "model": summary["model"], "trials": len(traces),
                          "model_calls": summary["model_calls"],
                          "assurance": summary["assurance"]["status"],
                          "review_provenance": summary.get("review_provenance"),
                          "baseline_success_rate": summary["comparison"]["baseline"]["success_rate"],
                          "candidate_success_rate": summary["comparison"]["candidate"]["success_rate"]},
                         indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--simulate-review", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.live, args.simulate_review))
