"""Strict experiment assurance for the local lab.

The SDK's generation hooks are best effort: a capture can be skipped by a timeout or a
crash. That is fine for telemetry and unacceptable as proof that a review has the exact
effective inputs. This module binds explicit, immutable requirements to an experiment and
assesses the retained generation ledger and captures against them. Identity matching is by
physical generation ID, never by a count such as ``2 * trials``.
"""
from __future__ import annotations

import hashlib
from typing import Any, Literal

from continuum_observer.contracts import ArtifactRef, OperationContext, canonical_bytes, content_digest
from pydantic import BaseModel, ConfigDict, Field, model_validator

POLICY_REVISION = "local-testing-assurance-v1"


class AssuranceRequirements(BaseModel):
    """Trusted host policy. Missing dimensions are declared, never assumed."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    effective_inputs: Literal["required", "optional", "not_applicable"] = "required"
    terminal_events: Literal["required", "optional", "not_applicable"] = "required"
    policy_revision: str = Field(default=POLICY_REVISION, min_length=1, max_length=120)
    not_applicable_reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _describe_not_applicable(self) -> AssuranceRequirements:
        if "not_applicable" in (self.effective_inputs, self.terminal_events):
            if not (self.not_applicable_reason or "").strip():
                raise ValueError("not_applicable assurance requirements need an explicit reason")
        return self


class TrialAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trial_id: str
    conversation_id: str
    run_id: str | None
    environment_id: str
    expected_generation_ids: list[str]
    captured_generation_ids: list[str]
    missing_generation_ids: list[str]
    duplicate_generation_ids: list[str]
    mismatched_generation_ids: list[str]
    gap_references: list[str]
    publication_status: dict[str, Any]
    final_cursor: int
    ingestion_cursor: str | None
    status: Literal["complete", "incomplete", "unknown", "not_applicable"]
    reasons: list[str]


class AssuranceAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_revision: str
    requirements: AssuranceRequirements
    status: Literal["complete", "incomplete", "unknown", "not_applicable"]
    trials: list[TrialAssessment]
    counts: dict[str, int]
    reasons: list[str]
    assessment_sha256: str = ""
    evidence: ArtifactRef | None = None


def _generation_ids(events: list[dict[str, Any]]) -> list[str]:
    """Physical attempt identities. ``started`` already covers failed attempts too."""
    identifiers = []
    for event in events:
        if event.get("kind") == "model.generation.started":
            generation = (event.get("data") or {}).get("generation_id")
            if isinstance(generation, str) and generation:
                identifiers.append(generation)
    return identifiers


async def _capture_index(store, artifacts, owner_id: str) -> dict[tuple[str, str | None], list[str]]:
    """Map (conversation, run) to the physical generation IDs actually captured."""
    index: dict[tuple[str, str | None], list[str]] = {}
    records = await store.list("observation_records", owner_id, limit=10000)
    for record in records:
        if record.data.get("record_kind") != "effective_request":
            continue
        run = record.data.get("run") or {}
        payload_ref = record.data.get("payload")
        if not isinstance(payload_ref, dict):
            continue
        try:
            ref = ArtifactRef.model_validate(payload_ref)
            body = await artifacts.get(owner_id, ref)
            payload = __import__("json").loads(body.decode("utf-8"))
            values = payload.get("values") if isinstance(payload, dict) else None
            generation = (values or payload).get("generation_id") if isinstance(values or payload, dict) else None
        except Exception:
            generation = None
        key = (str(run.get("conversation_id")), run.get("run_id"))
        if isinstance(generation, str):
            index.setdefault(key, []).append(generation)
    return index


async def _gap_events(store, owner_id: str, environment_id: str) -> dict[str, list[str]]:
    gaps: dict[str, list[str]] = {}
    try:
        page = await store.read_events(owner_id, kinds=("capture.gap",), limit=500)
    except Exception:
        return gaps
    for event in page.get("events", []):
        payload = event.get("payload") or {}
        if payload.get("environment_id") not in (None, environment_id):
            continue
        gaps.setdefault(str(event.get("subject_id")), []).append(
            str(payload.get("reason") or "capture_gap"))
    return gaps


async def _ingestion_cursor(store, owner_id: str, trial_id: str) -> str | None:
    try:
        record = await store.get("feed_checkpoints", owner_id, "feed-" + trial_id)
    except Exception:
        return None
    cursor = record.data.get("cursor")
    return cursor if isinstance(cursor, str) else None


async def bind(store, context: OperationContext, experiment_id: str,
               requirements: AssuranceRequirements) -> dict[str, Any]:
    """Persist the immutable policy before scheduling; changes conflict."""
    owner = context.actor.owner_id
    policy_id = "assurance-policy-" + content_digest(
        {"owner": owner, "experiment": experiment_id, "revision": requirements.policy_revision})
    data = {"experiment_id": experiment_id, **requirements.model_dump(mode="json")}
    try:
        existing = await store.get("assurance_policies", owner, policy_id)
    except Exception:
        existing = None
    if existing is not None:
        if existing.data != data:
            raise ValueError("Assurance policy for this experiment already changed")
        return existing.data
    await store.create("assurance_policies", owner, policy_id, data,
                       idempotency_key=policy_id)
    return data


async def assess(store, artifacts, context: OperationContext, *,
                 requirements: AssuranceRequirements, experiment_id: str,
                 traces: list[dict[str, Any]], publications: dict[str, dict[str, Any]],
                 ) -> AssuranceAssessment:
    """Reconcile the retained generation ledger, captures, gaps and publication boundary."""
    owner = context.actor.owner_id
    captures = await _capture_index(store, artifacts, owner)
    trials: list[TrialAssessment] = []
    for trace in traces:
        trial_id = str(trace.get("trial_id"))
        conversation = str(trace.get("conversation_id"))
        run_id = trace.get("run_id")
        environment = str(trace.get("environment_id"))
        expected = sorted(set(_generation_ids(list(trace.get("events") or []))))
        sampled = _generation_ids(list(trace.get("events") or []))
        duplicates = sorted({value for value in sampled if sampled.count(value) > 1})
        captured = sorted(set(captures.get((conversation, run_id), [])))
        missing = sorted(set(expected) - set(captured))
        mismatched = sorted(set(captured) - set(expected))
        gaps = await _gap_events(store, owner, environment)
        gap_references = sorted({gap for value in expected for gap in gaps.get(value, [])})
        publication = dict(publications.get(conversation) or {})
        cursor = int(publication.get("event_cursor") or 0)
        ingestion = await _ingestion_cursor(store, owner, trial_id)
        reasons: list[str] = []

        if requirements.effective_inputs == "not_applicable":
            status: Literal["complete", "incomplete", "unknown", "not_applicable"] = "not_applicable"
            reasons.append("effective inputs are explicitly not applicable under policy")
        elif not expected and int(trace.get("model_calls") or 0) == 0:
            status = "not_applicable"
            reasons.append("no model generation was attempted for this trial")
        elif not expected:
            status = "unknown"
            reasons.append("model attempts are not durably enumerable for this trial")
        else:
            if missing:
                reasons.append("captured generation identity is missing: " + ", ".join(missing))
            if mismatched:
                reasons.append("captured generation identity is unexpected: " + ", ".join(mismatched))
            if duplicates:
                reasons.append("duplicate generation identity observed: " + ", ".join(duplicates))
            if gap_references:
                reasons.append("capture gap references: " + ", ".join(gap_references))
            status = "incomplete" if reasons else "complete"

        if requirements.terminal_events == "required" and not publication.get("drained", False):
            status = "incomplete" if status != "not_applicable" else status
            reasons.append("durable publication is not drained: "
                           + str(publication.get("reason") or "unknown"))
        trials.append(TrialAssessment(
            trial_id=trial_id, conversation_id=conversation, run_id=run_id,
            environment_id=environment, expected_generation_ids=expected,
            captured_generation_ids=captured, missing_generation_ids=missing,
            duplicate_generation_ids=duplicates, mismatched_generation_ids=mismatched,
            gap_references=gap_references, publication_status=publication,
            final_cursor=cursor, ingestion_cursor=ingestion,
            status=status, reasons=reasons))

    if requirements.effective_inputs == "not_applicable" and requirements.terminal_events == "not_applicable":
        overall: Literal["complete", "incomplete", "unknown", "not_applicable"] = "not_applicable"
    elif any(trial.status == "incomplete" for trial in trials):
        overall = "incomplete"
    elif any(trial.status == "unknown" for trial in trials):
        overall = "unknown"
    elif all(trial.status == "not_applicable" for trial in trials) and trials:
        overall = "not_applicable"
    else:
        overall = "complete" if trials else "unknown"

    counts = {
        "trials": len(trials),
        "complete": sum(trial.status == "complete" for trial in trials),
        "incomplete": sum(trial.status == "incomplete" for trial in trials),
        "unknown": sum(trial.status == "unknown" for trial in trials),
        "not_applicable": sum(trial.status == "not_applicable" for trial in trials),
        "expected_generations": sum(len(trial.expected_generation_ids) for trial in trials),
        "captured_generations": sum(len(trial.captured_generation_ids) for trial in trials),
    }
    reasons = sorted({reason for trial in trials for reason in trial.reasons})
    payload = AssuranceAssessment(
        policy_revision=requirements.policy_revision, requirements=requirements,
        status=overall, trials=trials, counts=counts, reasons=reasons)
    body = content_digest(payload.model_dump(mode="json"))
    payload = payload.model_copy(update={"assessment_sha256": body})
    artifact = await artifacts.put(context, canonical_bytes(payload.model_dump(mode="json")),
                                   "application/json")
    payload = payload.model_copy(update={"evidence": artifact})
    assessment_id = "assurance-assessment-" + body
    data = payload.model_dump(mode="json")
    try:
        existing = await store.get("assurance_assessments", owner, assessment_id)
    except Exception:
        existing = None
    if existing is None:
        await store.create("assurance_assessments", owner, assessment_id,
                           {"experiment_id": experiment_id, **data}, idempotency_key=assessment_id)
    # Re-assessment generates a new digest/report; it never mutates an existing one.
    return payload


def digest_of(value: Any) -> str:
    import json
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
