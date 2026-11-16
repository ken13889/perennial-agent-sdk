"""Real authorization service with distinct local test identities and a file target.

Two design rules drive this module:

* A run's review is identified by a run-qualified key. Reusing a shared key across runs
  collides historical actions, so new submissions namespace by run and generation.
* Simulation provenance is immutable. A separate provisioned self-test reviewer supplies
  machine-readable ``decided_by``; replay never rewrites the original decision.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from continuum_authorization.api.app import create_app
from continuum_authorization.api.auth import DatabaseTokenBackend
from continuum_authorization.claims.host import MemoryHost
from continuum_authorization.config import Settings
from continuum_authorization.errors import AuthorizationError
from continuum_authorization.identity import Principal, ResourceGrant
from continuum_authorization.persistence import Database as AuthDatabase
from continuum_authorization.policies import PolicyDefinition, PolicyRule, SchemaRegistration
from continuum_authorization.service import AuthorizationService
from continuum_observer.approvals import AuthorizationClient, PromotionService, ReviewPackage
from continuum_observer.approvals.client import AuthorizationUnavailable
from continuum_observer.contracts import (
    Actor,
    ArtifactRef,
    ExecutionReceipt,
    OperationContext,
    RunLink,
    canonical_bytes,
    content_digest,
)
from continuum_observer.errors import Conflict, Forbidden, NotFound
from continuum_observer.persistence import Database
from continuum_observer.snapshots.artifacts import ArtifactStore

from .engine import read_json, save_json
from .state import AppState

OWNER, TARGET, ENVIRONMENT, POLICY = "demo-owner", "local-file", "local-testing", "local-policy-v1"
HUMAN_REVIEWER = "local-human-reviewer"
SELF_TEST_REVIEWER = "local-self-test-reviewer"
REVIEW_GROUP = "local-reviewers"
CREDENTIAL_TTL_SECONDS = 3600


def review_submission_key(run_id: str, generation: int = 1) -> str:
    """A stable, run-qualified submission key. A new review generation is explicit."""
    if generation < 1:
        raise ValueError("review generation must be positive")
    return f"local-review:{run_id}:{generation}"


def expected_request_id(submission_key: str) -> str:
    """The authorization request identity the service derives from the idempotency key."""
    return "review-" + content_digest({"owner": OWNER, "key": submission_key})


class ArtifactHost(MemoryHost):
    """Test-only permission backend with a real durable evidence reader.

    The inherited reader is memory-only; proxying the authorization URL alone still
    returns 409 for retained bytes. This reads the exact pinned artifact from the durable
    store and re-verifies owner, action membership and digest.
    """
    def __init__(self, artifacts, target):
        super().__init__(test_mode=True)
        self.artifact_store, self.target = artifacts, target

    async def verify_evidence(self, action):
        for ref in action.evidence:
            await self.artifact_store.verify(action.actor.owner_id, ref)

    async def pin_evidence(self, action):
        await self.verify_evidence(action)
        for ref in action.evidence:
            self.pins.add((action.actor.owner_id, action.request_id, ref.artifact_id))

    async def current_revision(self, action):
        return read_json(self.target)["revision"] if self.target.exists() else "revision-1"

    async def read_evidence(self, principal, action, artifact, *, max_bytes):
        # Authorize the current principal/owner before any bytes leave the store, and
        # re-check exact action membership and digest after the read.
        await self.check_permission(principal, action, "read")
        if principal.owner_id != action.actor.owner_id:
            raise Forbidden("reviewer is not authorized for this action owner")
        if not any(ref.artifact_id == artifact.artifact_id for ref in action.evidence):
            raise Forbidden("artifact is not bound to this action")
        await self.verify_evidence(action)
        body = await self.artifact_store.get(action.actor.owner_id, artifact)
        if len(body) > max_bytes:
            raise AuthorizationError(
                "evidence_too_large", "Evidence exceeds the configured bounded read.",
                status_code=422)
        if len(body) != artifact.byte_size:
            raise Conflict("evidence size differs from the pinned artifact")
        return body


class FilePromotion:
    """Single-process local demo target. The target file is also its effect journal."""
    def __init__(self, root, artifacts):
        self.root, self.artifacts = root, artifacts
        self.target = root / "deployment.json"

    async def current_revision(self, context, target_id, target_environment):
        return read_json(self.target)["revision"] if self.target.exists() else "revision-1"

    async def authorize(self, context, action):
        return (context.actor.owner_id == OWNER and action.target_id == TARGET
                and action.target_environment == ENVIRONMENT)

    async def execute(self, context, action, claim, dispatch):
        if not await self.authorize(context, action):
            raise PermissionError("Only the local test file is permitted")
        if (dispatch.request_id != action.request_id or dispatch.execution_id != claim.execution_id
                or dispatch.action_sha256 != content_digest(action) or not dispatch.dispatch_fence):
            raise PermissionError("Invalid dispatch binding")
        if self.target.exists():
            saved = read_json(self.target)
            if saved["receipt"]["execution_id"] == claim.execution_id:
                return ExecutionReceipt.model_validate(saved["receipt"]).result
            raise RuntimeError("Local deployment already changed")
        if action.expected_target_revision != "revision-1":
            raise RuntimeError("Local target revision changed")
        proof = await self.artifacts.put(context, canonical_bytes({
            "candidate_sha256": action.candidate_sha256, "execution_id": claim.execution_id,
            "action_sha256": content_digest(action), "dispatch_fence": dispatch.dispatch_fence,
        }), "application/json")
        receipt = ExecutionReceipt(request_id=action.request_id, execution_id=claim.execution_id,
                                   action_sha256=content_digest(action), state="succeeded",
                                   recorded_at=datetime.now(UTC), result=proof)
        save_json(self.target, {"revision": "revision-2", "physical_effects": 1,
                                "candidate_sha256": action.candidate_sha256,
                                "receipt": receipt.model_dump(mode="json")})
        return proof

    async def reconcile(self, context, action, claim):
        if not self.target.exists():
            return None
        receipt = ExecutionReceipt.model_validate(read_json(self.target)["receipt"])
        return receipt if receipt.execution_id == claim.execution_id else None


@dataclass
class _Credential:
    key_id: str
    token: str
    expires_at: float


@dataclass
class CredentialPool:
    """Bounded process-owned credentials, reused across reads and stack opens.

    Plaintext stays in memory only. An expired entry is rotated, never reused. Normal
    teardown revokes the keys this process issued; a crash is bounded by expiry. Retained
    hashed rows and audit history are a different quantity from active credentials.
    """
    ttl_seconds: int = CREDENTIAL_TTL_SECONDS
    max_entries: int = 32
    _entries: dict[tuple[str, str, str], _Credential] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    issued: int = 0
    revoked: int = 0
    rotated: int = 0

    async def token(self, backend: DatabaseTokenBackend, administrator: Principal,
                    database: str, principal_id: str, kind: str) -> str:
        key = (database, principal_id, kind)
        async with self._lock:
            now = time.time()
            entry = self._entries.get(key)
            if entry is not None and entry.expires_at - 60 > now:
                return entry.token
            if entry is not None:
                self.rotated += 1
                await self._revoke(backend, administrator, entry)
            if len(self._entries) >= self.max_entries:
                oldest = min(self._entries, key=lambda item: self._entries[item].expires_at)
                await self._revoke(backend, administrator, self._entries.pop(oldest))
            expires_at = datetime.now(UTC) + timedelta(seconds=self.ttl_seconds)
            key_id, token = await backend.issue(administrator, principal_id, kind,
                                                expires_at=expires_at)
            self.issued += 1
            self._entries[key] = _Credential(key_id, token, now + self.ttl_seconds)
            return token

    async def _revoke(self, backend, administrator, entry: _Credential) -> None:
        try:
            await backend.revoke(administrator, entry.key_id)
            self.revoked += 1
        except Exception:
            # A missing/expired key is already inert; never fail teardown on it.
            pass

    async def revoke_all(self, backend, administrator) -> None:
        async with self._lock:
            for entry in list(self._entries.values()):
                await self._revoke(backend, administrator, entry)
            self._entries.clear()

    async def release_for_database(self, backend, administrator, database: str) -> None:
        async with self._lock:
            for key in [key for key in self._entries if key[0] == database]:
                await self._revoke(backend, administrator, self._entries.pop(key))

    def stats(self) -> dict[str, int]:
        now = time.time()
        return {
            "active": sum(1 for entry in self._entries.values() if entry.expires_at > now),
            "expired": sum(1 for entry in self._entries.values() if entry.expires_at <= now),
            "revoked": self.revoked,
            "issued": self.issued,
            "rotated": self.rotated,
        }


CREDENTIALS = CredentialPool()


def credential_inventory(root) -> dict:
    """Durable credential counts plus an explicit retention statement."""
    import sqlite3

    path = root / "authorization.db"
    counts = {"active": 0, "expired": 0, "revoked": 0, "retained": 0}
    if path.exists():
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            now = str(datetime.now(UTC).replace(tzinfo=None))
            try:
                rows = list(connection.execute(
                    "SELECT revoked, expires_at FROM api_credentials"))
            except sqlite3.OperationalError:
                # The database exists but its migration has not committed yet.
                rows = []
            for revoked, expires in rows:
                counts["retained"] += 1
                if revoked:
                    counts["revoked"] += 1
                elif expires is not None and str(expires) <= now:
                    counts["expired"] += 1
                else:
                    counts["active"] += 1
        finally:
            connection.close()
    counts["policy"] = (
        "Plaintext credentials live only in this process. Issued keys expire after "
        f"{CREDENTIAL_TTL_SECONDS}s and are revoked on normal teardown; crashes are bounded "
        "by expiry. Revocation marks rows inactive but does not delete retained hashed "
        "rows or audit history.")
    counts["process"] = CREDENTIALS.stats()
    return counts


def export_status(root) -> dict:
    """Exports are not configured in this local profile; show real pending backlog."""
    import sqlite3

    path = root / "experiment" / "observer.db"
    pending = delivered = 0
    if path.exists():
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            try:
                for state, count in connection.execute(
                        "SELECT state, COUNT(*) FROM outbox GROUP BY state"):
                    if state == "sent":
                        delivered += int(count)
                    else:
                        pending += int(count)
            except sqlite3.OperationalError:
                pass
        finally:
            connection.close()
    return {"configured": False, "destination": None, "pending": pending,
            "delivered": delivered, "reason": "not_configured"}


@asynccontextmanager
async def stack(root):
    observer = Database(f"sqlite+aiosqlite:///{root / 'experiment/observer.db'}", test_mode=True)
    await observer.initialize()
    artifacts = ArtifactStore(root / "experiment/artifacts", observer.store)
    database = AuthDatabase(f"sqlite+aiosqlite:///{root / 'authorization.db'}", allow_sqlite=True)
    fresh = not (root / "authorization.db").exists()
    if fresh:
        await database.migrate()
    else:
        await database.check_ready()
    host = ArtifactHost(artifacts, root / "deployment.json")
    service = AuthorizationService(database, host=host, cursor_secret=b"local-testing-disposable-secret-32bytes")
    admin = Principal(owner_id=OWNER, principal_id="local-admin", role="service", scopes=frozenset({"admin", "read"}))
    await service.bootstrap_principal(admin)
    principals = {
        "requester": Principal(owner_id=OWNER, principal_id="local-requester", role="observer",
                               scopes=frozenset({"submit", "read", "cancel"})),
        "human": Principal(owner_id=OWNER, principal_id=HUMAN_REVIEWER, role="human",
                           scopes=frozenset({"review", "read"})),
        "self_test": Principal(owner_id=OWNER, principal_id=SELF_TEST_REVIEWER, role="service",
                               scopes=frozenset({"review", "read"})),
        "executor": Principal(owner_id=OWNER, principal_id="local-executor", role="service",
                              scopes=frozenset({"execute", "read"})),
        "recovery": Principal(owner_id=OWNER, principal_id="local-recovery", role="service",
                              scopes=frozenset({"admin", "read"})),
    }
    if fresh:
        for name, principal in principals.items():
            await service.register_principal(admin, principal)
            if name != "recovery":
                await service.set_grant(admin, ResourceGrant(
                    grant_id="grant-" + name, principal_id=principal.principal_id,
                    operations=principal.scopes, action_kinds=frozenset({"candidate.promote"}),
                    target_ids=frozenset({TARGET}), environments=frozenset({ENVIRONMENT})))
        await service.set_reviewer_group(admin, REVIEW_GROUP,
                                         [principals["human"].principal_id,
                                          principals["self_test"].principal_id])
        await service.register_schema(admin, SchemaRegistration(
            action_kind="candidate.promote", version="1", description="Local candidate review",
            schema_document=ReviewPackage.model_json_schema()))
        await service.register_policy(admin, PolicyDefinition(revision=POLICY, rules=(PolicyRule(
            rule_id="local-human-review", effect="review", action_kinds=("candidate.promote",),
            environments=(ENVIRONMENT,), targets=(TARGET,), reviewer_group=REVIEW_GROUP,
            reason="Human review of exact local candidate and evidence is required."),)))
    backend = DatabaseTokenBackend(service)
    application = create_app(service, backend, settings=Settings(
        environment="test", database_url=database.url, cursor_secret="local-testing-disposable-secret-32bytes"))
    database_key = str(root / "authorization.db")
    clients, tokens = {}, {}
    try:
        for name, kind in {"requester": "service", "human": "reviewer", "self_test": "reviewer",
                           "executor": "executor", "recovery": "admin"}.items():
            tokens[name] = await CREDENTIALS.token(
                backend, admin, database_key, principals[name].principal_id, kind)
            clients[name] = httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                                              base_url="http://authorization.test",
                                              headers={"Authorization": "Bearer " + tokens[name]})
        adapters = {name: AuthorizationClient(client, owner_id=OWNER,
                                              principal_id=principals[name].principal_id,
                                              allow_insecure_test_transport=True)
                    for name, client in clients.items() if name not in {"human", "self_test"}}
        promotion = PromotionService(observer.store, artifacts, adapters["requester"],
                                     FilePromotion(root, artifacts),
                                     approval_executor=adapters["executor"],
                                     approval_recovery=adapters["recovery"])

        def context(name, key):
            principal = principals[name]
            return OperationContext(operation_id=key, idempotency_key=key,
                                    actor=Actor(owner_id=OWNER, principal_id=principal.principal_id,
                                                role=principal.role),
                                    run=RunLink(environment_id="local-controller"))

        yield observer, artifacts, promotion, adapters, clients, context, principals
    finally:
        for client in clients.values():
            await client.aclose()
        # The authorization database is retained; credentials remain in the bounded
        # process pool for reuse. Revocation is an explicit teardown action.
        await database.dispose()
        await observer.dispose()


def _review_binding(summary: dict, generation: int, submission_key: str) -> dict:
    assessment = summary.get("assurance") or {}
    return {
        "run_id": summary["run_id"], "generation": generation, "submission_key": submission_key,
        "comparison_id": (summary.get("comparison") or {}).get("comparison_id"),
        "candidate_sha256": (summary.get("comparison") or {}).get("candidate_sha256"),
        "baseline_sha256": summary.get("baseline_sha256"),
        "assurance_sha256": assessment.get("assessment_sha256"),
        "assurance_status": assessment.get("status"),
        "target_id": TARGET, "target_environment": ENVIRONMENT, "policy_revision": POLICY,
    }


def _package(summary: dict) -> ReviewPackage:
    report = summary["comparison"]
    assessment = summary.get("assurance") or {}
    evidence = [report["report_artifact"]]
    if assessment.get("evidence"):
        evidence.append(assessment["evidence"])
    return ReviewPackage(
        candidate_id="candidate-fixed", candidate_sha256=report["candidate_sha256"],
        comparison_id=report["comparison_id"], baseline_sha256=summary["baseline_sha256"],
        evaluator_sha256=report["evaluator_sha256"], evidence=tuple(evidence),
        snapshot_ids=tuple(summary["snapshot_ids"]), target_id=TARGET, target_environment=ENVIRONMENT,
        expected_target_revision="revision-1", policy_revision=POLICY,
        migration_plan="No data migration; only write a local deployment descriptor.",
        rollback_plan="Retain the original source and snapshot; any replacement needs a separate review.",
        limitations=("Synthetic deliberately faulty baseline; not a real-world improvement claim.",
                     "Small sample; no evidence of generalization or statistical significance.",
                     "Trusted local fixture only; not a production sandbox."))


async def request_review(root, *, state: AppState | None = None, generation: int | None = None,
                         allow_new_generation: bool = False) -> dict:
    """Submit or reconcile the exact retained review with zero inference."""
    summary = read_json(root / "summary.json")
    run_id = summary["run_id"]
    if generation is None:
        generation = int(summary.get("review_generation") or 1)
    if state is not None:
        previous = state.latest_submission(run_id)
        if previous and not allow_new_generation and generation <= previous["generation"]:
            generation = int(previous["generation"])

    if not (summary.get("comparison") or {}).get("eligible"):
        summary.update(state="not_eligible", phase="not_eligible",
                       reason="comparison is not eligible for review")
        save_json(root / "summary.json", summary)
        if state is not None:
            state.set_phase(run_id, "not_eligible", reason="comparison is not eligible for review")
        return summary

    assessment = summary.get("assurance") or {}
    if assessment.get("status") != "complete":
        reason = "; ".join(assessment.get("reasons") or []) or "assurance was not declared complete"
        summary.update(state="blocked", phase="blocked", blocked_reason=reason,
                       review_error=reason)
        save_json(root / "summary.json", summary)
        if state is not None:
            state.set_phase(run_id, "blocked", reason=reason, review_error=reason)
        return summary

    submission_key = review_submission_key(run_id, generation)
    expected = expected_request_id(submission_key)
    historical: str | None = None
    # A retained pre-namespacing action keeps its stored identity. Never rename or
    # reconstruct it with the new run-qualified key.
    previous = state.latest_submission(run_id) if state is not None else None
    stored_request = (summary.get("approval") or {}).get("request_id")
    if previous is None and stored_request and not summary.get("submission_key"):
        historical = str(stored_request)
        expected = historical
        submission_key = str(summary.get("submission_key") or ("historical:" + historical))
    binding = _review_binding(summary, generation, submission_key)
    binding_sha = content_digest(binding)
    if state is not None:
        state.bind_submission(run_id, generation, submission_key=submission_key,
                              expected_request_id=expected, binding_sha256=binding_sha)

    summary.update(state="review_submitting", phase="review_submitting",
                   submission_key=submission_key, review_generation=generation,
                   expected_request_id=expected, review_retryable=False)
    save_json(root / "summary.json", summary)
    if state is not None:
        state.set_phase(run_id, "review_submitting")

    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        package = _package(summary)
        receipt = None
        try:
            receipt = await adapters["requester"].fetch(context("requester", submission_key), expected)
        except AuthorizationUnavailable:
            raise
        except NotFound:
            receipt = None
        if receipt is None:
            if historical is not None:
                raise ValueError("historical review binding is unavailable; do not resubmit it")
            receipt = await promotion.submit_for_review(context("requester", submission_key), package)
        if receipt.request_id != expected:
            raise Conflict("authorization returned an unexpected review identity")
        if state is not None:
            state.record_submission(run_id, generation, request_id=receipt.request_id,
                                    action_sha256=receipt.action_sha256, state=receipt.state)
        summary.update(state="awaiting_review", phase="awaiting_review",
                       approval=receipt.model_dump(mode="json"), review_retryable=False,
                       review_error=None)
    save_json(root / "summary.json", summary)
    if state is not None:
        state.set_phase(run_id, "awaiting_review")
    return summary


def _provenance(receipt) -> str:
    """Map immutable ``decided_by`` through the trusted identity registry. Never guess."""
    decision = getattr(receipt, "decision", None)
    decided_by = getattr(decision, "decided_by", None) if decision is not None else None
    if decided_by == SELF_TEST_REVIEWER:
        return "self_test"
    if decided_by == HUMAN_REVIEWER:
        return "human"
    return "unknown"


async def decide(root, decision, *, simulated=False, state: AppState | None = None) -> dict:
    summary = read_json(root / "summary.json")
    run_id = summary["run_id"]
    request_id = summary["approval"]["request_id"]
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        receipt = await adapters["requester"].fetch(context("requester", "read-review"), request_id)
        reviewer = clients["self_test"] if simulated else clients["human"]
        if receipt.state == "pending":
            response = await reviewer.post(f"/v1/actions/{request_id}/decision", json={
                "action_sha256": receipt.action_sha256, "expected_revision": receipt.revision,
                "decision": decision,
                "reason": ("Explicit simulated local self-test decision."
                           if simulated else "Local UI review of exact candidate and evidence."),
            })
            response.raise_for_status()
        elif receipt.state != decision:
            raise ValueError("The immutable review decision is already different")
        if decision == "approved":
            result = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            repeated = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            assert repeated == result
            summary.update(state="succeeded", phase="succeeded",
                           execution=result.model_dump(mode="json"))
        else:
            summary.update(state="denied", phase="denied")
        final = await adapters["requester"].fetch(
            context("requester", f"final-review-{request_id}"), request_id)
        provenance = _provenance(final)
        summary.update(approval=final.model_dump(mode="json"),
                       review_provenance=provenance,
                       local_review_url=f"/runs/{run_id}/review",
                       simulated_review=provenance == "self_test")
    save_json(root / "summary.json", summary)
    if state is not None:
        state.set_phase(run_id, summary["phase"])
    return summary


async def review_detail(root, request_id: str) -> dict:
    """Exact ActionDetail plus verified local assurance, resolved from the run binding."""
    summary = read_json(root / "summary.json")
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        response = await clients["human"].get(f"/v1/actions/{request_id}/detail")
        response.raise_for_status()
        detail = response.json()
    return {"run_id": summary["run_id"], "request_id": request_id,
            "action": detail["action"], "receipt": detail["receipt"],
            "policy_reason": detail["policy_reason"], "evidence_pins": detail["evidence_pins"],
            "assurance": summary.get("assurance"),
            "local_review_url": f"/runs/{summary['run_id']}/review",
            "upstream_review_url": detail["receipt"].get("review_url")}


async def read_evidence(root, request_id: str, artifact_id: str, *,
                        max_bytes: int = 1_048_576) -> dict:
    """Authenticated bounded UTF-8 evidence through the real host reader."""
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        response = await clients["human"].get(
            f"/v1/actions/{request_id}/evidence/{artifact_id}",
            params=None)
        response.raise_for_status()
        return response.json()


async def download_evidence(root, request_id: str, artifact_id: str, *,
                            max_bytes: int = 16 * 1024 * 1024) -> bytes:
    """Exact durable bytes for inspection, authorized against the run's bound action."""
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context, principals):
        response = await clients["human"].get(f"/v1/actions/{request_id}/detail")
        response.raise_for_status()
        action = response.json()["action"]
        reference = next((reference for reference in action["evidence"]
                          if reference["artifact_id"] == artifact_id), None)
        if reference is None:
            raise NotFound("Evidence is not bound to this review")
        ref = ArtifactRef.model_validate(reference)
        if ref.byte_size > max_bytes:
            raise ValueError("Evidence exceeds the bounded download limit")
        body = await artifacts.get(OWNER, ref)
        await artifacts.verify(OWNER, ref)
        return body


async def revoke_process_credentials(root) -> None:
    """Explicit teardown for the CLI and the app's lifespan."""
    if not (root / "authorization.db").exists():
        return
    database = AuthDatabase(f"sqlite+aiosqlite:///{root / 'authorization.db'}", allow_sqlite=True)
    try:
        await database.check_ready()
        service = AuthorizationService(database, host=MemoryHost(test_mode=True),
                                       cursor_secret=b"local-testing-disposable-secret-32bytes")
        admin = Principal(owner_id=OWNER, principal_id="local-admin", role="service",
                          scopes=frozenset({"admin", "read"}))
        backend = DatabaseTokenBackend(service)
        await CREDENTIALS.release_for_database(backend, admin, str(root / "authorization.db"))
    finally:
        await database.dispose()
