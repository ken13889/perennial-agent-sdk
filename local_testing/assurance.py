"""Trusted adapters that join the observer's authoritative assurance service.

There is exactly one assurance implementation: ``continuum_observer.capture.assurance``.
This module supplies the two host-injected adapters it requires. It never defines a
second policy or assessment format and never writes the observer's assurance tables.

* :class:`SdkAttemptSource` enumerates physical generation attempts from retained SDK
  attempt evidence. A count such as ``2 * trials`` is never used.
* :class:`RetainedPublicationProvider` proves the publication/ingestion boundary per
  selected conversation from retained public ``flush_events`` receipts plus the actual
  ingested event identities. Each conversation gets its own frontier, so one
  conversation's surplus events cannot certify another's shortfall.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from continuum_observer.capture.assurance import (
    AssuranceService,
    GenerationInventory,
    ObservationCaptureSource,
    PublicationEvidence,
    PublicationFrontier,
    PublicationScope,
)
from continuum_observer.contracts import OperationContext

ATTEMPT_KINDS = ("model.generation.started", "model.generation.failed",
                 "model.generation.completed", "model.usage.recorded")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _generation_ids(events: Sequence[Mapping[str, Any]]) -> set[str]:
    identifiers: set[str] = set()
    for event in events:
        if event.get("kind") not in ATTEMPT_KINDS:
            continue
        generation = (event.get("data") or {}).get("generation_id")
        if isinstance(generation, str) and generation:
            identifiers.add(generation)
    return identifiers


def _event_inventory(trace: Mapping[str, Any]) -> list[dict] | None:
    """Require the exact contiguous committed page set through the flush receipt."""
    cursor = (trace.get("publication") or {}).get("event_cursor")
    events = trace.get("events")
    if type(cursor) is not int or cursor < 0 or not isinstance(events, list):
        return None
    selected = []
    uids = set()
    for event in events:
        if not isinstance(event, dict) or type(event.get("id")) is not int:
            return None
        if event["id"] > cursor:
            continue
        uid = event.get("uid")
        if (event["id"] != len(selected) + 1 or not isinstance(uid, str) or not uid
                or uid in uids or "run_id" not in event):
            return None
        uids.add(uid)
        selected.append(event)
    return selected if len(selected) == cursor else None


class SdkAttemptSource:
    """Physical attempt enumeration from retained, app-recorded SDK event evidence.

    Each retained trace stores the complete committed event page set for one trial plus
    the publication receipt that proved it was drained at that boundary. That receipt is
    what makes the enumeration provable; without it the inventory is reported incomplete
    rather than guessed.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _trace(self, trial: Mapping[str, Any]) -> dict | None:
        trial_id = trial.get("trial_id")
        if not isinstance(trial_id, str):
            return None
        path = self.root / "agents" / trial_id / "trace.json"
        if not path.is_file():
            return None
        try:
            return read_json(path)
        except (OSError, ValueError):
            return None

    async def inventory(self, context: OperationContext,
                        trial: Mapping[str, Any]) -> GenerationInventory:
        trace = self._trace(trial)
        if trace is None:
            return GenerationInventory(
                generation_ids=(), complete=False, model_invoked=None,
                reason="no retained SDK attempt evidence exists for this trial")
        events = list(trace.get("events") or ())
        publication = dict(trace.get("publication") or {})
        drained = publication.get("drained") is True and publication.get("confirmed") is True
        drained = drained and _event_inventory(trace) is not None
        attempts = tuple(sorted(_generation_ids(events)))
        invoked = any(
            event.get("kind") == "model.usage.recorded"
            and (event.get("data") or {}).get("model_invoked")
            for event in events)
        if attempts:
            return GenerationInventory(
                generation_ids=attempts, complete=drained, model_invoked=True,
                reason=None if drained else "the retained event boundary was not proven drained")
        if trace.get("model_calls") == 0 and drained:
            # A proven no-model trial is honestly empty, not unknown.
            return GenerationInventory(generation_ids=(), complete=True, model_invoked=False,
                                       reason="the trial completed without a model invocation")
        return GenerationInventory(
            generation_ids=(), complete=False, model_invoked=True if invoked else None,
            reason="the retained attempt inventory cannot be proven complete")


