"""Kill the Responses server process (hard) and restart it on the same database.

Background responses must survive not just a dropped HTTP connection but the death of the
whole ASGI process: the restarted server re-drives unfinished responses itself.
"""
from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from tests.orch import make_sdk  # noqa: E402
from tests.responses_server import TOKEN, build_config  # noqa: E402

SERVER = Path(__file__).with_name("responses_server.py")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ServerProcess:
    def __init__(self, directory: Path, mode: str) -> None:
        self.directory, self.mode, self.port = directory, mode, free_port()
        self.process: subprocess.Popen | None = None

    def start(self) -> ServerProcess:
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER), str(self.directory), str(self.port), self.mode],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            assert self.process.poll() is None, "the server process exited during startup"
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return self
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the server did not start")

    def kill(self) -> None:
        """Abrupt termination: no shutdown hooks, no lifespan, no cleanup."""
        assert self.process is not None
        self.process.kill()
        self.process.wait(10)

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(10)

    def call(self, method: str, path: str, body: dict | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
                     **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())


async def eventually(check, *, within: float = 30, interval: float = 0.2):
    deadline = time.monotonic() + within
    while True:
        value = await asyncio.to_thread(check)
        if value:
            return value
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(interval)


@pytest.fixture
def servers(tmp_path):
    started: list[ServerProcess] = []

    def launch(mode: str) -> ServerProcess:
        server = ServerProcess(tmp_path, mode).start()
        started.append(server)
        return server

    yield launch
    for server in started:
        server.stop()


async def test_killed_server_mid_model_call_recovers_after_restart(servers, tmp_path):
    first = servers("hang")
    status, created = first.call("POST", "/v1/responses", {
        "model": "continuum-local", "input": "Summarize the repo.", "background": True},
        {"Idempotency-Key": "k-1"})
    assert status == 200 and created["status"] in {"queued", "in_progress"}
    response_id = created["id"]
    await eventually(lambda: (tmp_path / "model-entered").exists())
    assert first.call("GET", f"/v1/responses/{response_id}")[1]["status"] == "in_progress"

    first.kill()                                        # the whole server process dies

    second = servers("answer")                          # a fresh process, same database
    done = await eventually(lambda: (
        lambda body: body if body["status"] == "completed" else None)(
        second.call("GET", f"/v1/responses/{response_id}")[1]), within=40)
    assert done["output"][0]["content"][0]["text"] == "Recovered answer."

    # Retrying the original request after the crash is still the same response, not a new run.
    status, again = second.call("POST", "/v1/responses", {
        "model": "continuum-local", "input": "Summarize the repo.", "background": True},
        {"Idempotency-Key": "k-1"})
    assert status == 200 and again["id"] == response_id and again["status"] == "completed"

    async with make_sdk(build_config(tmp_path), None, operator_only=True) as sdk:       # inspect durable state
        row = await sdk.store.responses.get(response_id)
        events = [e.kind async for e in sdk.as_owner(row["principal_id"]).events(row["conversation_id"], follow=False)]
        assert events.count("agent.run.completed") == 1
        transcript = await sdk.store.call(lambda conn: conn.exec_driver_sql(
            "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id",
            (row["conversation_id"],)).fetchall(), write=False)
        assert [r[0] for r in transcript].count("user") == 1       # the prompt was not duplicated


async def test_killed_server_waiting_on_a_tool_result_resumes_once(servers, tmp_path):
    first = servers("tool")
    _, created = first.call("POST", "/v1/responses", {
        "model": "continuum-local", "input": "Deploy it.", "background": True})
    response_id = created["id"]
    await eventually(lambda: (tmp_path / "tool-accepted").exists())
    ledger = (tmp_path / "tool-accepted").read_text()

    async with make_sdk(build_config(tmp_path), None, operator_only=True) as sdk:
        row = await eventually_async(lambda: sdk.store.responses.get(response_id))
        conversation_id = row["conversation_id"]
        pending = await eventually_async(lambda: sdk.as_owner(row["principal_id"]).list_pending_tools(conversation_id))
        first.kill()                                    # server dies while the tool is pending
        # The platform finishes the work while the server is down.
        await sdk.as_owner(row["principal_id"]).submit_tool_result(conversation_id, execution_key=pending[0].execution_key,
                                     result="deployed v2", executor_ref="gateway")

    second = servers("deploy")                           # restart: start() re-drives the response
    done = await eventually(lambda: (
        lambda body: body if body["status"] == "completed" else None)(
        second.call("GET", f"/v1/responses/{response_id}")[1]), within=40)
    assert done["output"][0]["content"][0]["text"] == "Deployed."
    assert (tmp_path / "tool-accepted").read_text() == ledger     # the executor was not re-run


async def eventually_async(fetch, *, within: float = 30):
    deadline = time.monotonic() + within
    while True:
        value = await fetch()
        if value:
            return value
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.2)
