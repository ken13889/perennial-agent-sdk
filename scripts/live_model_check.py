"""Live check of the configured model endpoint: text, image and PDF passthrough.

Run from the repository root with the project virtualenv:

    python scripts/live_model_check.py

Configuration comes from ``.env`` (``MODEL_BASE_URL``, ``MODEL_NAME``,
``MODEL_API_KEY``); secrets are never printed. Output is bounded to a few short
completions so a run costs little, and requests are sequential.
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path

from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from continuum_agent import (  # noqa: E402
    AgentConfig,
    AgentSDK,
    Attachment,
    AttachmentConfig,
    DatabaseConfig,
    EmbeddingConfig,
    EndpointConfig,
    MemoryConfig,
    SDKConfig,
    ToolSpec,
)
from continuum_agent.tools import Arguments  # noqa: E402
from continuum_agent.types import JSON  # noqa: E402
from tests.helpers import FakeEmbedder, FakeIndex  # noqa: E402


def env(name: str, default: str | None = None) -> str | None:
    """Read an environment value, falling back to the repository's .env file."""
    value = os.getenv(name)
    if value:
        return value
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.partition("=")
            if key.strip() == name:
                return raw.strip().strip('"').strip("'")
    return default


def png_1x1() -> bytes:
    """A structurally valid 1x1 PNG, so the provider can actually decode it."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", pixels) + chunk(b"IEND", b""))


def minimal_pdf() -> bytes:
    """A structurally complete single-page PDF, including a real xref table."""
    stream = b"BT 20 100 Td (Hello from the attachment) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % index + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += (b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objects) + 1, xref))
    return bytes(out)


class HookCapture:
    """Record the generation request snapshots the SDK hands to hooks."""

    def __init__(self) -> None:
        self.messages: list[JSON] = []

    async def before(self, request) -> JSON | None:
        self.messages.append(request.messages)
        return None


def config_for(workdir: Path, modalities: frozenset[str], *, api_style: str = "chat",
               extra_body: dict | None = None) -> SDKConfig:
    base_url = env("MODEL_BASE_URL", "http://127.0.0.1:8000/v1")
    api_key = env("MODEL_API_KEY")
    model = env("MODEL_NAME", "local-model")
    return SDKConfig(
        database=DatabaseConfig(url=f"sqlite:///{workdir / 'live.db'}", auto_migrate=True),
        model=EndpointConfig(
            base_url=str(base_url), model=str(model),
            api_key=SecretStr(api_key) if api_key else None,
            input_modalities=modalities, timeout_seconds=180, retries=1,
            api_style=api_style,  # type: ignore[arg-type]
            # The chat endpoint refuses function tools unless reasoning is disabled;
            # the Responses endpoint accepts tools with a reasoning effort.
            extra_body=extra_body if extra_body is not None
            else {"reasoning_effort": "none"},
        ),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0),
        agent=AgentConfig(context_window=32768, max_output_tokens=256,
                          summary_output_tokens=256, safety_tokens=100),
        attachments=AttachmentConfig(enabled=True, directory=str(workdir / "attachments")),
    )


class ProbeArgs(Arguments):
    label: str = "x"


class ToolProbe:
    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.calls: list[str] = []

    async def handler(self, arguments: dict, _controller) -> str:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.calls.append(arguments["label"])
        await asyncio.sleep(0.3)
        self.active -= 1
        return f"probe {arguments['label']} finished"


async def run_case(name: str, modalities: frozenset[str], message: str,
                   attachments: list[Attachment], workdir: Path,
                   tools: list[ToolSpec] | None = None, *, api_style: str = "chat",
                   extra_body: dict | None = None) -> bool:
    from continuum_agent.generation import GenerationHooks

    hooks = HookCapture()
    config = config_for(workdir, modalities, api_style=api_style, extra_body=extra_body)
    sdk = AgentSDK(config, model=None, embedder=FakeEmbedder(), index=FakeIndex(),
                   generation_hooks=GenerationHooks(before_generation=hooks.before),
                   tools=tools)
    owner = sdk.as_owner("live-check")
    try:
        async with sdk:
            result = await owner.run(f"live-{name}", message, attachments=attachments)
        snapshot = json.dumps(hooks.messages).lower() if hooks.messages else ""
        leaked = "base64" in snapshot or "data:image" in snapshot
        summary = (result.content or "").strip().replace("\n", " ")[:160]
        print(f"[{name}] status={result.status} reason={result.reason} "
              f"steps={result.steps} hook_leak={leaked}")
        print(f"[{name}] content: {summary!r}")
        return True
    except Exception as exc:  # noqa: BLE001 - a live probe reports, it does not assert
        # Never echo a provider body here; the exception type is the useful signal.
        print(f"[{name}] FAILED {type(exc).__name__}: {str(exc)[:180]}")
        return False
    finally:
        await sdk.close()


async def main() -> None:
    if not env("MODEL_API_KEY"):
        print("MODEL_API_KEY is not configured; nothing to probe", file=sys.stderr)
        raise SystemExit(2)
    outcomes: list[bool] = []
    with tempfile.TemporaryDirectory(prefix="continuum-live-") as temporary:
        workdir = Path(temporary)
        outcomes.append(await run_case(
            "text", frozenset({"text"}),
            "Reply with exactly the word OK.", [], workdir))
        outcomes.append(await run_case(
            "image", frozenset({"text", "image"}),
            "Describe this image in one short sentence.",
            [Attachment(png_1x1(), "image/png", "pixel.png")], workdir))
        outcomes.append(await run_case(
            "pdf", frozenset({"text", "document"}),
            "Summarize this document in one sentence.",
            [Attachment(minimal_pdf(), "application/pdf", "page.pdf")], workdir))
        outcomes.append(await run_case(
            "placeholder", frozenset({"text"}),
            "Say whether a file was attached, in one short sentence.",
            [Attachment(png_1x1(), "image/png", "pixel.png")], workdir))
        probe = ToolProbe()
        tool = ToolSpec("wait_probe", "Wait briefly and report the label.", ProbeArgs,
                        probe.handler, parallel_safe=True)
        outcomes.append(await run_case(
            "parallel-tools", frozenset({"text"}),
            "Call the wait_probe tool exactly twice in one response: once with "
            "label 'a' and once with label 'b'. Then reply DONE.",
            [], workdir, tools=[tool]))
        print(f"[parallel-tools] calls={probe.calls} peak_concurrency={probe.peak}")

        # The same model on the provider's Responses API, where a reasoning effort is
        # accepted together with function tools.
        responses = {"reasoning": {"effort": "low"}}
        outcomes.append(await run_case(
            "responses-text", frozenset({"text"}),
            "Reply with exactly the word OK.", [], workdir,
            api_style="responses", extra_body=responses))
        outcomes.append(await run_case(
            "responses-image", frozenset({"text", "image"}),
            "Describe this image in one short sentence.",
            [Attachment(png_1x1(), "image/png", "pixel.png")], workdir,
            api_style="responses", extra_body=responses))
        probe_api = ToolProbe()
        tool_api = ToolSpec("wait_probe", "Wait briefly and report the label.", ProbeArgs,
                            probe_api.handler, parallel_safe=True)
        outcomes.append(await run_case(
            "responses-tools", frozenset({"text"}),
            "Call the wait_probe tool exactly twice in one response: once with "
            "label 'a' and once with label 'b'. Then reply DONE.",
            [], workdir, tools=[tool_api], api_style="responses", extra_body=responses))
        print(f"[responses-tools] calls={probe_api.calls} "
              f"peak_concurrency={probe_api.peak}")
    print(f"summary: {sum(outcomes)}/{len(outcomes)} cases completed")
    if not all(outcomes):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
