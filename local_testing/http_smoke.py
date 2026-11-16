"""Exercise the running app over real HTTP; defaults to the offline model."""
import argparse
import asyncio
import json
import re
import time

import httpx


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
            if summary["state"] != "running":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("The app is still running; inspect it without submitting duplicate work")
            await asyncio.sleep(1)
        assert summary["state"] == "awaiting_review", summary.get("error", summary["state"])
        assert summary["comparison"]["eligible"]
        if simulate_review:
            response = await client.post(f"/api/runs/{run_id}/decision", headers=headers,
                                         json={"decision": "approved", "simulated": True})
            response.raise_for_status()
            summary = response.json()
            assert summary["state"] == "succeeded"
        traces = (await client.get(f"/api/runs/{run_id}/traces")).json()
        assert len(traces) == 8 and all(t["tool_used"] for t in traces)
        print(json.dumps({"run_id": run_id, "state": summary["state"], "mode": summary["mode"],
                          "model": summary["model"], "trials": len(traces), "model_calls": summary["model_calls"],
                          "baseline_success_rate": summary["comparison"]["baseline"]["success_rate"],
                          "candidate_success_rate": summary["comparison"]["candidate"]["success_rate"]}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--simulate-review", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.live, args.simulate_review))
