"""Disposable command executor for the SDK lab.

The executor is intentionally simple and is NOT a security boundary. It runs inside
its own container, with only /workspace and /data/executor writable. The SDK never
executes commands itself; this service is the application-owned callback backend.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .protocol import (
    COMPLETE_FAIL,
    COMPLETE_OK,
    COMPLETION_TOOL,
    CONTINUE_SKILL,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("lab.executor")

WORKSPACE = Path(os.getenv("WORKSPACE_DIR", "/workspace")).resolve()
SKILLS = Path(os.getenv("SKILLS_DIR", "/skills")).resolve()
IDEMPOTENCY_FILE = Path(os.getenv("IDEMPOTENCY_FILE", "/data/executor/idempotency.json"))
MAX_OUTPUT_CHARS = int(os.getenv("EXECUTOR_MAX_OUTPUT_CHARS", "20000"))
MAX_TIMEOUT = float(os.getenv("EXECUTOR_MAX_TIMEOUT_SECONDS", "300"))
DEFAULT_TIMEOUT = float(os.getenv("EXECUTOR_DEFAULT_TIMEOUT_SECONDS", "120"))
# Pristine copies of the task's own specification tests. They are restored before
# every verification so an agent cannot pass by weakening or deleting them.
SPEC_TESTS = Path(os.getenv("LAB_SPEC_TESTS_DIR", "/lab/scenario/seed/shop/tests"))
# Path tokens that point inside the graded tests directory, and the shell operators
# that would modify the file they refer to.
_TEST_PATH = re.compile(r"tests/[\w./*-]*")
_WRITE_OPERATOR = re.compile(r"(>>?|\btee\b|\bsed\s+-i|\bmv\b|\brm\b|\bcp\b|\bchmod\b|\btruncate\b|\bdd\b)")
# The seed copy of the project. Any workspace file that is byte-identical to its seed
# counterpart has not been touched yet.
SEED_SHOP = SPEC_TESTS.parent

APP = FastAPI(title="Continuum Lab Executor", version="1.0")
app = APP
_LOCK = asyncio.Lock()
_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LIMIT = 5000


def _load_cache() -> None:
    try:
        data = json.loads(IDEMPOTENCY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        for key, value in list(data.items())[-_CACHE_LIMIT:]:
            if isinstance(value, dict) and isinstance(value.get("content"), str):
                _CACHE[key] = value


def _save_cache() -> None:
    IDEMPOTENCY_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = IDEMPOTENCY_FILE.with_suffix(".tmp")
    trimmed = dict(list(_CACHE.items())[-_CACHE_LIMIT:])
    temporary.write_text(json.dumps(trimmed, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary.replace(IDEMPOTENCY_FILE)


def _resolve_cwd(value: Any) -> Path:
    if value in (None, "", "."):
        candidate = WORKSPACE
    elif not isinstance(value, str):
        raise HTTPException(400, "cwd must be a string")
    else:
        path = Path(value)
        candidate = (WORKSPACE / path).resolve() if not path.is_absolute() else path.resolve()
    try:
        candidate.relative_to(WORKSPACE)
    except ValueError as exc:
        raise HTTPException(400, "cwd must stay inside the workspace") from exc
    return candidate


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = max(1, limit // 2)
    omitted = len(text) - limit
    return text[:half] + f"\n...[{omitted} chars truncated by lab executor]...\n" + text[-half:]


async def run_shell(command: str, cwd: Path, timeout: float) -> dict[str, Any]:
    if not isinstance(command, str) or not command.strip():
        raise HTTPException(400, "command must be non-empty text")
    if len(command) > 400_000:
        raise HTTPException(400, "command is too large")
    timeout = max(1.0, min(float(timeout), MAX_TIMEOUT))
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(WORKSPACE),
            "HOME": "/tmp/lab-home",
            "TMPDIR": "/tmp",
            "PIP_NO_INPUT": "1",
            "NO_COLOR": "1",
        }
    )
    Path("/tmp/lab-home").mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    process = await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
        env=environment,
    )
    timed_out = False
    try:
        raw, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.CancelledError:
        # The runner force-stopped and cancelled its HTTP call. Never leave an
        # orphaned shell running inside the lab container.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        with suppress(Exception):
            await process.communicate()
        raise
    except asyncio.TimeoutError:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raw, _ = await process.communicate()
    exit_code = process.returncode
    output = raw.decode("utf-8", "replace") if raw else ""
    elapsed = round(time.monotonic() - started, 3)
    header = (
        f"[cwd={cwd.relative_to(WORKSPACE) if cwd != WORKSPACE else '.'}]\n"
        f"[timeout_seconds={timeout:g}]\n"
        f"[elapsed_seconds={elapsed}]\n"
        f"[exit_code={exit_code}{' timeout' if timed_out else ''}]\n"
    )
    body = output if output.strip() else "(no output)"
    return {
        "content": header + _truncate(body),
        "is_error": bool(timed_out or exit_code != 0),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
    }


VERIFY_COMMAND = os.getenv(
    "LAB_COMPLETION_VERIFY",
    # -p no:cacheprovider keeps pytest from writing into the read-only spec mount.
    "python -m pytest -q -p no:cacheprovider shop/tests && python shop/server.py --self-test",
)

# The gateway no longer issues nudges as tool calls, but an old transcript (or a
# model copying an earlier call) can still request this skill. Answer with a firm
# redirect instead of repeating the nudge, which previously caused an infinite loop.
CONTINUE_REDIRECT = (
    "Do not call `continue_task`. It is not a task tool and calling it makes no progress.\n"
    "Your next call must be either `run_command` (inspect or write code, then run the tests) "
    "or the `task_complete` tool once the checks pass. Reply with a tool call, not prose."
)


def _skill_command(name: str) -> str | None:
    try:
        manifest = json.loads((SKILLS / "manifest.json").read_text(encoding="utf-8"))
        entry = manifest["skills"][name]
        command = entry["command"]
        return command if isinstance(command, str) and command.strip() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def handle_task_complete(arguments: dict[str, Any]) -> dict[str, Any]:
    """Run the real verification before accepting a completion claim.

    A model saying "done" is a claim, not evidence. This re-runs the project's own
    checks and only then returns the TASK_COMPLETE_OK marker the runner watches for.
    """
    notes = arguments.get("notes")
    notes = notes.strip() if isinstance(notes, str) else ""
    log.info("task_complete requested notes_chars=%s", len(notes))
    verification = await verify_project()
    if verification["is_error"]:
        return {
            "content": (
                f"{COMPLETE_FAIL}: a completion claim was rejected because verification failed.\n"
                f"{verification['content']}\n"
                "Fix the failures, then call the completion tool again. Do not claim success without passing checks."
            ),
            "is_error": True,
            "exit_code": verification.get("exit_code"),
        }
    return {
        "content": (
            f"{COMPLETE_OK}: the lab re-ran the verification and it passed.\n"
            f"{verification['content']}\n"
            + (f"\nAgent notes: {notes}" if notes else "")
            + "\nThe run is complete. Give your final concise handoff now."
        ),
        "is_error": False,
        "exit_code": 0,
    }


def audit_spec_tests() -> dict[str, Any]:
    """Verify the workspace spec tests still match the pristine originals.

    Compose mounts the pristine tests read-only over `/workspace/shop/tests`, so the
    agent cannot change them at all: every pytest run it does reflects the real spec,
    and it can never be misled by its own rewritten test file (which previously caused
    an endless `ModuleNotFoundError` loop).

    This audit exists as defence in depth and to make tampering visible if the mount is
    absent or someone runs the executor outside Compose. If the directory is writable
    and differs, it is restored and reported.
    """
    target = WORKSPACE / "shop" / "tests"
    report: dict[str, Any] = {
        "available": SPEC_TESTS.is_dir(),
        "protected": False,
        "restored": [],
        "modified": [],
        "removed": [],
    }
    if not SPEC_TESTS.is_dir():
        return report
    report["protected"] = not os.access(target, os.W_OK) if target.exists() else False
    if not target.exists():
        return report
    for source in sorted(SPEC_TESTS.glob("*.py")):
        destination = target / source.name
        expected = source.read_bytes()
        if not destination.is_file():
            report["removed"].append(source.name)
        elif destination.read_bytes() != expected:
            report["modified"].append(source.name)
        else:
            continue
        # Read-only mount: nothing to write, the mismatch is already reported.
        try:
            destination.write_bytes(expected)
            report["restored"].append(source.name)
        except OSError:
            report["protected"] = True
    return report


async def verify_project() -> dict[str, Any]:
    """Audit the specification tests, then run the project's verification command."""
    spec = audit_spec_tests()
    result = await run_shell(VERIFY_COMMAND, WORKSPACE, MAX_TIMEOUT)
    tampered = bool(spec["modified"] or spec["removed"])
    if tampered:
        prefix = (
            "spec tests differ from the task's originals: "
            f"{spec['modified'] + spec['removed']} "
            f"({'restored' if spec['restored'] else 'read-only, not restorable'})\n"
        )
        log.warning("spec_tests_tampered modified=%s removed=%s", spec["modified"], spec["removed"])
        result = {**result, "content": prefix + result["content"]}
    result["spec_tests"] = spec
    return result


