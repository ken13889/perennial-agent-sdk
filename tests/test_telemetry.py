import importlib

import pytest

from perennial_agent import Completion, telemetry
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk


@pytest.fixture
def capture(monkeypatch):
    trace = pytest.importorskip("opentelemetry.trace")
    metrics = pytest.importorskip("opentelemetry.metrics")
    sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")
    sdk_metrics = pytest.importorskip("opentelemetry.sdk.metrics")
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = sdk_trace.TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter = sdk_metrics.MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(trace, "get_tracer", provider.get_tracer)
    monkeypatch.setattr(metrics, "get_meter", meter.get_meter)
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_api", None)
    monkeypatch.setattr(telemetry, "_instruments", {})
    monkeypatch.setattr(telemetry, "_queues", {})
    yield exporter, reader
    provider.shutdown()
    meter.shutdown()


def metric_points(reader):
    data = reader.get_metrics_data()
    return {
        metric.name: list(metric.data.data_points)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


async def test_span_tree_metrics_and_content_redaction(config, capture):
    exporter, reader = capture
    prompt = "PRIVATE_PROMPT_SENTINEL_5963"
    output = "PRIVATE_TOOL_SENTINEL_5963"

    async def execute(args, context):
        return output

    async with make_sdk(
        config,
        ScriptedModel(
            [
                tool_completion("run_command", {"command": prompt}, "call"),
                Completion("answer", usage={"prompt_tokens": 7, "completion_tokens": 3}),
            ]
        ),
        run_command=execute,
    ) as sdk:
        await sdk.as_owner("private-owner").run(
            "conversation", prompt, correlation_id="correlation"
        )
    spans = exporter.get_finished_spans()
    run = next(span for span in spans if span.name == "agent.run")
    generation = [span for span in spans if span.name == "agent.generation"]
    assert len(generation) == 2
    assert all(span.parent.span_id == run.context.span_id for span in generation)
    assert any(span.name == "agent.tool.execute" for span in spans)
    assert run.attributes["correlation_id"] == "correlation"
    assert all(span.attributes["correlation_id"] == "correlation" for span in generation)
    points = metric_points(reader)
    assert sum(p.value for p in points["perennial.agent.generations"]) == 2
    assert sum(p.value for p in points["perennial.agent.tokens.input"]) == 7
    assert sum(p.value for p in points["perennial.agent.tokens.output"]) == 3
    rendered = repr([(span.attributes, span.events) for span in spans]) + repr(points)
    assert prompt not in rendered and output not in rendered and "private-owner" not in rendered
    for values in points.values():
        assert all(
            not {"conversation_id", "run_id", "request_id", "owner_id"} & set(p.attributes)
            for p in values
        )


async def test_error_messages_not_exported(config, capture):
    exporter, reader = capture

    class Broken:
        async def complete(self, *args, **kwargs):
            raise ValueError("PRIVATE_ERROR_SENTINEL")

    async with make_sdk(config, Broken()) as sdk:
        with pytest.raises(ValueError):
            await sdk.as_owner("alice").run("error", "PRIVATE_PROMPT_SENTINEL")
    spans = exporter.get_finished_spans()
    assert any(span.attributes.get("error_type") == "ValueError" for span in spans)
    assert all(not span.events for span in spans)
    assert "PRIVATE_ERROR_SENTINEL" not in repr([(span.attributes, span.events) for span in spans])


def test_observable_queues_use_cached_snapshots_and_bounded_labels(capture):
    _, reader = capture
    assert telemetry.enabled()
    source = object()
    telemetry.queue_snapshots(
        source,
        [
            {
                "queue_key": "provider",
                "priority_depth": 2,
                "standard_depth": 4,
                "running_count": 3,
                "effective_rpm": 12,
                "owner_id": "SECRET",
            }
        ],
    )
    points = metric_points(reader)
    assert points["perennial.agent.queue.depth"][0].value == 6
    assert points["perennial.agent.queue.running"][0].value == 3
    assert points["perennial.agent.queue.effective_rpm"][0].value == 12
    assert dict(points["perennial.agent.queue.depth"][0].attributes) == {"queue_key": "provider"}
    telemetry.queue_snapshots(source, None)
    assert telemetry._queues == {}
    telemetry.event("model.generation.deferred", {"reason": "credit_required"})
    telemetry.event("model.endpoint.failover", {"private": "SECRET"})
    telemetry.count("archive.bytes", 42, stream="messages", owner_id="SECRET")
    telemetry.observe("queue.wait", 1, queue_key="provider", conversation_id="SECRET")
    telemetry.observe("generation.first_token", 0.1, endpoint="http://provider/v1")
    telemetry.count("bad", -1)
    points = metric_points(reader)
    assert points["perennial.agent.deferrals"][0].attributes["reason"] == "credit_required"
    assert "SECRET" not in repr(points)
    assert "perennial.agent.bad" not in points


async def test_package_absent_is_a_noop(config, monkeypatch):
    original = importlib.import_module

    def absent(name, *args, **kwargs):
        if name.startswith("opentelemetry"):
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(telemetry.importlib, "import_module", absent)
    monkeypatch.setattr(telemetry, "_initialized", False)
    monkeypatch.setattr(telemetry, "_api", None)
    assert not telemetry.enabled()
    telemetry.count("generations")
    telemetry.annotate(conversation_id="safe", prompt="SECRET")
    with telemetry.span("test", prompt="SECRET"):
        pass
    async with make_sdk(config, ScriptedModel([Completion("answer")])) as sdk:
        assert (await sdk.as_owner("alice").run("absent", "prompt")).content == "answer"


def test_instrumentation_failure_cannot_change_application_outcome(monkeypatch):
    def failure():
        raise RuntimeError("exporter failure")

    monkeypatch.setattr(telemetry, "_initialize", failure)
    assert not telemetry.enabled()
    telemetry.annotate(prompt="SECRET")
    telemetry.count("test")
    with pytest.raises(ValueError, match="original"), telemetry.span("test"):
        raise ValueError("original")
