# Observability

Install `perennial-agent-sdk[otel]` for the OpenTelemetry API. The host installs the
OpenTelemetry SDK and exporters and configures providers before starting the agent:

```python
from opentelemetry import trace, metrics
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.metrics import MeterProvider

# Attach your span processors and metric readers/exporters to these providers.
trace.set_tracer_provider(TracerProvider())
metrics.set_meter_provider(MeterProvider())
```

The instrumentation scope is `perennial_agent`, version `0.1.0`. Importing the SDK
never imports OpenTelemetry. With the API absent, instrumentation is a no-op. Exporter
or instrumentation failures never alter an agent outcome. No exporters are bundled.

## Spans

| Name | Scope |
| --- | --- |
| `agent.run` | One leased run/resume invocation, including its resting outcome |
| `agent.generation` | One lifecycle attempt, including admission and summary requests |
| `agent.admission.wait` | Admission acquisition and any queue wait |
| `agent.tool.dispatch` | External dispatch and foreground handoff |
| `agent.tool.execute` | Actual supervised execution or an internal history/job tool |
| `agent.compaction` | Summary compaction attempt |
| `agent.archive.sweep` | Bounded archive sweep |

Attributes are allowlisted IDs, correlation IDs, normalized endpoint, model, kind,
counts, finish/resting outcome and error type. Context flows through asyncio tasks and
database threads. A resumed run is a new span; durable conversation/run/correlation
IDs relate it to earlier invocations. Exception recording is disabled: exception
messages and stack event payloads cannot accidentally export application content.
Prompts, tool arguments, outputs and owner IDs are never attached.

## Metrics

Names below have the prefix `perennial.agent.`. Durations are in seconds; archive
sizes are compressed bytes. Token counts come exclusively from provider-reported
usage. Missing usage creates no token measurement; estimates are never substituted.

| Name | Type | Labels |
| --- | --- | --- |
| `generations` | Counter | endpoint, kind, outcome |
| `tokens.input`, `.output`, `.total`, `.cached`, `.reasoning` | Counters | endpoint, kind |
| `generation.duration` | Histogram | endpoint, kind, outcome |
| `generation.first_token` | Histogram | endpoint |
| `queue.wait` | Histogram | queue_key |
| `queue.depth`, `.running`, `.effective_rpm` | Observable gauges | queue_key |
| `deferrals` | Counter | reason |
| `failovers` | Counter | none |
| `runs` | Counter | outcome, allowlisted pause reason, error type on failure |
| `compactions` | Counter | none |
| `lease_losses` | Counter | none |
| `archive.bytes`, `.segments` | Counters | stream |
| `event_listener.reconnects` | Counter | none |

Queue gauges read cached snapshots. One existing scheduler maintenance cycle refreshes
all configured queue keys; there is no polling task per queue and collectors perform
no network or database I/O. SDK shutdown removes its snapshots. Generation duration
includes hook/admission time; first-token latency includes connection and headers and
is emitted only for a stream with a content, reasoning or tool-call delta. Counters
are process observations, not a second durable billing or event ledger.

Never add conversation, owner, run or request IDs to metric labels. Configure a finite
set of endpoint/queue keys and use stable machine labels for host gate reasons.

## Capacity dashboard example

Use a top row for generation rate, error ratio, failovers and deferrals by reason;
a second row for queue depth, running count, effective RPM and p95 wait; a third for
p50/p95 generation duration, first-token latency and provider-reported input/output
rates. A storage row shows compactions, archived bytes/segments and listener reconnects.
A rising queue with saturated effective RPM suggests provider capacity; a low queue
with rising first-token latency suggests endpoint health. Use trace links and the
correlation ID for individual investigations instead of adding IDs to metric labels.