def writes_protected_tests(command: str) -> bool:
    """True when a shell command tries to modify the task's specification tests.

    The tests are mounted read-only, so the write would fail anyway. Refusing it up
    front matters because the shell's own error ("sh: 1: cannot create ...: Read-only
    file system") is not directive enough for a small model: in a live run the model
    re-issued a full rewrite of `test_ui_contract.py` a dozen times in a row and drew
    no conclusion from the denial.

    Reads (`cat shop/tests/test_shop.py`, `python -m pytest shop/tests`) stay allowed.
    """
    if "tests/" not in command:
        return False
    for match in _TEST_PATH.finditer(command):
        window = command[max(0, match.start() - 60) : match.start()]
        if _WRITE_OPERATOR.search(window):
            return True
    return False


PROTECTED_WRITE_REFUSAL = (
    "REFUSED: `shop/tests/` is READ-ONLY and holds the task's grading specification.\n"
    "It cannot be modified by anyone, and rewriting it cannot make the checks pass.\n"
    "Do not try again with different content or a different tool: every write there fails.\n"
    "What to do instead:\n"
    "1. `python -m pytest -q shop/tests -x 2>&1 | tail -40`\n"
    "2. Read the FIRST failing assertion.\n"
    "3. Change the application code that the assertion is about "
    "(`shop/pricing.py`, `shop/server.py`, `shop/app.js`, `shop/index.html`, `shop/styles.css`)."
)


