# Admission queues

Admission is optional. The durable SQL run remains the source of truth; no broker
or second work ledger is required. Redis coordinates short admission waits per
endpoint and adapts capacity to the provider. Long waits become a durable
`awaiting_generation_gate` pause and release the worker.

Install `continuum-agent-sdk[admission]` and configure:

```python
from pydantic import SecretStr
from continuum_agent import AdmissionConfig, SDKConfig

config = SDKConfig(admission=AdmissionConfig(
    redis_url=SecretStr("redis://localhost:6379/0"),
    namespace="my-application", busy_threshold_seconds=120,
    rate_limit_requeues=3,
))
```

For local development of the bundled plan's limiter changes, install the sibling
repository with `pip install -e "C:\git projects\rate_limiter"` (version 0.3).
Redis is required once enabled: an unavailable coordinator defers generation and
never allows an ungated request through.

## Fair ordering between owners

Admission is fair by owner by default (`AdmissionConfig.fair_by_owner=True`). The
limiter serves owners round-robin and keeps first-in-first-out within one owner, so an
owner with ten queued generations does not put a new owner eleventh. The SDK derives a
tenant from the conversation's owner as `sha256(namespace + "\0" + owner_id)[:32]`; the
raw owner ID never reaches Redis. Embedding requests carry no tenant and share the
default embedding queue.

Set `fair_by_owner=False` (or `ADMISSION_FAIR_BY_OWNER=false`) to pass no tenant and
restore plain first-in-first-out. This is a behavior switch, not a legacy path.
Fairness is by request count; token or plan weighting is out of scope. **Position**
under fair ordering means the number of jobs that would be admitted before this one,
not the number that arrived earlier, so every position and ETA surface reflects the
fair order.

Each endpoint has its own `rpm`, `tpm`, `rpd` and optional `queue_key`. Unset limits
select adaptive mode. The default key combines the normalized URL and model. An
explicit key can group models or split API-key pools; endpoints sharing a key must
have identical limits. Credentials, query strings and fragments are removed from
keys before use in SDK events and logs. Embeddings use standard priority and emit
no queue events.

The pre-generation hook runs before admission. A request estimates input plus its
output reservation. Success feedback uses only provider-reported token counts.
A 429 releases the lease, reports Retry-After and requeues at the front; after the
initial request and the configured number of requeues it defers durably. Errors
and cancellation settle the acquired lease. A refusing hook acquires no slot.

`AdmissionGate`, `AdmissionRequest`, `AdmissionLease`, `AdmissionOutcome`,
`AdmissionEstimate`, and `QueueStats` define the custom-backend contract. Gates
raise `AdmissionBusy(eta_seconds, queue_position)` or `AdmissionUnavailable` when
admission cannot proceed. SDK-created gates close with the SDK; injected gates
remain host-owned.

Only queue transitions enter SQL:

- `model.queue.entered`: generation ID, normalized queue key, first position and ETA.
- `model.queue.admitted`: generation ID, queue key and elapsed queue wait.

Uncontended admission emits neither. Live position updates remain in process,
appear in owner-scoped status, and reach an optional async `on_queue_update`
observer only when position changes and at most once per second per waiter.
Observers cannot change admission outcomes. Positions from existing Redis wait
polls add no round trips.

`await sdk.queue_stats()` reads per-key snapshots. Depth by lane, running count,
new-arrival ETA, cumulative `admitted_total`, target/effective rpm, cooldown and
backoff are available for dashboards. Compute throughput from successive
`admitted_total` values; deleting a limiter namespace resets its counters.
Growing depth with flat effective rpm indicates provider capacity is the limit.
Near-zero depth with idle agents indicates spare capacity. Compare queue wait,
running work and provider usage before adding hardware or endpoints.

The runnable offline [queue observer example](../examples/orchestration/h_admission_queue.py)
uses a custom gate. Replace it with `AdmissionConfig` above for Redis coordination.
