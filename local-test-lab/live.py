#!/usr/bin/env python3
"""Live lab orchestrator for the real MiniCPM5-2B model.

Starts (or reuses) the local llama.cpp server, brings up the Compose stack in
`guided`/`local` mode against that real model, verifies the gateway can reach it,
opens the dashboard, and optionally streams logs to this console.

This is local test tooling. It is not part of the importable SDK.

Examples:
    python live.py
    python live.py local
    python live.py guided --restart
    python live.py up --port 8080 --no-follow
    python live.py down
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

LAB = Path(__file__).resolve().parent
LAUNCH = LAB / "launch.py"
COMPOSE_FILE = LAB / "compose.yaml"
ENV_FILE = LAB / ".env.generated"
ROOT_ENV = LAB.parent / ".env"
# Only the keys this lab actually consumes from the repository .env. Importing the
# whole file would let values like EMBEDDING_MODEL/EMBEDDING_DIMENSIONS override the
# lab's own Compose defaults, because the shell environment outranks --env-file during
# interpolation. That silently pointed the gateway at a placeholder embedding model.
ROOT_ENV_KEYS = (
    "MODEL_BASE_URL",
    "MODEL_NAME",
    "MODEL_API_KEY",
    "MODEL_UPSTREAM_API_KEY",
)
_IMPORTED_FROM_ROOT: set[str] = set()


def load_root_env() -> None:
    """Import hosted-chat-model credentials from the repository `.env`.

    The lab keeps its own knobs in `.env.generated`, which is what Compose reads.
    Provider credentials belong in the repository `.env`; only the chat-model keys are
    imported here (existing values win) and then removed again before any subprocess
    runs, so they cannot leak into Compose interpolation.
    """
    if not ROOT_ENV.is_file():
        return
    try:
        lines = ROOT_ENV.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key in ROOT_ENV_KEYS and value and key not in os.environ:
            os.environ[key] = value
            _IMPORTED_FROM_ROOT.add(key)


def drop_root_env() -> None:
    """Remove the imported keys so child processes see only lab-owned values."""
    for key in _IMPORTED_FROM_ROOT:
        os.environ.pop(key, None)
    _IMPORTED_FROM_ROOT.clear()

LLAMA_SERVER = Path(os.getenv("LAB_LLAMA_SERVER", r"C:\LocalAI\llama.cpp\llama-server.exe"))
MODEL_DIR = Path(os.getenv("LAB_MODEL_DIR", r"C:\LocalAI\models\MiniCPM5-2B-GGUF"))
MODEL_FILE = MODEL_DIR / os.getenv("LAB_MODEL_FILE", "MiniCPM5-2B-Q4_K_M.gguf")
MODEL_REPO = os.getenv("LAB_MODEL_REPO", "openbmb/MiniCPM5-2B-GGUF")
LOG_DIR = Path(os.getenv("LAB_MODEL_LOG_DIR", r"C:\LocalAI\logs"))
MODEL_LOG = LOG_DIR / "lab-minicpm5-2b.log"
MODEL_ALIAS = os.getenv("LAB_MODEL_ALIAS", "minicpm5-2b-local")
MODEL_HOST = os.getenv("LAB_MODEL_HOST", "127.0.0.1")
MODEL_CTX = int(os.getenv("LAB_MODEL_CTX", "131072"))
MODEL_REASONING_BUDGET = int(os.getenv("LAB_MODEL_REASONING_BUDGET", "8192"))
WILDCARD = {"0.0.0.0", "::", "[::]"}

# Embedding model: a second GPU-resident llama-server. MiniLM-L6-v2 is a BERT model
# with 384-dim mean-pooled output and only 512 position embeddings.
EMBED_FILE = Path(
    os.getenv(
        "LAB_EMBED_MODEL_FILE",
        r"C:\LocalAI\models\all-minilm-l6-v2\all-MiniLM-L6-v2-f16.gguf",
    )
)
EMBED_ALIAS = os.getenv("LAB_EMBED_ALIAS", "all-minilm-l6-v2")
EMBED_LOG = LOG_DIR / "lab-all-minilm-l6-v2.log"
EMBED_CTX = int(os.getenv("LAB_EMBED_CTX", "512"))
EMBED_DIMENSIONS = int(os.getenv("LAB_EMBED_DIMENSIONS", "384"))


def say(message: str = "") -> None:
    print(message, flush=True)


def banner(text: str) -> None:
    say()
    say("=" * 68)
    say(f" {text}")
    say("=" * 68)


# --------------------------------------------------------------------------- #
# process / port probing
# --------------------------------------------------------------------------- #
def listeners_on(port: int) -> list[tuple[str, int]]:
    """Return (bind address, pid) pairs listening on the port."""
    if os.name == "nt":
        script = (
            "Get-NetTCPConnection -LocalPort " + str(port) + " -State Listen "
            "-ErrorAction SilentlyContinue | ForEach-Object { "
            "\"$($_.LocalAddress)|$($_.OwningProcess)\" }"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=25,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        pairs: list[tuple[str, int]] = []
        for line in completed.stdout.splitlines():
            line = line.strip()
            if "|" not in line:
                continue
            address, _, pid_text = line.partition("|")
            pairs.append((address.strip(), int(pid_text) if pid_text.strip().isdigit() else 0))
        return pairs

    # Best-effort POSIX fallback; the lab is Windows-first.
    for command in (["ss", "-ltnp"], ["netstat", "-ltn"]):
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if completed.returncode != 0:
            continue
        found: list[tuple[str, int]] = []
        for line in completed.stdout.splitlines():
            if f":{port} " not in line and not line.rstrip().endswith(f":{port}"):
                continue
            parts = line.split()
            address = parts[3].rsplit(":", 1)[0] if len(parts) > 3 else ""
            pid = 0
            if "pid=" in line:
                fragment = line.split("pid=", 1)[1].split(",", 1)[0]
                pid = int(fragment) if fragment.isdigit() else 0
            found.append((address.strip("[]"), pid))
        if found:
            return found
    return []


def is_llama_process(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        script = (
            "Get-Process -Id " + str(pid) + " -ErrorAction SilentlyContinue"
            " | Select-Object -ExpandProperty ProcessName"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return completed.stdout.strip().lower().startswith("llama")
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip().lower().startswith("llama")
    except OSError:
        return False


def http_json(url: str, timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if not 200 <= response.status < 300:
                return None
            payload = response.read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    try:
        value = json.loads(payload or b"{}")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def health_ok(port: int) -> bool:
    data = http_json(f"http://127.0.0.1:{port}/health", timeout=3)
    return bool(data and data.get("status") == "ok")


def models_ok(port: int) -> bool:
    data = http_json(f"http://127.0.0.1:{port}/v1/models", timeout=3)
    return bool(data and isinstance(data.get("data"), list))


def wait_for_health(port: int, timeout: float, label: str = "model") -> bool:
    deadline = time.monotonic() + timeout
    last_note = 0.0
    while time.monotonic() < deadline:
        if health_ok(port) and models_ok(port):
            return True
        now = time.monotonic()
        if now - last_note >= 10:
            last_note = now
            say(f"  waiting for {label} on 127.0.0.1:{port} (loading weights / KV cache) ...")
        time.sleep(2)
    return False


def image_exists(image: str) -> bool:
    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def container_reachable(port: int, timeout: float = 30) -> bool | None:
    """Can a container reach the host model on this port?

    Returns True/False when the probe ran, or None when Docker could not run it.
    Docker Desktop on WSL2 may map host.docker.internal onto the host loopback, in
    which case a 127.0.0.1-bound llama-server is perfectly reachable.
    """
    image = "continuum-agent-lab:local"
    if not image_exists(image):
        image = "python:3.13-slim"
        if not image_exists(image):
            return None
    script = (
        "import urllib.request;"
        f"urllib.request.urlopen('http://host.docker.internal:{port}/v1/models',timeout=6);"
        "print('reachable')"
    )
    try:
        completed = subprocess.run(
            [
                "docker", "run", "--rm",
                "--add-host", "host.docker.internal:host-gateway",
                image, "python", "-c", script,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode == 0 and "reachable" in completed.stdout:
        return True
    return False


def stop_pid(pid: int) -> None:
    if pid <= 0:
        return
    say(f"  stopping llama-server PID {pid} ...")
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True)
    else:
        subprocess.run(["kill", "-9", str(pid)], capture_output=True, text=True)


def port_released(port: int, timeout: float = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not listeners_on(port):
            return True
        time.sleep(1)
    return not listeners_on(port)


# --------------------------------------------------------------------------- #
# model lifecycle
# --------------------------------------------------------------------------- #
def ensure_model_file() -> bool:
    if MODEL_FILE.is_file():
        return True
    say(f"Model file is missing: {MODEL_FILE}")
    if not MODEL_REPO:
        return False
    say(f"Downloading {MODEL_FILE.name} from {MODEL_REPO} ...")
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    try:
        completed = subprocess.run(
            ["hf", "download", MODEL_REPO, MODEL_FILE.name, "--local-dir", str(MODEL_DIR)],
            text=True,
        )
    except OSError:
        say("ERROR: the Hugging Face CLI (hf) is not available on PATH.")
        return False
    return completed.returncode == 0 and MODEL_FILE.is_file()


def start_model(port: int, host: str | None = None) -> subprocess.Popen | None:
    bind = host or MODEL_HOST
    if not LLAMA_SERVER.is_file():
        say(f"ERROR: llama-server.exe was not found: {LLAMA_SERVER}")
        return None
    if not ensure_model_file():
        return None
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    arguments = [
        str(LLAMA_SERVER),
        "--model", str(MODEL_FILE),
        "--alias", MODEL_ALIAS,
        "--host", bind,
        "--port", str(port),
        "--gpu-layers", "99",
        "--kv-offload",
        "--ctx-size", str(MODEL_CTX),
        "--reasoning-budget", str(MODEL_REASONING_BUDGET),
        "--parallel", "1",
        "--flash-attn", "on",
        "--cache-type-k", "f16",
        "--cache-type-v", "f16",
        "--jinja",
        "--min-p", "0.0",
        "--log-file", str(MODEL_LOG),
    ]
    say(f"  starting: {LLAMA_SERVER.name} --host {bind} --port {port} --ctx-size {MODEL_CTX}")
    say(f"  model:    {MODEL_FILE}")
    say(f"  log:      {MODEL_LOG}")
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(LLAMA_SERVER.parent),
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        )
    try:
        process = subprocess.Popen(arguments, **kwargs)
    except OSError as exc:
        say(f"ERROR: could not start llama-server: {exc}")
        return None
    say(f"  detached PID {process.pid}; waiting for /health ...")
    return process


def embedding_probe(port: int, dimensions: int) -> tuple[bool, str]:
    """Ask the embedding server for a vector and verify its dimensionality."""
    payload = json.dumps({"model": EMBED_ALIAS, "input": ["dimension probe"]}).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/embeddings",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read())
        vector = data["data"][0]["embedding"]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError) as exc:
        return False, f"{type(exc).__name__}"
    if len(vector) != dimensions:
        return False, f"dimension mismatch: model={len(vector)} configured={dimensions}"
    return True, "ok"


def wait_for_embeddings(port: int, dimensions: int, timeout: float) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    last = "not ready"
    while time.monotonic() < deadline:
        if health_ok(port):
            ok, last = embedding_probe(port, dimensions)
            if ok:
                return True, last
        time.sleep(2)
    return False, last


def start_embedding_server(port: int, host: str | None = None) -> subprocess.Popen | None:
    bind = host or MODEL_HOST
    if not LLAMA_SERVER.is_file():
        say(f"ERROR: llama-server.exe was not found: {LLAMA_SERVER}")
        return None
    if not EMBED_FILE.is_file():
        say(f"ERROR: embedding GGUF not found: {EMBED_FILE}")
        say("  Convert it once with llama.cpp's convert_hf_to_gguf.py, or set LAB_EMBED_MODEL_FILE.")
        return None
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    arguments = [
        str(LLAMA_SERVER),
        "--model", str(EMBED_FILE),
        "--alias", EMBED_ALIAS,
        "--host", bind,
        "--port", str(port),
        "--embeddings",
        "--pooling", "mean",
        "--gpu-layers", "99",
        "--ctx-size", str(EMBED_CTX),
        "--batch-size", str(EMBED_CTX),
        "--parallel", "1",
        "--log-file", str(EMBED_LOG),
    ]
    say(f"  starting: llama-server --embeddings --pooling mean --port {port} --ctx-size {EMBED_CTX}")
    say(f"  model:    {EMBED_FILE}")
    say(f"  log:      {EMBED_LOG}")
    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(LLAMA_SERVER.parent),
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
        )
    try:
        process = subprocess.Popen(arguments, **kwargs)
    except OSError as exc:
        say(f"ERROR: could not start the embedding server: {exc}")
        return None
    say(f"  detached PID {process.pid}; waiting for /health + embeddings ...")
    return process


def ensure_embedding_server(args: argparse.Namespace) -> tuple[int, str] | None:
    """Return (port, note) for a working GPU embedding server."""
    port = args.embedding_port
    listeners = listeners_on(port)
    if listeners:
        addresses = {address for address, _ in listeners}
        pid = next((value for _, value in listeners if value), 0)
        if health_ok(port):
            ok, detail = embedding_probe(port, args.embedding_dimensions)
            if ok:
                if addresses & WILDCARD or container_reachable(port) is not False:
                    return port, f"reusing the embedding server on port {port}"
                say(f"  embedding server on {port} is healthy but not reachable from Docker; restarting it")
        if not is_llama_process(pid):
            say(f"ERROR: port {port} is used by a non-llama process (PID {pid}).")
            return None
        say(f"  an unhealthy embedding server is on port {port}; restarting it")
        stop_pid(pid)
        if not port_released(port):
            say(f"ERROR: port {port} is still in use.")
            return None

    process = start_embedding_server(port, host=args.embedding_host)
    if process is None:
        return None
    ok, detail = wait_for_embeddings(port, args.embedding_dimensions, args.wait)
    if not ok:
        say(f"ERROR: the embedding model did not become ready ({detail}). Inspect {EMBED_LOG}")
        return None
    if container_reachable(port) is False:
        say(f"  NOTE: containers cannot reach the embedding server on {port}.")
        say("        Restart it on 0.0.0.0 (LAB_MODEL_HOST=0.0.0.0) or allow it through the firewall.")
    return port, f"started the embedding server on {MODEL_HOST}:{port} ({args.embedding_dimensions}-dim)"


def _prompt_choice() -> str:
    say()
    say("Options:")
    say("  [R] restart it on 0.0.0.0 (recommended: reachable from Docker)")
    say("  [S] start a second instance on another port (duplicates VRAM use)")
    say("  [A] abort")
    if not sys.stdin.isatty():
        say("Non-interactive shell: defaulting to restart. Pass --second to duplicate instead.")
        return "r"
    try:
        return (input("Choice [R/s/a]: ").strip().lower() or "r")
    except (EOFError, KeyboardInterrupt):
        return "a"


def _start_and_wait(port: int, host: str | None, args: argparse.Namespace) -> tuple[bool, str]:
    bind = host or MODEL_HOST
    process = start_model(port, host=bind)
    if process is None:
        return False, ""
    if not wait_for_health(port, args.wait, "MiniCPM5-2B"):
        say(f"ERROR: the model did not become healthy after {args.wait:g}s. Inspect {MODEL_LOG}")
        return False, ""
    if process.poll() is not None:
        say(
            f"  NOTE: the launched process exited (code {process.returncode}); "
            f"another server already answered on port {port}."
        )
        return True, f"reusing the existing server on {bind}:{port}"
    owners = {pid for _, pid in listeners_on(port) if pid}
    if owners and process.pid not in owners:
        say(f"  NOTE: port {port} is served by PID {sorted(owners)}, not the launched PID {process.pid}.")
        return True, f"reusing the server on {bind}:{port}"
    return True, f"started MiniCPM5-2B on {bind}:{port}"


def choose_endpoint(args: argparse.Namespace) -> tuple[int, str] | None:
    """Return (port, note) for a usable model endpoint, or None on failure.

    Reuse is preferred. Whether a loopback-bound server is usable is decided by a
    real probe from a container, not by guessing from the bind address.
    """
    candidates = [args.port + offset for offset in range(args.scan)]
    first_free: int | None = None
    blocked: tuple[int, int] | None = None

    for port in candidates:
        listeners = listeners_on(port)
        if not listeners:
            if first_free is None:
                first_free = port
            continue
        addresses = {address for address, _ in listeners}
        pid = next((value for _, value in listeners if value), 0)
        if not (health_ok(port) and models_ok(port)):
            if not (is_llama_process(pid) and wait_for_health(port, 120, "llama-server")):
                continue
        if addresses & WILDCARD:
            return port, f"reusing llama-server on port {port} (wildcard bind)"
        reach = container_reachable(port)
        if reach is True:
            return port, f"reusing llama-server on 127.0.0.1:{port} (reachable from Docker)"
        if reach is None:
            return port, f"reusing llama-server on 127.0.0.1:{port} (reachability not verified)"
        blocked = (port, pid)
        break

    if blocked is not None:
        port, pid = blocked
        say()
        say(f"A llama-server is healthy on 127.0.0.1:{port} (PID {pid}), but a container")
        say("cannot reach it through host.docker.internal.")
        if args.second:
            answer = "s"
        elif args.restart:
            answer = "r"
        else:
            answer = _prompt_choice()
        if answer.startswith("a"):
            say("Aborted. Start the model yourself and pass --model-url, or rerun with --restart.")
            return None
        if answer.startswith("s"):
            free = first_free
            if free is None:
                for candidate in candidates:
                    if not listeners_on(candidate):
                        free = candidate
                        break
            if free is None:
                say("ERROR: no free port available for a second model instance.")
                return None
            ok, note = _start_and_wait(free, None, args)
            if not ok:
                return None
            return free, note + " (existing instance left running)"
        stop_pid(pid)
        if not port_released(port):
            say(f"ERROR: port {port} is still in use after stopping PID {pid}.")
            return None
        say(f"  restarting the model on 0.0.0.0:{port} ...")
        ok, note = _start_and_wait(port, "0.0.0.0", args)
        if not ok:
            return None
        if container_reachable(port) is False:
            say("  NOTE: the container still cannot reach the model. Allow llama-server")
            say("        through Windows Firewall, or use Docker's mirrored networking mode.")
        return port, note

    if first_free is not None:
        ok, note = _start_and_wait(first_free, None, args)
        if not ok:
            return None
        if MODEL_HOST in {"127.0.0.1", "localhost"} and container_reachable(first_free) is False:
            say("  WARNING: the container cannot reach the loopback model on this Docker setup.")
            say("           Rerun with LAB_MODEL_HOST=0.0.0.0 or allow it through the firewall.")
        return first_free, note

    say(f"ERROR: no free port in {candidates[0]}..{candidates[-1]}.")
    return None


# --------------------------------------------------------------------------- #
# compose helpers
# --------------------------------------------------------------------------- #
def compose_base() -> list[str]:
    try:
        probe = subprocess.run(
            ["docker", "compose", "version"], capture_output=True, text=True, timeout=20
        )
        if probe.returncode == 0:
            return ["docker", "compose"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        probe = subprocess.run(
            ["docker-compose", "version"], capture_output=True, text=True, timeout=20
        )
        if probe.returncode == 0:
            return ["docker-compose"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise SystemExit("ERROR: Docker Compose v2 is required. Start Docker Desktop first.")


def _compose_command(*arguments: str) -> list[str]:
    return compose_base() + ["-f", str(COMPOSE_FILE), "--env-file", str(ENV_FILE), *arguments]


def compose(*arguments: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _compose_command(*arguments), cwd=LAB, text=True, check=check, capture_output=capture
    )


def env_value(name: str, default: str = "") -> str:
    try:
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default


def gateway_stats() -> dict | None:
    script = (
        "import json,urllib.request;"
        "print(urllib.request.urlopen('http://127.0.0.1:8000/stats',timeout=8).read().decode())"
    )
    try:
        completed = compose(
            "exec", "-T", "model-gateway", "python", "-c", script, check=False, capture=True
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    output = (completed.stdout or "").strip()
    if not output:
        return None
    try:
        value = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return value if isinstance(value, dict) else None


def _stop_process(process: subprocess.Popen) -> None:
    """Stop the log follower and its console tree without hanging."""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        else:
            process.terminate()
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def follow_logs(services: list[str], report: Path | None = None) -> None:
    say()
    say("Streaming logs (Ctrl+C stops following; the lab keeps running).")
    say()
    process = subprocess.Popen(
        _compose_command("logs", "--tail=40", "-f", *services), cwd=LAB
    )
    interrupted = False
    finished = False
    try:
        if report is not None:
            # Stop tailing once the runner has written its verification report.
            while process.poll() is None and not report.is_file():
                time.sleep(2)
            if report.is_file():
                finished = True
                time.sleep(2)
                _stop_process(process)
        process.wait()
    except KeyboardInterrupt:
        interrupted = True
    finally:
        _stop_process(process)
    say()
    if finished or (report is not None and report.is_file()):
        say(f"Run finished. Report: {report}")
        say("The dashboard stays available; stop the stack with: run-live-minicpm.bat down")
    elif interrupted:
        say("Stopped following logs. The lab is still running.")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"}


def remote_models_ok(base_url: str, api_key: str) -> bool:
    """Authenticated GET /models against a hosted OpenAI-compatible endpoint."""
    request = urllib.request.Request(base_url.rstrip("/") + "/models")
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    return isinstance(payload.get("data"), list)


def command_up(args: argparse.Namespace) -> int:
    banner("Continuum lab - LIVE model run")
    if not LAUNCH.is_file():
        say(f"ERROR: launcher not found: {LAUNCH}")
        return 1
    compose_base()  # fail fast with a clear message

    # A hosted provider makes the whole local-model dance unnecessary: no
    # llama-server to start, no port scanning, no loopback binding to fix.
    external = bool(args.model_url) and not is_loopback_url(args.model_url)
    model_name = args.model_name or (os.getenv("MODEL_NAME", "") if external else MODEL_ALIAS)
    # Values are captured in `args`; keep them out of child process environments.
    drop_root_env()

    say()
    say("[1/4] Ensuring the chat model is reachable")
    if external:
        if not remote_models_ok(args.model_url, args.model_api_key):
            say(f"ERROR: {args.model_url}/models did not answer a model list.")
            say("Check MODEL_BASE_URL / MODEL_API_KEY in .env, and that the model name exists.")
            return 1
        say(f"  using hosted endpoint {args.model_url} (model {model_name})")
        model_url = args.model_url
        port = 0
    elif args.model_url:
        port_text = args.model_url.rstrip("/").rsplit(":", 1)[-1].split("/")[0]
        port = int(port_text) if port_text.isdigit() else args.port
        if not wait_for_health(port, args.wait, "MiniCPM5-2B"):
            say(f"ERROR: no healthy model at {args.model_url}")
            say("Start it with install-and-start-local-minicpm5-2b.bat, or omit --model-url.")
            return 1
        say(f"  using the provided endpoint {args.model_url}")
        model_url = f"http://127.0.0.1:{port}/v1"
    else:
        chosen = choose_endpoint(args)
        if chosen is None:
            return 1
        port, note = chosen
        say(f"  {note}")
        model_url = f"http://127.0.0.1:{port}/v1"
    if not external:
        say(f"  endpoint: {model_url}  (alias {model_name})")

    say()
    say(f"[2/4] Ensuring the embedding model is running on GPU ({args.embedding_dimensions}-dim)")
    embed_port: int | None = None
    if args.embedding_mode == "upstream":
        embed = ensure_embedding_server(args)
        if embed is None:
            say("  ERROR: no working embedding server; dense/semantic search would be unavailable.")
            say("  Fix the problem above, or run with --embedding-mode hash for the old fallback.")
            return 1
        embed_port, embed_note = embed
        say(f"  {embed_note}")
        say(f"  endpoint: http://127.0.0.1:{embed_port}/v1  (alias {EMBED_ALIAS})")
    else:
        say("  hash mode: deterministic vectors only (no semantic search)")

    say()
    say(f"[3/4] Starting the lab stack (model-mode={args.mode}, summary={args.summary})")
    launch_command = [
        sys.executable,
        str(LAUNCH),
        "up",
        "--model-mode", args.mode,
        "--summary-mode", args.summary,
        "--model-url", model_url,
        "--model-name", model_name,
        "--model-api-key", args.model_api_key,
        "--stop-after", str(args.stop_after),
        "--stop-mode", args.stop_mode,
        "--context-window", str(args.context_window),
        "--output-tokens", str(args.output_tokens),
        "--compaction-ratio", str(args.compaction_ratio),
        "--max-wall-seconds", str(args.max_wall_seconds),
        "--embedding-mode", args.embedding_mode,
        "--embedding-model", EMBED_ALIAS,
        "--embedding-dimensions", str(args.embedding_dimensions),
        "--embedding-url", f"http://127.0.0.1:{embed_port or args.embedding_port}/v1",
        "--chunk-chars", str(args.chunk_chars),
        "--overlap-chars", str(args.overlap_chars),
        "--no-open",
    ]
    if not args.history_search:
        launch_command.append("--no-history-search")
    if args.keep_workspace:
        launch_command.append("--keep-workspace")
    completed = subprocess.run(launch_command, cwd=LAB, text=True)
    if completed.returncode != 0:
        say()
        say("ERROR: the lab stack did not start. Recent compose output above.")
        return completed.returncode or 1

    ui_port = env_value("LAB_UI_PORT", "")
    run_id = env_value("LAB_RUN_ID", "")
    url = f"http://127.0.0.1:{ui_port}/" if ui_port else ""

    say()
    say("[4/4] Verifying the container can reach both model servers")
    stats = None
    for attempt in range(1, 13):
        stats = gateway_stats()
        if stats and stats.get("upstream_reachable") and (
            args.embedding_mode != "upstream" or stats.get("embedding_reachable")
        ):
            break
        time.sleep(2)
    if stats and stats.get("upstream_reachable"):
        counters = stats.get("counters", {})
        say(f"  chat gateway -> {stats.get('upstream_url')} : reachable")
        if args.embedding_mode == "upstream":
            state = "reachable" if stats.get("embedding_reachable") else "UNREACHABLE"
            say(
                f"  embeddings   -> {stats.get('embedding_upstream_url')} : {state} "
                f"({stats.get('embedding_model')}, {stats.get('embedding_dimensions')}-dim)"
            )
            if not stats.get("embedding_reachable"):
                say("  WARNING: dense indexing will fail; semantic search will degrade to BM25.")
        say(f"  model-mode={stats.get('model_mode')} summary-mode={stats.get('summary_mode')}")
        if counters:
            say(f"  counters: {json.dumps(counters, sort_keys=True)}")
    else:
        say("  WARNING: the gateway cannot reach the chat model endpoint.")
        say("  The runner will report upstream errors; the dashboard still shows the run.")
        say("  Fixes: run install-and-start-local-minicpm5-2b.bat, or set")
        say("         LAB_MODEL_HOST=0.0.0.0 so llama-server listens beyond loopback.")

    banner("Live run started")
    if url:
        say(f"  Dashboard:  {url}")
        say(f"  Run id:     {run_id}")
        say(f"  Model:      {model_url} ({model_name})")
        if args.embedding_mode == "upstream" and embed_port:
            say(
                f"  Embeddings: http://127.0.0.1:{embed_port}/v1 "
                f"({EMBED_ALIAS}, {args.embedding_dimensions}-dim, GPU)"
            )
        else:
            say("  Embeddings: hash fallback (no semantic search)")
        say(f"  Modes:      model={args.mode} summary={args.summary}")
        if args.stop_mode == "compactions":
            say(f"  Force-stop: after {args.stop_after} compaction(s)")
        else:
            say("  Stop when:  the agent calls `task_complete` (the lab re-runs verification)")
        say(f"  Report:     {LAB / 'data' / 'runs' / run_id / 'report.json'}")
    if not external:
        say(f"  Model log:  {MODEL_LOG}")
    if args.embedding_mode == "upstream":
        say(f"  Embed log:  {EMBED_LOG}")
    say("  Stop lab:   run-live-minicpm.bat down")

    if args.open and url:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    if args.follow:
        report = LAB / "data" / "runs" / run_id / "report.json" if run_id else None
        follow_logs(["runner", "model-gateway"], report=report)
    else:
        say()
        say("Not following logs. Open the dashboard above, or run:")
        say("  python live.py logs")
    return 0


def command_logs(args: argparse.Namespace) -> int:
    compose_base()
    follow_logs(args.services or ["runner", "model-gateway"])
    return 0


def command_down(args: argparse.Namespace) -> int:
    banner("Stopping the Continuum lab")
    compose_base()
    if ENV_FILE.is_file():
        completed = compose("down", check=False)
        return completed.returncode or 0
    say("No generated lab environment found; nothing to stop.")
    return 0


def command_status(args: argparse.Namespace) -> int:
    compose_base()
    if not ENV_FILE.is_file():
        say("No lab run has been started yet.")
        return 1
    say(f"Run id:  {env_value('LAB_RUN_ID')}")
    say(f"UI:      http://127.0.0.1:{env_value('LAB_UI_PORT')}/")
    say(f"Model:   {env_value('MODEL_UPSTREAM_URL')}")
    say()
    compose("ps", check=False)
    stats = gateway_stats()
    if stats:
        say()
        say(json.dumps(stats, indent=2, sort_keys=True))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Continuum lab against the real local MiniCPM5-2B model."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="up",
        choices=["up", "down", "logs", "status"],
        help="up (default), down, logs, status",
    )
    parser.add_argument(
        "mode",
        nargs="?",
        default="guided",
        choices=["guided", "local"],
        help="guided (default: real model, plan fallback only if no tool call) or local (strict)",
    )
    parser.add_argument("--port", type=int, default=int(os.getenv("LAB_MODEL_PORT", "8080")))
    parser.add_argument("--scan", type=int, default=11, help="ports to scan from --port")
    parser.add_argument("--model-url",
                        default=os.getenv("LAB_MODEL_URL") or os.getenv("MODEL_BASE_URL", ""),
                        help="OpenAI-compatible base URL. A non-loopback URL (e.g. a hosted "
                             "provider) skips the local llama-server entirely.")
    parser.add_argument("--model-name", default=os.getenv("MODEL_NAME", ""),
                        help="model id sent upstream (default: $MODEL_NAME, else the local alias)")
    parser.add_argument("--model-api-key",
                        default=os.getenv("MODEL_API_KEY") or os.getenv("MODEL_UPSTREAM_API_KEY", ""),
                        help="bearer token for a hosted provider (default: $MODEL_API_KEY)")
    parser.add_argument("--summary", default="local-fallback",
                        choices=["local", "local-fallback", "deterministic"])
    parser.add_argument("--stop-after", type=int, default=2)
    parser.add_argument("--stop-mode", choices=["task_complete", "compactions"], default="task_complete",
                        help="task_complete (default) or compactions")
    parser.add_argument("--context-window", type=int, default=131072,
                        help="token budget the SDK compacts against. Lower it (e.g. 32768) for "
                             "the compaction experiment so a short build still fills the window.")
    parser.add_argument("--output-tokens", type=int, default=8192,
                        help="max tokens per assistant turn. A small model that writes whole "
                             "files in one tool call needs a larger budget, otherwise the "
                             "arguments are truncated and the server rejects the call.")
    parser.add_argument("--compaction-ratio", type=float,
                        default=float(os.getenv("COMPACTION_RATIO", "0.72")),
                        help="fraction of the input budget that triggers compaction. A capable "
                             "model finishes this task in ~20k tokens, so lower it (e.g. 0.2) to "
                             "exercise summarization while keeping the full context window.")
    parser.add_argument("--max-wall-seconds", type=float,
                        default=float(os.getenv("LAB_MAX_WALL_SECONDS", "3600")))
    parser.add_argument("--embedding-mode", choices=["upstream", "hash"], default="upstream")
    parser.add_argument("--embedding-port", type=int,
                        default=int(os.getenv("LAB_EMBED_PORT", "8081")))
    parser.add_argument("--embedding-host", default=os.getenv("LAB_EMBED_HOST", ""))
    parser.add_argument("--embedding-dimensions", type=int, default=EMBED_DIMENSIONS)
    parser.add_argument("--chunk-chars", type=int,
                        default=int(os.getenv("LAB_CHUNK_CHARS", "800")))
    parser.add_argument("--overlap-chars", type=int,
                        default=int(os.getenv("LAB_OVERLAP_CHARS", "120")))
    parser.add_argument("--no-history-search", dest="history_search", action="store_false",
                        default=True,
                        help="run this conversation without history retrieval: no chunking, "
                             "no BM25, no embedding jobs, and no history tools offered.")
    parser.add_argument("--wait", type=float, default=600, help="model health timeout in seconds")
    parser.add_argument("--restart", action="store_true",
                        help="restart an existing loopback-only llama-server without asking")
    parser.add_argument("--second", action="store_true",
                        help="start a second model instance instead of restarting")
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument("--no-follow", dest="follow", action="store_false", default=True)
    parser.add_argument("--no-open", dest="open", action="store_false", default=True)
    parser.add_argument("--services", nargs="*", help="services for the logs command")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_root_env()
    raw = list(sys.argv[1:] if argv is None else argv)
    # Allow `live.py guided` / `live.py local` as shorthand for `live.py up guided`.
    if raw and raw[0].lower() in {"guided", "local"}:
        raw.insert(0, "up")
    parser = build_parser()
    args = parser.parse_args(raw)
    handler = {
        "up": command_up,
        "logs": command_logs,
        "down": command_down,
        "status": command_status,
    }[args.command]
    try:
        return int(handler(args))
    except KeyboardInterrupt:
        say()
        say("Interrupted. The lab containers were left running; stop them with:")
        say("  run-live-minicpm.bat down")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