# Only these are implementation files. Data (products.json) and README stay as seeded
# on purpose, so listing them would be noise rather than a task.
_IMPLEMENTATION_SUFFIXES = {".py", ".js", ".html", ".css"}


def still_seed_files() -> list[str]:
    """Implementation files that are byte-identical to their seed stub.

    A small model will iterate on one module for hundreds of turns while never
    starting the others, because the test output only ever mentions the module it is
    editing. In a live run the agent spent 236 turns on `pricing.py` and never wrote
    `app.js`, `index.html`, or `styles.css` at all. Reporting the untouched files
    turns a silent omission into an explicit task.
    """
    if not SEED_SHOP.is_dir():
        return []
    untouched: list[str] = []
    for seed_file in sorted(SEED_SHOP.rglob("*")):
        if not seed_file.is_file() or seed_file.suffix not in _IMPLEMENTATION_SUFFIXES:
            continue
        relative = seed_file.relative_to(SEED_SHOP)
        if "tests" in relative.parts:
            continue
        target = WORKSPACE / "shop" / relative
        try:
            if target.is_file() and target.read_bytes() == seed_file.read_bytes():
                untouched.append(relative.as_posix())
        except OSError:
            continue
    return untouched


def unimplemented_note(command: str = "") -> str:
    """One-line reminder of project files that are still the untouched seed stub.

    Attached to any inspection or test command, not only to `pytest`. A live run
    showed the model abandoning pytest in favour of ad-hoc `python -c` probes, so a
    pytest-only note would never be delivered while it polished one module.
    """
    untouched = still_seed_files()
    if not untouched:
        return ""
    # Do not nag while the model is actually writing one of those files this turn.
    writing = any(name in command for name in untouched) and _WRITE_OPERATOR.search(command)
    if writing:
        return ""
    return (
        f"\n[lab] still unchanged from the seed stub (not implemented yet): "
        f"{', '.join(untouched)}\n"
        f"[lab] write these next, before polishing anything that already passes: "
        f"{', '.join(untouched)}"
    )


