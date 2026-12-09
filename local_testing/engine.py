"""A controlled tool-code experiment with live SDK inference and real observation.

Only the observer's two allowlisted extraction programs execute. No candidate may
run arbitrary code, choose paths, obtain credentials or access production tools.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import os
import subprocess
import threading
import time
import traceback
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from perennial_observer.agents.capture import EffectiveRequest
from perennial_observer.capture.assurance import AssuranceRequirements
from perennial_observer.capture.feed import PerennialEventReader, SDKFeedBridge
from perennial_observer.capture.purpose import PurposeRecord, PurposeRegistry
from perennial_observer.capture.recording import RecordingService
from perennial_observer.contracts import RunLink, canonical_bytes, content_digest
from perennial_observer.evaluation import ExactOutputEvaluator
from perennial_observer.experiments import TrialOutcome, TrialRunner, Usage
from perennial_observer.experiments.offline import TrustedFixtureExecutor, build_fixture, operation
from perennial_observer.experiments.service import ExperimentService
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from perennial_agent import (
    AgentSDK,
    Completion,
    DatabaseConfig,
    GenerationHooks,
    MemoryConfig,
    SDKConfig,
    ToolResult,
    ToolSpec,
)
from perennial_agent.config import EndpointConfig
from perennial_agent.providers import build_chat_model
from perennial_agent.tools import Arguments

from .assurance import build_assurance

HERE = Path(__file__).resolve().parent
SDK_ROOT = HERE.parent
DATA = HERE / "data"
SYSTEM = (
    "You serialize the output of a trusted invoice extraction tool. Call read_invoice once. "
    "Then return only a JSON object with exactly name (string) and total (integer), copying "
    "the tool result exactly. No markdown, commentary, extra fields or transformations."
)


def save_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    # On Windows an atomic replace can fail while another thread holds a read handle to
    # the destination. Retrying briefly is the correct durable behavior: the temporary
    # file already contains the complete document.
    for attempt in range(50):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(min(0.05, 0.005 * (attempt + 1)))


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def repository_state(root: Path) -> dict:
    """Also fingerprint source bytes when a sibling is not a Git checkout."""
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    files = sorted(path for path in (root / "src").rglob("*")
                   if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")
    files += [root / "pyproject.toml"]
    body = {str(p.relative_to(root)).replace("\\", "/"): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files if p.is_file()}
    return {"commit": result.stdout.strip() if result.returncode == 0 else None,
            "source_sha256": hashlib.sha256(canonical_bytes(body)).hexdigest(), "files": body}


def retain_inputs(root: Path, summary: dict, configured) -> None:
    directory = root / "inputs"
    directory.mkdir()
    for name, state in summary["repositories"].items():
        with zipfile.ZipFile(directory / (name + ".zip"), "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in state["files"]:
                archive.write(SDK_ROOT.parent / name / relative, relative)
    with zipfile.ZipFile(directory / "local_testing.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(HERE.glob("*.py")):
            archive.write(path, path.name)
    contracts = SDK_ROOT.parent / "perennial-observer/vendor/perennial_authorization_contracts-1.2.0-py3-none-any.whl"
    (directory / contracts.name).write_bytes(contracts.read_bytes())
    save_json(directory / "dependencies.json", {
        "python": os.sys.version,
        "packages": {dist.metadata["Name"]: dist.version for dist in importlib.metadata.distributions()},
        "contracts_wheel_sha256": hashlib.sha256(contracts.read_bytes()).hexdigest(),
    })
    save_json(directory / "binding.json", {
        "system_prompt": SYSTEM, "model": summary["model"], "api_style": configured.api_style if configured else "scripted",
        "provider_options": configured.extra_body if configured else {}, "stream": False,
        "max_output_tokens": 1024, "max_steps": 3, "history_search": False,
        "tools": {"read_invoice": EmptyArguments.model_json_schema()},
        "skills": [], "mcp_servers": [], "purpose": "evaluation_trial", "generation_depth": 1,
        "credential_reference": "MODEL_API_KEY (not captured)",
        "environment_scope": "Only fixture MODE is snapshotted; host environment is not archived.",
    })


def endpoint() -> EndpointConfig:
    # Environment wins. Never dump dotenv or SDKConfig: both contain secrets.
    load_dotenv(SDK_ROOT / ".env", override=False)
    load_dotenv(HERE / ".env", override=False)
    missing = [key for key in ("MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY") if not os.getenv(key)]
    if missing:
        raise ValueError("Missing model configuration: " + ", ".join(missing))
    style = os.getenv("MODEL_API_STYLE", "chat")
    effort = os.getenv("LOCAL_TEST_REASONING_EFFORT", "none")
    options = ({"reasoning_effort": effort} if style == "chat" else {"reasoning": {"effort": effort}}) if effort else {}
    return EndpointConfig(
        base_url=os.environ["MODEL_BASE_URL"], model=os.environ["MODEL_NAME"],
        api_key=SecretStr(os.environ["MODEL_API_KEY"]),
        api_style=style, stream=False, retries=0, extra_body=options,
        timeout_seconds=90, max_generation_seconds=90,
    )


class NoIndex:
    infrastructure_identity = "local-testing.no-search"

    async def initialize(self):
        pass

    async def close(self):
        pass


class NoEmbeddings:
    infrastructure_identity = "local-testing.no-embeddings"

    async def embed(self, texts):
        raise RuntimeError("Embeddings are disabled in this application")


class EmptyArguments(Arguments):
    """Read the one invoice assigned to this isolated trial; accepts no parameters."""


class CaptureGap(BaseModel):
    """Explicit retained evidence that one effective-input capture is unproven."""

    model_config = ConfigDict(extra="forbid")
    generation_id: str = Field(min_length=1, description="Physical attempt without a capture.")
    reason: str = Field(min_length=1, max_length=200, description="Safe bounded gap reason.")


class ScriptedModel:
    """Offline integration test model; never selected implicitly in live mode."""
    instances: list = []

    def __init__(self) -> None:
        self.closed = False
        ScriptedModel.instances.append(self)

    async def close(self) -> None:
        self.closed = True

    async def complete(self, messages, *, tools=None, max_output_tokens=1000, summarizing=False):
        results = [m for m in messages if m.get("role") == "tool"]
        if results:
            return Completion(results[-1]["content"], usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        return Completion("", tool_calls=[{"id": "invoice-call", "type": "function",
                                           "function": {"name": "read_invoice", "arguments": "{}"}}])


class ProcessPaths:
    """Resolve existing Windows short names for CreateProcess's cwd path limit."""
    def __init__(self, provider):
        self.provider = provider

    def __getattr__(self, name):
        return getattr(self.provider, name)

    def environment_path(self, environment):
        path = self.provider.environment_path(environment)
        if os.name == "nt":
            import ctypes
            buffer = ctypes.create_unicode_buffer(32768)
            if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer)):
                raise OSError("Cannot resolve Windows subprocess working directory")
            if len(buffer.value) >= 248:
                raise OSError("Windows short filenames are required for this nested local fixture")
            return Path(buffer.value)
        return path


