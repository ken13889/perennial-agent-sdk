"""Run from the SDK root with local_testing/.venv/Scripts/python -m local_testing."""
import argparse
import asyncio
import json
import secrets

from .engine import DATA, run_experiment
from .review import decide, request_review


async def run(args):
    root = DATA / ("run-" + secrets.token_hex(6))
    summary = await run_experiment(root, repetitions=args.repetitions, offline=args.offline)
    summary = await request_review(root)
    if args.simulate_review and summary.get("approval"):
        summary = await decide(root, "approved", simulated=True)
    comparison = summary.get("comparison", {})
    print(json.dumps({"run_id": root.name, "state": summary["state"], "mode": summary["mode"],
                      "model": summary["model"], "trials": len(summary["trials"]),
                      "model_calls": summary.get("model_calls"),
                      "baseline_success_rate": comparison.get("baseline", {}).get("success_rate"),
                      "candidate_success_rate": comparison.get("candidate", {}).get("success_rate"),
                      "eligible": comparison.get("eligible"), "directory": str(root)}, indent=2))
    if args.simulate_review and summary["state"] != "succeeded":
        raise SystemExit("Self-test did not reach a successful approved local effect")


def main():
    parser = argparse.ArgumentParser(description="Local SDK + observer + authorization integration app")
    parser.add_argument("command", choices=["serve", "run"], nargs="?", default="serve")
    parser.add_argument("--offline", action="store_true", help="Explicit scripted model; never contacts a provider")
    parser.add_argument("--repetitions", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--simulate-review", action="store_true", help="Approve ONLY this disposable local test effect")
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn

        from .app import create_app
        uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")
    else:
        asyncio.run(run(args))


if __name__ == "__main__":
    main()