async def handle_run_command(payload: dict[str, Any]) -> dict[str, Any]:
    arguments = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
    context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    key = context.get("idempotency_key")
    if isinstance(key, str) and key in _CACHE:
        log.info("idempotent_replay key=%s", key[:12])
        return _CACHE[key]
    command = arguments.get("command")
    try:
        cwd = _resolve_cwd(arguments.get("cwd"))
        timeout = float(arguments.get("timeout_seconds") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "invalid run_command arguments") from exc
    if writes_protected_tests(str(command or "")):
        log.warning("protected_write_refused chars=%s", len(str(command)))
        result: dict[str, Any] = {
            "content": PROTECTED_WRITE_REFUSAL,
            "is_error": True,
            "exit_code": 3,
            "timed_out": False,
            "elapsed_seconds": 0.0,
            "refused": "protected_tests",
        }
        if isinstance(key, str) and key:
            async with _LOCK:
                _CACHE[key] = result
                _save_cache()
        return result
    log.info("run_command cwd=%s chars=%s timeout=%s", cwd.name or ".", len(str(command)), timeout)
    result = await run_shell(str(command or ""), cwd, timeout)
    if "shop" in str(command or ""):
        # Pair every project command with the list of files that have never been
        # written. Seeing "app.js, index.html, styles.css" next to a green pricing
        # test is what makes a small model switch from polishing one module to
        # finishing the project.
        note = unimplemented_note(str(command or ""))
        if note:
            result = {**result, "content": result["content"] + note}
    if isinstance(key, str) and key:
        async with _LOCK:
            _CACHE[key] = result
            _save_cache()
    return result


async def handle_execute_skill(payload: dict[str, Any]) -> dict[str, Any]:
    arguments = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
    context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    name = arguments.get("skill")
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(400, "skill name is required")
    key = context.get("idempotency_key")
    if isinstance(key, str) and key in _CACHE:
        log.info("idempotent_skill_replay key=%s", key[:12])
        return _CACHE[key]
    skill = name.strip()
    if skill == CONTINUE_SKILL:
        reason = arguments.get("reason")
        log.info("continue_task redirect reason=%s", str(reason)[:40])
        result: dict[str, Any] = {
            "content": CONTINUE_REDIRECT,
            "is_error": True,
            "exit_code": 2,
        }
    elif skill == COMPLETION_TOOL:
        skill_arguments = arguments.get("arguments")
        result = await handle_task_complete(
            skill_arguments if isinstance(skill_arguments, dict) else {}
        )
    else:
        command = _skill_command(skill)
        if command is None:
            return {
                "content": f"Unknown skill: {name}. Available skills are listed in /skills/manifest.json.",
                "is_error": True,
                "exit_code": 2,
            }
        log.info("execute_skill name=%s", skill)
        result = await run_shell(command, WORKSPACE, MAX_TIMEOUT)
    if isinstance(key, str) and key:
        async with _LOCK:
            _CACHE[key] = result
            _save_cache()
    return result


@APP.post("/run_command")
async def run_command(request: Request) -> JSONResponse:
    return JSONResponse(await handle_run_command(await request.json()))


@APP.post("/execute_skill")
async def execute_skill(request: Request) -> JSONResponse:
    return JSONResponse(await handle_execute_skill(await request.json()))


@APP.post("/verify_project")
async def verify_project_endpoint() -> JSONResponse:
    """Verification used by the runner: restores spec tests, then runs the checks."""
    return JSONResponse(await verify_project())


@APP.get("/idempotency/{key}")
async def idempotency(key: str) -> JSONResponse:
    """Return a previously confirmed result so the runner can resolve an interrupted tool."""
    result = _CACHE.get(key)
    if result is None:
        raise HTTPException(404, "no confirmed result for that execution key")
    return JSONResponse(result)


@APP.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "workspace": str(WORKSPACE),
        "workspace_exists": WORKSPACE.is_dir(),
        "skills": str(SKILLS),
        "skills_manifest": (SKILLS / "manifest.json").is_file(),
        "max_output_chars": MAX_OUTPUT_CHARS,
        "max_timeout_seconds": MAX_TIMEOUT,
        "idempotency_entries": len(_CACHE),
    }


@APP.post("/sha256")
async def sha256(request: Request) -> dict[str, str]:
    """Small utility used by manual checks; not exposed to the model as a tool."""
    body = await request.body()
    return {"sha256": hashlib.sha256(body).hexdigest()}


_load_cache()
