"""Run from the SDK root with local_testing/.venv/Scripts/python -m local_testing.

Commands:
* ``serve``          start the loopback UI and API
* ``run``            run one offline/live experiment and submit its review
* ``review-retry``   retry/reconcile the exact retained review of an existing run
"""
import argparse
import asyncio
import json
import logging

from .engine import DATA, HERE, read_json, run_experiment
from .review import decide, request_review, revoke_process_credentials
from .state import AppState

LOG_DIR = HERE / "log"


def _configure_logging() -> None:
    """Write application logs under local_testing/log so run output stays in one place."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    if any(isinstance(handler, logging.FileHandler)
           and getattr(handler, "baseFilename", None) == str(LOG_DIR / "local_testing.log")
           for handler in root.handlers):
        return
    handler = logging.FileHandler(LOG_DIR / "local_testing.log", encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root.addHandler(handler)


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
    import secrets

    state = AppState(DATA)
    state.initialize()
    run_id = args.run_id or ("run-" + secrets.token_hex(6))
    root = DATA / run_id
    state.create(run_id, "queued")
    token = state.acquire(run_id, kind="evaluate")
    try:
        state.transition(token, "evaluating")
        await run_experiment(root, repetitions=args.repetitions, offline=args.offline)
        state.transition(token, "finalizing_observation")
        summary = await request_review(root, state=state, token=token)
        if args.simulate_review and summary.get("approval"):
            summary = await decide(root, "approved", simulated=True, state=state, token=token)
        print(json.dumps(_report(summary, str(root)), indent=2))
        if args.simulate_review and summary["state"] != "succeeded":
            raise SystemExit("Self-test did not reach a successful approved local effect")
    finally:
        summary = read_json(root / "summary.json") if (root / "summary.json").exists() else {}
        try:
            state.release(token, phase=str(summary.get("phase") or "failed"),
                          review_error=summary.get("review_error"))
        except Exception:
            pass
        await revoke_process_credentials(DATA)
        state.close()


async def review_retry(args):
    root = DATA / args.run_id
    if not (root / "summary.json").is_file():
        raise SystemExit(f"Unknown retained run: {args.run_id}")
    state = AppState(DATA)
    state.initialize()
    token = state.acquire(args.run_id, kind="review")
    try:
        state.transition(token, "review_submitting")
        summary = await request_review(root, state=state, token=token,
                                       generation=args.generation,
                                       allow_new_generation=args.new_generation)
        print(json.dumps(_report(summary), indent=2))
    finally:
        summary = read_json(root / "summary.json")
        try:
            state.release(token, phase=str(summary.get("phase") or "review_retryable"),
                          review_error=summary.get("review_error"))
        except Exception:
            pass
        await revoke_process_credentials(DATA)
        state.close()


def main():
    _configure_logging()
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