class RetainedPublicationProvider:
    """Publication/ingestion proof per selected conversation from retained receipts.

    Each selected conversation gets its own frontier. The aggregate repeats the
    invariant sums the observer contract requires; the observer then evaluates every
    trial against the frontiers that cover it, so a surplus in one conversation can
    never hide a shortfall in another.
    """

    def __init__(self, root: Path, store) -> None:
        self.root = Path(root)
        self.store = store

    def _receipts(self) -> dict[tuple[str, str, str], list[dict]]:
        receipts: dict[tuple[str, str, str], list[dict]] = {}
        for path in sorted((self.root / "agents").glob("*/trace.json")):
            try:
                trace = read_json(path)
            except (OSError, ValueError):
                continue
            key = tuple(trace.get(name) for name in ("environment_id", "conversation_id", "run_id"))
            if all(isinstance(value, str) and value for value in key):
                receipts.setdefault(key, []).append(trace)
        return receipts

    async def _ingested(self, owner_id: str) -> dict[tuple[str, str, str], list[dict]]:
        """Retain actual scoped identities; counts cannot prove an event frontier."""
        events: dict[tuple[str, str, str], list[dict]] = {}
        after = None
        while True:
            page = await self.store.list("ingested_events", owner_id, limit=1000, after=after)
            for record in page:
                data = record.data
                event = data.get("event") or {}
                key = (data.get("environment_id"), event.get("conversation_id"), data.get("event_uid"))
                events.setdefault(key, []).append(event)
            if len(page) < 1000:
                return events
            after = page[-1].id

    async def status(self, context: OperationContext,
                     scope: PublicationScope) -> PublicationEvidence:
        receipts = self._receipts()
        ingested = await self._ingested(context.actor.owner_id)
        selected = {key: traces for key, traces in receipts.items()
                    if (not scope.environment_ids or key[0] in scope.environment_ids)
                    and (not scope.conversation_ids or key[1] in scope.conversation_ids)
                    and (not scope.run_ids or key[2] in scope.run_ids)}
        frontiers: list[PublicationFrontier] = []
        quiesced = bool(selected)
        for (environment, conversation, run_id), traces in sorted(selected.items()):
            trace = traces[0]
            receipt = trace.get("publication") or {}
            inventory = _event_inventory(trace) if len(traces) == 1 else None
            quiesced = quiesced and trace.get("sdk_status") in {"completed", "failed", "cancelled"}
            identity = dict(environment_id=environment, conversation_id=conversation, run_ids=(run_id,))
            pending = receipt.get("pending_count")
            delayed = receipt.get("delayed_count")
            valid_backlog = (type(pending) is int and type(delayed) is int
                             and 0 <= delayed <= pending
                             and receipt.get("drained") is (pending == 0)
                             and receipt.get("reason") in ({"drained"} if pending == 0 else
                                 {"pending", "deadline", "batch_limit", "publication_error"}))
            if inventory is None or not valid_backlog or receipt.get("confirmed") is not True:
                frontiers.append(PublicationFrontier(
                    **identity, available=False, drained=False, pending_count=None,
                    delayed_count=None, event_cursor=None, ingestion_cursor=None, reason="unavailable"))
                continue
            observed = 0
            for event in inventory:
                matches = ingested.get((environment, conversation, event["uid"]), ())
                if len(matches) != 1:
                    break
                actual = matches[0]
                envelope = actual.get("envelope") or {}
                if (actual.get("event_id") != event["uid"] or envelope.get("event_id") != event["uid"]
                        or envelope.get("sequence") != event["id"]
                        or actual.get("run_id") != event["run_id"]
                        or envelope.get("run_id") != event["run_id"]):
                    break
                observed = event["id"]
            frontiers.append(PublicationFrontier(
                **identity, available=True, drained=pending == 0, pending_count=pending,
                delayed_count=delayed, event_cursor=receipt["event_cursor"],
                ingestion_cursor=observed, reason="drained" if pending == 0 else receipt["reason"]))
        if not frontiers or any(not frontier.available for frontier in frontiers):
            return PublicationEvidence(available=False, quiesced=quiesced, delivered=False,
                                       drained=False, pending_count=None, delayed_count=None,
                                       event_cursor=None, ingestion_cursor=None,
                                       reason="unavailable", frontiers=tuple(frontiers))
        pending = sum(frontier.pending_count for frontier in frontiers)
        delayed = sum(frontier.delayed_count for frontier in frontiers)
        return PublicationEvidence(
            available=True, quiesced=quiesced, delivered=False,
            drained=pending == 0, pending_count=pending, delayed_count=delayed,
            event_cursor=sum(frontier.event_cursor for frontier in frontiers),
            ingestion_cursor=sum(frontier.ingestion_cursor for frontier in frontiers),
            reason="drained" if pending == 0 else "pending", frontiers=tuple(frontiers))


def build_assurance(store, artifacts, root: Path) -> AssuranceService:
    """Construct the authoritative service with the app's trusted adapters."""
    return AssuranceService(
        store, artifacts,
        attempt_source=SdkAttemptSource(root),
        capture_source=ObservationCaptureSource(store, artifacts),
        publication_provider=RetainedPublicationProvider(root, store))
