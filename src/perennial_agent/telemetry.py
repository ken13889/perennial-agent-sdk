"""Optional OpenTelemetry API boundary. Content never enters instrumentation."""

from __future__ import annotations

import importlib
import inspect
import math
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")
_lock = threading.RLock()
_api: Any = None
_initialized = False
_instruments: dict[str, Any] = {}
_queues: dict[object, list[dict[str, Any]]] = {}
_SPAN_KEYS = frozenset(
    {
        "conversation_id",
        "run_id",
        "request_id",
        "generation_id",
        "correlation_id",
        "endpoint",
        "model",
        "kind",
        "outcome",
        "finish_reason",
        "reason",
        "error_type",
        "queue_key",
        "stream",
        "first_id",
        "last_id",
        "bytes",
        "attempt",
        "steps",
    }
)
_LABEL_KEYS = frozenset(
    {"endpoint", "kind", "outcome", "finish_reason", "reason", "error_type", "queue_key", "stream"}
)


def _initialize() -> Any:
    global _api, _initialized
    with _lock:
        if not _initialized:
            _initialized = True
            try:
                trace = importlib.import_module("opentelemetry.trace")
                metrics = importlib.import_module("opentelemetry.metrics")
                _api = (
                    trace.get_tracer("perennial_agent", "0.1.0"),
                    metrics.get_meter("perennial_agent", "0.1.0"),
                    trace,
                    metrics,
                )
                for field, suffix in [
                    ("depth", "depth"),
                    ("running_count", "running"),
                    ("effective_rpm", "effective_rpm"),
                ]:
                    _api[1].create_observable_gauge(
                        "perennial.agent.queue." + suffix, callbacks=[_queue_callback(field)]
                    )
            except ImportError:
                _api = None
        return _api


def enabled() -> bool:
    try:
        return _initialize() is not None
    except Exception:
        return False


def _safe(values: dict[str, Any], *, labels: bool = False) -> dict[str, Any]:
    allowed = _LABEL_KEYS if labels else _SPAN_KEYS
    return {
        key: value
        for key, value in values.items()
        if key in allowed and value is not None and isinstance(value, (str, int, float, bool))
    }


def annotate(**attributes: Any) -> None:
    try:
        api = _initialize()
        if api:
            span = api[2].get_current_span()
            for key, value in _safe(attributes).items():
                span.set_attribute(key, value)
    except Exception:
        pass


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[None]:
    context = None
    try:
        api = _initialize()
        if api:
            context = api[0].start_as_current_span(
                name,
                attributes=_safe(attributes),
                record_exception=False,
                set_status_on_exception=False,
            )
            context.__enter__()
    except Exception:
        context = None
    try:
        yield
    except BaseException as exc:
        annotate(error_type=type(exc).__name__, outcome="error")
        raise
    finally:
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except Exception:
                pass


def traced(
    name: str, *, fields: tuple[str, ...] = ()
) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Awaitable[T]]]:
    def decorate(fn: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        signature = inspect.signature(fn)

        @wraps(fn)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
            bound = signature.bind(*args, **kwargs)
            attributes = {key: bound.arguments[key] for key in fields if key in bound.arguments}
            with span(name, **attributes):
                if name == "agent.compaction":
                    count("compactions")
                try:
                    result = await fn(*args, **kwargs)
                except BaseException as exc:
                    if name == "agent.run":
                        count("runs", outcome="interrupted" if type(exc).__name__ == "CancelledError" else "failed",
                              error_type=type(exc).__name__)
                    raise
                if name == "agent.run":
                    reason = getattr(result, "reason", None)
                    if reason not in {
                        "awaiting_generation_gate",
                        "awaiting_usage_limit",
                        "awaiting_background_jobs",
                        "step_limit",
                        "context_limit",
                        "stalled",
                        "truncated",
                    }:
                        reason = None
                    outcome = getattr(result, "status", "unknown")
                    annotate(
                        outcome=outcome,
                        reason=reason,
                        run_id=getattr(result, "run_id", None),
                        steps=getattr(result, "steps", None),
                    )
                    count("runs", outcome=outcome, reason=reason)
                return result

        return wrapped

    return decorate


def _record(name: str, value: float, histogram: bool, attributes: dict[str, Any]) -> None:
    if not math.isfinite(value) or value < 0:
        return
    try:
        api = _initialize()
        if api is None:
            return
        with _lock:
            instrument = _instruments.get(name)
            if instrument is None:
                factory = api[1].create_histogram if histogram else api[1].create_counter
                instrument = factory("perennial.agent." + name)
                _instruments[name] = instrument
        operation = instrument.record if histogram else instrument.add
        operation(value, _safe(attributes, labels=True))
    except Exception:
        pass


def count(name: str, value: float = 1, **labels: Any) -> None:
    _record(name, value, False, labels)


def observe(name: str, value: float, **labels: Any) -> None:
    _record(name, value, True, labels)


def usage(record: Any) -> None:
    labels = {"endpoint": record.endpoint, "kind": record.kind, "outcome": record.status}
    count("generations", **labels)
    observe("generation.duration", record.elapsed_seconds, **labels)
    annotate(
        endpoint=record.endpoint,
        model=record.model,
        outcome=record.status,
        finish_reason=record.finish_reason
        if record.finish_reason in {"stop", "length", "tool_calls", "content_filter"}
        else "other",
        generation_id=record.generation_id,
        error_type=record.error_type,
    )
    if record.usage_source == "provider":
        for field in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
            "reasoning_tokens",
        ):
            value = getattr(record, field, None)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                count(
                    "tokens." + field.removesuffix("_tokens"),
                    value,
                    endpoint=record.endpoint,
                    kind=record.kind,
                )


def event(kind: str, data: dict[str, Any]) -> None:
    if kind == "model.generation.deferred":
        reason = data.get("reason")
        count(
            "deferrals",
            reason=reason
            if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_.-]{1,64}", reason)
            else "hook_error",
        )
    elif kind == "model.endpoint.failover":
        count("failovers")


def queue_snapshots(source: object, rows: list[dict[str, Any]] | None) -> None:
    with _lock:
        if rows is None:
            _queues.pop(source, None)
        else:
            _queues[source] = [
                {
                    key: row[key]
                    for key in (
                        "queue_key",
                        "priority_depth",
                        "standard_depth",
                        "running_count",
                        "effective_rpm",
                    )
                    if key in row
                }
                for row in rows
            ]


def _queue_callback(field: str) -> Callable[..., list[Any]]:
    def collect(*_: Any) -> list[Any]:
        with _lock:
            snapshots = {row["queue_key"]: row for rows in _queues.values() for row in rows}
        metrics = importlib.import_module("opentelemetry.metrics")
        return [
            metrics.Observation(
                row.get("priority_depth", 0) + row.get("standard_depth", 0)
                if field == "depth"
                else row[field],
                {"queue_key": key},
            )
            for key, row in snapshots.items()
            if field == "depth" or row.get(field) is not None
        ]

    return collect
