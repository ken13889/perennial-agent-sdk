"""Run from the SDK root with local_testing/.venv/Scripts/python -m local_testing.

Commands:
* ``serve``          start the loopback UI and API
* ``run``            run one offline/live experiment and submit its review
* ``review-retry``   retry/reconcile the exact retained review of an existing run
"""
import argparse
import asyncio
import json

from .engine import DATA, read_json, run_experiment
from .review import decide, request_review, revoke_process_credentials
from .state import AppState


def _report(summary: dict, directory: str | None = None) -> dict:
    comparison = summary.get("comparison") or {}
    assurance = summary.get("assurance") or {}
    payload = {
        "run_id": summary["run_id"], "state": summary.get("state"),
        "phase": summary.get("phase"), "operation_active": False,
        "can_retry_review": summary.get("phase") == "review_retryable",
        "mode": summary.get("mode"), "model": summary.get("model"),
        "trials": len(summary.get("trials") or []),
        "model_calls": summary.get("model_calls"),
        "baseline_success_rate": (comparison.get("baseline") or {}).get("success_rate"),
        "candidate_success_rate": (comparison.get("candidate") or {}).get("success_rate"),
        "eligible": comparison.get("eligible"),
        "assurance": assurance.get("status"),
        "review_error": summary.get("review_error") or summary.get("blocked_reason"),
    }
    if directory:
        payload["directory"] = directory
    return payload


async def run(args):
    state = AppState(DATA)
    state.initialize()
    prefix = args.run_id or None
    if prefix is None:
        import secrets
        prefix = "run-" + secrets.token_hex(6)
    root = DATA / prefix
    state.create(prefix, "queued")
    owner = state.claim(prefix, kind="evaluate")
    try:
        state.set_phase(prefix, "evaluating")
        summary = await run_experiment(root, repetitions=args.repetitions, offline=args.offline)
        state.set_phase(prefix, "finalizing_observation")
        summary = await request_review(root, state=state)
        if args.simulate_review and summary.get("approval"):
            summary = await decide(root, "approved", simulated=True, state=state)
        print(json.dumps(_report(summary, str(root)), indent=2))
        if args.simulate_review and summary["state"] != "succeeded":
            raise SystemExit("Self-test did not reach a successful approved local effect")
    finally:
        summary = read_json(root / "summary.json") if (root / "summary.json").exists() else {}
        state.release(prefix, owner, phase=str(summary.get("phase") or "failed"),
                      review_error=summary.get("review_error"))
        await revoke_process_credentials(DATA)
        state.close()


async def review_retry(args):
    root = DATA / args.run_id
    if not (root / "summary.json").is_file():
        raise SystemExit(f"Unknown retained run: {args.run_id}")
    state = AppState(DATA)
    state.initialize()
    owner = state.claim(args.run_id, kind="review")
    try:
        state.set_phase(args.run_id, "review_submitting")
        summary = await request_review(root, state=state, generation=args.generation,
                                       allow_new_generation=args.new_generation)
        print(json.dumps(_report(summary), indent=2))
    finally:
        summary = read_json(root / "summary.json")
        state.release(args.run_id, owner, phase=str(summary.get("phase") or "review_retryable"),
                      review_error=summary.get("review_error"))
        await revoke_process_credentials(DATA)
        state.close()


def main():
    parser = argparse.ArgumentParser(description="Local SDK + observer + authorization integration app")
    parser.add_argument("command", choices=["serve", "run", "review-retry"], nargs="?", default="serve")
    parser.add_argument("--offline", action="store_true", help="Explicit scripted model; never contacts a provider")
    parser.add_argument("--repetitions", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--simulate-review", action="store_true",
                        help="Approve ONLY this disposable local test effect")
    parser.add_argument("--run-id", help="Retained run identity for run/review-retry")
    parser.add_argument("--generation", type=int, help="Explicit review generation to retry")
    parser.add_argument("--new-generation", action="store_true",
                        help="Create an explicit new review generation after changed evidence")
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn

        from .app import create_app
        uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")
    elif args.command == "run":
        asyncio.run(run(args))
    else:
        if not args.run_id:
            parser.error("review-retry requires --run-id")
        asyncio.run(review_retry(args))


if __name__ == "__main__":
    main()
