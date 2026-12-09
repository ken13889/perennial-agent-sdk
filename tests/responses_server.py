"""A real Responses server process for the crash-recovery tests.

    python tests/responses_server.py <directory> <port> <mode>

modes
  hang    the model call never returns (after writing ``model-entered`` into the directory)
  tool    the model asks for a tool; the executor accepts and the run waits (``tool-accepted``)
  answer  the model answers "Recovered answer."
  deploy  the model answers "Deployed." (used once a pending tool result exists)

The database is a SQLite file in ``directory`` shared by every server started on it, so
killing one and starting the next models a restart of the same deployment.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples" / "orchestration"))

import uvicorn  # noqa: E402
from common import CharCounter, NullEmbedder, NullIndex, ScriptedModel, tool_call  # noqa: E402

from perennial_agent import (  # noqa: E402
    AgentConfig,
    AgentSDK,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    ExecutionIdentity,
    MemoryConfig,
    SDKConfig,
    ToolPending,
)
from perennial_agent.responses import (  # noqa: E402
    BearerTokenAuthenticator,
    Principal,
    ResponsesConfig,
    ResponsesService,
    create_responses_app,
)

TOKEN = "crash-test-token"


def build_config(directory: Path) -> SDKConfig:
    return SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + (directory / "agent.db").as_posix(),
                                auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, history_search=False),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000,
                          summary_output_tokens=2000, safety_tokens=100,
                          lease_ttl=1))  # a killed server's lease expires quickly


class HangingModel:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def complete(self, messages, **kwargs) -> Completion:
        (self.directory / "model-entered").write_text("1")
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


def build_sdk(directory: Path, mode: str) -> AgentSDK:
    async def run_command(arguments, context) -> ToolPending:
        (directory / "tool-accepted").write_text(context.idempotency_key)
        return ToolPending(external_job_id="job-1", executor_ref="gateway")

    if mode == "hang":
        model = HangingModel(directory)
    elif mode == "tool":
        model = ScriptedModel([tool_call("run_command", {"command": "deploy"})])
    elif mode == "deploy":
        model = ScriptedModel([Completion("Deployed.")])
    else:
        model = ScriptedModel([Completion("Recovered answer.")])
    return AgentSDK(build_config(directory), model=model, embedder=NullEmbedder(),
                    index=NullIndex(), token_counter=CharCounter(), run_command=run_command)


class Server:
    """Open the SDK for the lifetime of the ASGI server, as a deployment would."""

    def __init__(self, sdk: AgentSDK) -> None:
        self.sdk, self.app = sdk, None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.sdk.__aenter__()
            service = ResponsesService(self.sdk, ResponsesConfig())
            self.app = create_responses_app(service, BearerTokenAuthenticator({
                TOKEN: Principal("team", identity=ExecutionIdentity(agent_id="agent-1"))}))
            try:
                await self.app(scope, receive, send)
            finally:
                await self.sdk.close()
            return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    directory, port, mode = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    uvicorn.run(Server(build_sdk(directory, mode)), host="127.0.0.1", port=port, lifespan="on",
                ws="none", log_level="warning")