class LiveExecutor(TrustedFixtureExecutor):
    def __init__(self, fixture, root: Path, summary: dict, *, offline: bool):
        super().__init__(fixture.db.store, fixture.artifacts, fixture.registry, fixture.snapshots,
                         ProcessPaths(fixture.provider))
        self.fixture, self.root, self.summary, self.offline = fixture, root, summary, offline
        self.model_endpoint = None if offline else endpoint()

    async def execute(self, context, request):
        try:
            return await self._execute(context, request)
        except Exception as exc:
            save_json(self.root / (request.trial_id + "-error.json"), {
                "type": type(exc).__name__,
                "status_code": getattr(exc, "status_code", None),
                "frames": [{"file": frame.filename, "line": frame.lineno, "function": frame.name}
                           for frame in traceback.extract_tb(exc.__traceback__)],
            })
            raise

    async def _execute(self, context, request):
        started = time.monotonic()
        # The real observer restores independent filesystem namespaces and applies
        # the exact retained candidate source, including the intentional base bug.
        extracted = await super().execute(context, request)
        if extracted.terminal_state != "completed":
            return extracted
        directory = self.root / "agents" / request.trial_id
        directory.mkdir(parents=True, exist_ok=True)
        conversation = "invoice-" + request.trial_id
        environment_id = extracted.environment.environment_id
        run_link = RunLink(environment_id=environment_id, conversation_id=conversation,
                           experiment_id=request.experiment_id, trial_id=request.trial_id,
                           case_id=request.case.case_id)
        local_context = context.model_copy(update={"run": run_link})
        host_context = self.fixture.context.model_copy(update={"run": run_link})
        purposes = PurposeRegistry(self.store)
        await purposes.register(host_context, PurposeRecord(run=run_link, purpose="evaluation_trial",
                                                      generation_depth=1, profile_revision="local-testing-v1"))
        # Effective inputs are recorded through the observer's recording facade, which
        # writes an Observation plus typed `input` records. The authoritative assurance
        # capture source reads exactly that shape; it cannot read a flat app-only row.
        self.registry.register(
            "perennial.effective_request", 1, EffectiveRequest,
            "Effective SDK input captured by the local integration host",
            "local-testing-recording-v1")
        self.registry.register(
            "perennial.capture_gap", 1, CaptureGap,
            "Explicit capture gap for one physical generation attempt",
            "local-testing-recording-v1")
        recording = RecordingService(self.store, self.registry, self.artifacts, self.snapshots,
                                     integration_revision="local-testing-recording-v1")

        async def resolve(_request):
            return local_context

        async def capture_attempt(request) -> dict:
            """Record one physical attempt's effective input, or an explicit gap."""
            run = run_link.model_copy(update={"conversation_id": request.conversation_id,
                                              "run_id": request.run_id})
            attempt_context = host_context.model_copy(update={
                "run": run, "operation_id": "capture:" + request.generation_id,
                "idempotency_key": "capture:" + request.generation_id})
            try:
                async with asyncio.timeout(2.0):
                    purpose = await purposes.lookup(context.actor.owner_id, run)
                    model_payload = EffectiveRequest(
                        generation_id=request.generation_id, run=run,
                        configured_model=request.configured_model,
                        configured_endpoint=request.configured_endpoint,
                        adapter=request.adapter,
                        messages=tuple(request.messages),
                        tools=None if request.tools is None else tuple(request.tools),
                        provider_options=request.provider_options,
                        max_output_tokens=request.max_output_tokens,
                        estimated_input_tokens=request.estimated_input_tokens,
                        attempt=request.attempt,
                        purpose=purpose.purpose if purpose else "unknown")
                    payload = self.registry.payload("perennial.effective_request", 1, model_payload)
                    observation = await recording.begin_observation(attempt_context, "pre_turn")
                    receipt = await recording.record_input(
                        attempt_context, observation.observation_id, payload)
                return {"observer_capture": "recorded", "artifact_id": receipt.artifact.artifact_id}
            except Exception:
                # Best-effort capture must never reject a generation, but the gap is
                # retained so strict assurance can see that this attempt is unproven.
                try:
                    async with asyncio.timeout(0.5):
                        observation = await recording.begin_observation(attempt_context, "pre_turn")
                        await recording.record_gap(
                            attempt_context, observation.observation_id,
                            self.registry.payload("perennial.capture_gap", 1, CaptureGap(
                                generation_id=request.generation_id,
                                reason="effective_request_recording_unconfirmed")))
                except Exception:
                    pass
                return {"observer_capture": "unconfirmed"}

        hooks = GenerationHooks(before_generation=capture_attempt, timeout_seconds=3.0)

        tool_used = False

        async def read_invoice(arguments, controller):
            nonlocal tool_used
            tool_used = True
            return ToolResult(json.dumps(extracted.output))

        base = SDKConfig()
        config = base.model_copy(update={
            "database": DatabaseConfig(url=f"sqlite:///{directory / 'sdk.db'}", auto_migrate=True),
            "memory": MemoryConfig(history_search=False, embedding_workers=0),
            "model": self.model_endpoint or base.model,
            "agent": base.agent.model_copy(update={"system_prompt": SYSTEM, "max_steps": 3,
                                                    "max_output_tokens": 1024, "max_tool_calls_per_response": 1}),
            "archive": base.archive.model_copy(update={"directory": str(directory / "archive")}),
            "attachments": base.attachments.model_copy(update={"directory": str(directory / "attachments")}),
        })
        events = []
        publication: dict = {}
        model = ScriptedModel() if self.offline else build_chat_model(config.model)
        if not self.offline:
            async def provider_diagnostic(response):
                if response.status_code >= 400:
                    await response.aread()
                    try:
                        error = response.json().get("error", {})
                    except ValueError:
                        error = {}
                    key = self.model_endpoint.api_key.get_secret_value()
                    save_json(directory / "provider-error.json", {
                        "status": response.status_code,
                        **{name: str(error.get(name, "")).replace(key, "[REDACTED]")[:500]
                           for name in ("code", "type", "param", "message")},
                    })
            model.client.event_hooks["response"].append(provider_diagnostic)
        try:
            async with AgentSDK(
                config, partition="local-testing", profile_revision="local-testing-v1",
                tools=[ToolSpec(name="read_invoice", description="Read this trial's invoice extraction.",
                                arguments=EmptyArguments, handler=read_invoice)],
                default_tools=frozenset(),
                model=model,
                index=NoIndex(), embedder=NoEmbeddings(), generation_hooks=hooks,
            ) as sdk:
                owner_scope = sdk.as_owner(context.actor.owner_id)
                result = await asyncio.wait_for(
                    owner_scope.run(
                        conversation, "Read the invoice with read_invoice and return its exact JSON.",
                        request_id=request.trial_id), timeout=240)
                # The run has returned, so this trial's producers are quiesced. Publish its
                # durable event intents through the public scope, then read through the
                # committed cursor. Never rely on the one read that happened before the
                # scheduler's next tick.
                published = await owner_scope.flush_events(conversation, timeout_seconds=5.0,
                                                           max_batches=10)
                publication = {
                    "published_count": published.published_count,
                    "pending_count": published.pending_count,
                    "delayed_count": published.delayed_count,
                    "drained": published.drained,
                    "event_cursor": published.event_cursor,
                    "reason": published.reason,
                    "confirmed": published.confirmed,
                }
                cursor = 0
                while True:
                    page = await owner_scope.read_events(conversation, cursor, limit=1000)
                    events.extend(page.events)
                    if not page.events or page.next_cursor == cursor:
                        break
                    cursor = page.next_cursor

                async def owner_resolver(environment, conversation_id):
                    if environment != environment_id or conversation_id != conversation:
                        raise PermissionError("Unexpected SDK feed identity")
                    return context.actor.owner_id

                bridge = SDKFeedBridge(self.store, purposes, owner_resolver)
                reader = PerennialEventReader(sdk)
                while await bridge.ingest(host_context, "feed-" + request.trial_id, environment_id,
                                          reader, limit=1000):
                    pass
        finally:
            # Live adapters constructed here are injected into the SDK, which correctly
            # treats them as caller-owned. This owner must close them on success, provider
            # rejection, cancellation and capture/finalization failure alike.
            closer = getattr(model, "close", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:
                    pass
        attempts = [e.data for e in events if e.kind == "model.usage.recorded" and e.data.get("model_invoked")]
        usage = {key: (sum(e[key] for e in attempts) if attempts and all(e.get(key) is not None for e in attempts) else None)
                 for key in ("input_tokens", "output_tokens", "total_tokens")}
        try:
            output = json.loads(result.content)
        except (ValueError, TypeError):
            output = None
        trace = {"trial_id": request.trial_id, "case_id": request.case.case_id,
                 "candidate_id": request.candidate.candidate_id, "replicate_index": request.replicate_index,
                 "replicates_total": request.plan.repetitions, "conversation_id": conversation,
                 "run_id": result.run_id, "environment_id": environment_id,
                 "sdk_status": result.status, "sdk_reason": result.reason, "tool_used": tool_used,
                 "output": output, "raw_output": result.content, "model_calls": len(attempts), **usage,
                 "publication": publication,
                 "events": [{"id": e.id, "uid": e.uid, "run_id": e.run_id,
                             "kind": e.kind, "data": e.data} for e in events]}
        save_json(directory / "trace.json", trace)
        self.summary["trials"].append({key: value for key, value in trace.items() if key != "events"})
        save_json(self.root / "summary.json", self.summary)
        final = extracted.model_copy(update={
            "output": output, "terminal_state": "completed" if result.status == "completed" and tool_used else "invalid",
            "failure_category": None if result.status == "completed" and tool_used else "sdk_incomplete_or_tool_unused",
            "child_runs": (run_link.model_copy(update={"run_id": result.run_id}),),
            "usage": Usage(model_calls=len(attempts), wall_seconds=time.monotonic() - started,
                           input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"]),
        })
        save_json(directory / "outcome.json", final.model_dump(mode="json"))
        return final

    async def reconcile(self, context, request):
        path = self.root / "agents" / request.trial_id / "outcome.json"
        return TrialOutcome.model_validate(read_json(path)) if path.is_file() else None


async def run_experiment(root: Path, *, repetitions=2, offline=False) -> dict:
    if not 1 <= repetitions <= 4:
        raise ValueError("Repetitions must be between 1 and 4")
    configured = None if offline else endpoint()  # fail before creating any work
    summary = {"run_id": root.name, "state": "running", "mode": "offline" if offline else "live",
               "created_at": datetime.now(UTC).isoformat(), "model": "scripted" if offline else configured.model,
               "repetitions": repetitions, "planned_trials": 4 * repetitions, "trials": [],
               "deliberate_baseline_bug": True,
               "repositories": {name: repository_state(SDK_ROOT.parent / name) for name in
                                ("perennial-agent-sdk", "perennial-observer", "perennial-authorization")},
               "app_sha256": hashlib.sha256(await asyncio.to_thread(Path(__file__).read_bytes)).hexdigest()}
    save_json(root / "summary.json", summary)
    await asyncio.to_thread(retain_inputs, root, summary, configured)
    fixture = None
    assurance_service = None
    try:
        fixture = await build_fixture(root / "experiment", repetitions=repetitions, include_test=False,
                                      max_model_calls=64, max_parallel_trials=2)
        # One authoritative assurance implementation: the observer's. The app supplies
        # only trusted attempt/publication adapters and binds the policy before any trial
        # is scheduled. A flat app-format policy/assessment is not acceptable.
        assurance_service = build_assurance(fixture.db.store, fixture.artifacts, root)
        requirements = AssuranceRequirements(
            policy_revision="local-testing-assurance-v1",
            effective_inputs="required", terminal_events="required",
            capture_revision="local-testing-recording-v1",
            provider_revision="local-testing-retained-receipts-v1")
        binding = await assurance_service.bind(fixture.context, fixture.plan.experiment_id, requirements)
        summary["assurance_requirements"] = requirements.model_dump(mode="json")
        summary["assurance_policy"] = {"policy_sha256": binding.policy_sha256,
                                       "policy_revision": requirements.policy_revision,
                                       "policy_id": binding.policy_id}
        service = ExperimentService(
            fixture.db.store, fixture.artifacts, fixture.registry,
            ledger=fixture.service.ledger,
            execution_mode_validator=fixture.service.execution_mode_validator,
            migration_validator=fixture.service.migration_validator,
            assurance=assurance_service)
        executor = LiveExecutor(fixture, root, summary, offline=offline)
        runner = TrialRunner(service, executor, ExactOutputEvaluator(fixture.artifacts, fixture.registry))
        await service.start(operation(fixture.context, "evaluate-live"), fixture.plan.experiment_id,
                            ("baseline", "candidate-fixed"))
        rows = await runner.run_pending(fixture.context, fixture.plan.experiment_id)
        if any(row.state not in ("completed", "failed", "invalid", "cancelled") for row in rows):
            raise RuntimeError("Some trial outcomes need reconciliation; no comparison was promoted")
        report = await service.compare(operation(fixture.context, "compare-live"),
                                       fixture.plan.experiment_id, "baseline", "candidate-fixed")
        save_json(root / "comparison.json", report.model_dump(mode="json"))
        summary["phase"] = "finalizing_observation"
        summary.update(state="evaluated", comparison=report.model_dump(mode="json"),
                       baseline_sha256=content_digest(fixture.plan.baseline),
                       experiment_id=fixture.plan.experiment_id,
                       observation_id=fixture.observation_id,
                       snapshot_ids=[ref.snapshot_id for ref in fixture.plan.baseline.snapshots],
                       model_calls=sum(t["model_calls"] for t in summary["trials"]))
        # The typed comparison report is the authority for presentation. Quality scores
        # remain visible even when required assurance is not complete.
        assessment_ids = tuple(report.assurance_assessment_ids)
        assessments = [await assurance_service.get_assessment(fixture.context, assessment_id)
                       for assessment_id in assessment_ids]
        summary["assurance"] = {
            "status": report.assurance_status,
            "effective_inputs": report.assurance_effective_inputs,
            "terminal_events": report.assurance_terminal_events,
            "policy_declared": bool(report.assurance_policy_sha256),
            "policy_sha256": report.assurance_policy_sha256,
            "policy_revision": report.assurance_policy_revision,
            "blockers": list(report.assurance_blockers),
            "reasons": sorted({reason for assessment in assessments
                               for reason in assessment.reasons}),
            "assessment_ids": list(assessment_ids),
            "assessment_artifact": (assessments[0].assessment_artifact.model_dump(mode="json")
                                    if assessments else None),
            "counts": ([{"expected": assessment.expected_captures,
                         "captured": assessment.captured,
                         "gaps": assessment.gaps} for assessment in assessments]),
        }
        save_json(root / "summary.json", summary)
    except BaseException as exc:
        summary.update(state="interrupted" if isinstance(exc, asyncio.CancelledError) else "failed",
                       error=type(exc).__name__ + ": execution did not finish; inspect local traces.")
        save_json(root / "summary.json", summary)
        raise
    finally:
        if fixture is not None:
            await fixture.db.dispose()
    save_json(root / "summary.json", summary)
    return summary
