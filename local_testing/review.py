"""Real authorization service with distinct local test identities and a file target.

Three rules drive this module:

* A run's review is identified by a run-qualified key. Reusing a shared key across runs
  collides historical actions, so new submissions namespace by run and generation.
* Simulation provenance is immutable. A separate provisioned self-test reviewer supplies
  machine-readable ``decided_by``; replay never rewrites the original decision.
* A reconcile never resets a terminal authoritative state. A denied, cancelled or
  expired action stays terminal in the local workflow too, and a retry never dispatches.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from perennial_authorization.api.app import create_app
from perennial_authorization.api.auth import DatabaseTokenBackend
from perennial_authorization.claims.host import MemoryHost
from perennial_authorization.config import Settings
from perennial_authorization.errors import AuthorizationError
from perennial_authorization.identity import Principal, ResourceGrant
from perennial_authorization.persistence import Database as AuthDatabase
from perennial_authorization.policies import PolicyDefinition, PolicyRule, SchemaRegistration
from perennial_authorization.service import AuthorizationService
from perennial_observer.approvals import AuthorizationClient, PromotionService, ReviewPackage
from perennial_observer.approvals.client import AuthorizationUnavailable
from perennial_observer.contracts import (
    Actor,
    ArtifactRef,
    ExecutionReceipt,
    OperationContext,
    RunLink,
    canonical_bytes,
    content_digest,
)
from perennial_observer.errors import Conflict, Forbidden, NotFound
from perennial_observer.persistence import Database
from perennial_observer.snapshots.artifacts import ArtifactStore

from .assurance import build_assurance
from .engine import read_json, save_json
from .state import AppState, Phase, Token

OWNER, TARGET, ENVIRONMENT, POLICY = "demo-owner", "local-file", "local-testing", "local-policy-v1"
HUMAN_REVIEWER = "local-human-reviewer"
SELF_TEST_REVIEWER = "local-self-test-reviewer"
REVIEW_GROUP = "local-reviewers"
CREDENTIAL_TTL_SECONDS = 3600
PROFILE_VERSION = 1


class UnsupportedProfile(RuntimeError):
    """The authorization database is not a recognized local test profile."""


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


# -- credentials ------------------------------------------------------------
@dataclass
class _Entry:
    key_id: str
    token: str
    expires_at: float
    database: str
    principal_id: str
    kind: str
    state: str = "cached"  # cached | retiring | revoked | not_found | failed


@dataclass
class CredentialPool:
    """Bounded, origin-qualified process credentials.

    Each entry retains the database it was issued from, so retirement always goes to the
    originating backend and administrator. An entry is never forgotten before its
    revocation is confirmed; a failed cleanup stays in ``retiring`` and counts against
    capacity. Plaintext remains memory-only. Expiry is crash protection, not cleanup.
    """
    ttl_seconds: int = CREDENTIAL_TTL_SECONDS
    max_entries: int = 16
    _entries: dict[tuple[str, str, str], _Entry] = field(default_factory=dict)
    _retiring: list[_Entry] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    issued: int = 0
    rotated: int = 0
    revoked: int = 0
    failed: int = 0

    async def token(self, backend: DatabaseTokenBackend, administrator: Principal,
                    database: str, principal_id: str, kind: str) -> str:
        key = (database, principal_id, kind)
        async with self._lock:
            now = time.time()
            entry = self._entries.get(key)
            if entry is not None and entry.state == "cached" and entry.expires_at - 60 > now:
                return entry.token
            if entry is not None:
                self._entries.pop(key)
                await self._retire(entry)
            await self._enforce_capacity()
            expires_at = datetime.now(UTC) + timedelta(seconds=self.ttl_seconds)
            key_id, token = await backend.issue(administrator, principal_id, kind,
                                                expires_at=expires_at)
            self.issued += 1
            if entry is not None:
                self.rotated += 1
            self._entries[key] = _Entry(key_id, token, expires_at.timestamp(), database,
                                        principal_id, kind)
            return token

    async def _enforce_capacity(self) -> None:
        """Retry pending cleanup and refuse issuance until there is a free slot."""
        if self.max_entries < 1:
            raise ValueError("Credential capacity must be positive")
        for entry in list(self._retiring):
            await self._retire(entry)
        while len(self._entries) + len(self._retiring) >= self.max_entries and self._entries:
            oldest = min(self._entries, key=lambda item: self._entries[item].expires_at)
            await self._retire(self._entries.pop(oldest))
        if len(self._entries) + len(self._retiring) >= self.max_entries:
            raise RuntimeError("Credential capacity is exhausted while revocation is pending")

    def _queue_retirement(self, entry: _Entry) -> None:
        # Queue before I/O, so cancellation also retains ownership of the live key.
        entry.state = "retiring"
        if entry not in self._retiring:
            self._retiring.append(entry)

    async def _retire(self, entry: _Entry) -> bool:
        self._queue_retirement(entry)
        try:
            async with _origin(entry.database) as (backend, administrator):
                await backend.revoke(administrator, entry.key_id)
        except AuthorizationError as exc:
            if exc.code != "not_found":
                self.failed += 1
                return False
            # A removed key is already inert; clear its pending retirement too.
            entry.state = "not_found"
        except Exception:
            self.failed += 1
            return False
        else:
            entry.state = "revoked"
        self._retiring.remove(entry)
        self.revoked += 1
        return True

    async def retire_database(self, database: str) -> None:
        async with self._lock:
            for key in [key for key in self._entries if key[0] == database]:
                await self._retire(self._entries.pop(key))
            for entry in [item for item in self._retiring if item.database == database]:
                await self._retire(entry)

    async def retire_all(self) -> dict[str, int]:
        """Teardown: visit every originating store this process issued keys into."""
        async with self._lock:
            entries = list(self._entries.values()) + list(self._retiring)
            # Queue the complete set before the first await. If shutdown is cancelled,
            # every issued key remains tracked for the next cleanup attempt.
            for entry in entries:
                self._queue_retirement(entry)
            self._entries.clear()
            databases = sorted({entry.database for entry in entries})
            for entry in list(self._retiring):
                await self._retire(entry)
            return {"databases": len(databases), "revoked": self.revoked,
                    "failed": self.failed, "remaining": len(self._retiring)}

    def stats(self) -> dict[str, int]:
        now = time.time()
        cached = [entry for entry in self._entries.values() if entry.state == "cached"]
        tracked = {(entry.database, entry.key_id): entry
                   for entry in (*cached, *self._retiring)}
        return {
            "active": sum(entry.expires_at > now for entry in tracked.values()),
            "expired": sum(entry.expires_at <= now for entry in tracked.values()),
            "cached": len(cached),
            "retiring": len(self._retiring),
            "revoked": self.revoked,
            "failed": self.failed,
            "issued": self.issued,
            "rotated": self.rotated,
            "capacity": self.max_entries,
        }

    def reset(self) -> None:
        """Forget in-memory entries without revoking (process restart simulation).

        The durable keys remain active until expiry, which is exactly the documented
        crash behavior; this is not a teardown path.
        """
        self._entries.clear()
        self._retiring.clear()


CREDENTIALS = CredentialPool()


@asynccontextmanager
async def _origin(database_path: str):
    """Open an existing authorization store for retirement only (never migrate)."""
    database = AuthDatabase(f"sqlite+aiosqlite:///{database_path}", allow_sqlite=True)
    try:
        await database.check_ready()
        service = AuthorizationService(database, host=MemoryHost(test_mode=True),
                                       cursor_secret=b"local-testing-disposable-secret-32bytes")
        admin = Principal(owner_id=OWNER, principal_id="local-admin", role="service",
                          scopes=frozenset({"admin", "read"}))
        yield DatabaseTokenBackend(service), admin
    finally:
        await database.dispose()


def credential_inventory(root) -> dict:
    """Durable credential counts plus an explicit retention statement."""
    import sqlite3

    path = Path(root) / "authorization.db"
    counts: dict[str, object] = {"active": 0, "expired": 0, "revoked": 0, "retained": 0}
    if path.exists():
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            now = str(datetime.now(UTC).replace(tzinfo=None))
            try:
                rows = list(connection.execute(
                    "SELECT revoked, expires_at FROM api_credentials"))
            except sqlite3.OperationalError:
                rows = []
            for revoked, expires in rows:
                counts["retained"] = int(counts["retained"]) + 1
                if revoked:
                    counts["revoked"] = int(counts["revoked"]) + 1
                elif expires is not None and str(expires) <= now:
                    counts["expired"] = int(counts["expired"]) + 1
                else:
                    counts["active"] = int(counts["active"]) + 1
        finally:
            connection.close()
    counts["policy"] = (
        "Plaintext credentials live only in this process. Keys are reused from a bounded "
        f"pool, expire after {CREDENTIAL_TTL_SECONDS}s, rotate when expiring, and are revoked "
        "in their originating store on normal teardown; crashes are bounded by expiry. "
        "Revocation marks rows inactive but does not delete retained hashed rows or audit "
        "history.")
    counts["process"] = CREDENTIALS.stats()
    return counts


def export_status(root) -> dict:
    """Exports are not configured in this local profile; show real pending backlog."""
    import sqlite3

    path = Path(root) / "experiment" / "observer.db"
    pending = delivered = 0
    if path.exists():
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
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


# -- test-profile provisioning ---------------------------------------------
def _profile_path(root: Path) -> Path:
    return Path(root) / "authorization-profile.json"


def _profile_document() -> dict:
    return {"profile": "local-testing-demo", "version": PROFILE_VERSION, "owner": OWNER,
            "target": TARGET, "environment": ENVIRONMENT, "reviewers": [HUMAN_REVIEWER,
                                                                        SELF_TEST_REVIEWER]}


def preread_profile(root: Path) -> dict:
    """Read-only validation of a retained authorization store.

    Only the expected owner and test target/environment are accepted. Anything else is
    refused with a clear message and is never mutated.
    """
    import sqlite3

    path = Path(root) / "authorization.db"
    if not path.exists():
        return {"exists": False}
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"principals", "actions", "resource_grants", "reviewer_groups",
                    "api_credentials"}
        if not required.issubset(tables):
            raise UnsupportedProfile(
                "authorization.db is not a recognized local test profile; use a new run "
                "directory instead of mutating it")
        owner = connection.execute(
            "SELECT COUNT(*) FROM principals WHERE owner_id=?", (OWNER,)).fetchone()[0]
        if not owner:
            raise UnsupportedProfile(
                f"authorization.db has no {OWNER!r} principals; unsupported profile, "
                "no changes were made")
        environments = set()
        for (canonical,) in connection.execute("SELECT canonical FROM actions"):
            try:
                environments.add(json.loads(canonical).get("target_environment"))
            except (ValueError, AttributeError):
                raise UnsupportedProfile(
                    "authorization.db contains an unreadable retained action; unsupported "
                    "profile, no changes were made") from None
        unexpected = {value for value in environments if value not in (None, ENVIRONMENT)}
        if unexpected:
            raise UnsupportedProfile(
                "authorization.db contains non-test target environments: "
                + ", ".join(sorted(str(value) for value in unexpected)))
        return {"exists": True, "environments": sorted(str(value) for value in environments
                                                       if value)}
    finally:
        connection.close()


async def provision_profile(service: AuthorizationService, root: Path, *,
                            principals: dict[str, Principal], grants: dict[str, ResourceGrant],
                            schema_factory, policy_factory) -> dict:
    """Idempotent, versioned application-profile provisioning.

    Existing principals, grants, actions, request IDs, decisions and their historical
    simulation ambiguity are preserved. Only the identities this application owns are
    registered, and only through the authorized service API.
    """
    admin = Principal(owner_id=OWNER, principal_id="local-admin", role="service",
                      scopes=frozenset({"admin", "read"}))
    for principal in principals.values():
        try:
            await service.principal(principal.owner_id, principal.principal_id)
        except AuthorizationError:
            await service.register_principal(admin, principal)
    for grant in grants.values():
        await service.set_grant(admin, grant)
    await service.set_reviewer_group(admin, REVIEW_GROUP,
                                     [principals["human"].principal_id,
                                      principals["self_test"].principal_id])
    await service.register_schema(admin, schema_factory())
    await service.register_policy(admin, policy_factory())
    document = {**_profile_document(), "provisioned_at": datetime.now(UTC).isoformat(),
                "identities": sorted(principals)}
    save_json(_profile_path(root), document)
    return document


# -- stack ------------------------------------------------------------------
@asynccontextmanager
async def stack(root):
    observer = Database(f"sqlite+aiosqlite:///{root / 'experiment/observer.db'}", test_mode=True)
    await observer.initialize()
    artifacts = ArtifactStore(root / "experiment/artifacts", observer.store)
    profile = preread_profile(root)
    database = AuthDatabase(f"sqlite+aiosqlite:///{root / 'authorization.db'}", allow_sqlite=True)
    if not profile["exists"]:
        await database.migrate()
    else:
        await database.check_ready()
    host = ArtifactHost(artifacts, root / "deployment.json")
    service = AuthorizationService(database, host=host,
                                   cursor_secret=b"local-testing-disposable-secret-32bytes")
    admin = Principal(owner_id=OWNER, principal_id="local-admin", role="service",
                      scopes=frozenset({"admin", "read"}))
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
    grants = {
        name: ResourceGrant(
            grant_id="grant-" + name, principal_id=principals[name].principal_id,
            operations=principals[name].scopes, action_kinds=frozenset({"candidate.promote"}),
            target_ids=frozenset({TARGET}), environments=frozenset({ENVIRONMENT}))
        for name in ("requester", "human", "self_test", "executor")}

    def schema_factory():
        return SchemaRegistration(
            action_kind="candidate.promote", version="1", description="Local candidate review",
            schema_document=ReviewPackage.model_json_schema())

    def policy_factory():
        return PolicyDefinition(revision=POLICY, rules=(PolicyRule(
            rule_id="local-human-review", effect="review", action_kinds=("candidate.promote",),
            environments=(ENVIRONMENT,), targets=(TARGET,), reviewer_group=REVIEW_GROUP,
            reason="Human review of exact local candidate and evidence is required."),))

    if not profile["exists"]:
        for principal in principals.values():
            await service.register_principal(admin, principal)
        for grant in grants.values():
            await service.set_grant(admin, grant)
        await service.set_reviewer_group(admin, REVIEW_GROUP,
                                         [principals["human"].principal_id,
                                          principals["self_test"].principal_id])
        await service.register_schema(admin, schema_factory())
        await service.register_policy(admin, policy_factory())
        save_json(_profile_path(root), {**_profile_document(),
                                        "provisioned_at": datetime.now(UTC).isoformat()})
    else:
        # Recognized prior store: explicit, idempotent application-profile migration.
        await provision_profile(service, root, principals=principals, grants=grants,
                                schema_factory=schema_factory, policy_factory=policy_factory)

    backend = DatabaseTokenBackend(service)
    application = create_app(service, backend, settings=Settings(
        environment="test", database_url=database.url,
        cursor_secret="local-testing-disposable-secret-32bytes"))
    database_key = str((root / "authorization.db").resolve())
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
        await database.dispose()
        await observer.dispose()


# -- phase mapping ----------------------------------------------------------
_PHASE_BY_EXECUTION = {
    "not_started": "approved_ready",
    "claimed": "executing",
    "succeeded": "succeeded",
    "failed": "failed",
    "uncertain": "effect_uncertain",
    "blocked": "blocked",
}
_PHASE_BY_STATE = {"pending": "awaiting_review", "denied": "denied",
                   "cancelled": "cancelled", "expired": "expired"}


def phase_for_receipt(receipt) -> tuple[str, str | None]:
    """Map the authoritative receipt onto the local workflow phase.

    An approved action is never presented as waiting for another human decision, and a
    terminal state is never reset by a retry.
    """
    state = str(receipt.state)
    if state == "approved":
        execution = str(receipt.execution_state or "not_started")
        phase = _PHASE_BY_EXECUTION.get(execution)
        if phase is None:
            return "approved_ready", f"unrecognized execution state {execution!r}"
        return phase, None
    phase = _PHASE_BY_STATE.get(state)
    if phase is None:
        return "review_retryable", f"unrecognized review state {state!r}"
    return phase, None


def _package(summary: dict) -> ReviewPackage:
    report = summary["comparison"]
    return ReviewPackage(
        candidate_id="candidate-fixed", candidate_sha256=report["candidate_sha256"],
        comparison_id=report["comparison_id"], baseline_sha256=summary["baseline_sha256"],
        evaluator_sha256=report["evaluator_sha256"], evidence=(report["report_artifact"],),
        snapshot_ids=tuple(summary["snapshot_ids"]), target_id=TARGET,
        target_environment=ENVIRONMENT, expected_target_revision="revision-1",
        policy_revision=POLICY,
        migration_plan="No data migration; only write a local deployment descriptor.",
        rollback_plan="Retain the original source and snapshot; any replacement needs a separate review.",
        limitations=("Synthetic deliberately faulty baseline; not a real-world improvement claim.",
                     "Small sample; no evidence of generalization or statistical significance.",
                     "Trusted local fixture only; not a production sandbox."))


def _binding(summary: dict, package: ReviewPackage, generation: int,
             submission_key: str) -> dict:
    report = summary.get("comparison") or {}
    return {
        "run_id": summary["run_id"], "generation": generation, "submission_key": submission_key,
        "package": package.model_dump(mode="json"),
        "target_revision": package.expected_target_revision,
        "experiment_id": summary.get("experiment_id"),
        "assurance_policy_sha256": report.get("assurance_policy_sha256"),
        "assurance_assessment_ids": list(report.get("assurance_assessment_ids") or []),
        "comparison_id": report.get("comparison_id"),
    }


async def request_review(root, *, state: AppState | None = None, token: Token | None = None,
                         generation: int | None = None,
                         allow_new_generation: bool = False) -> dict:
    """Submit or reconcile the exact retained review with zero inference.

    Strict assurance is re-assessed through the authoritative observer service at this
    boundary, so a cached ``complete`` string can never authorize promotion. Authority
    for the final submission remains the observer's own policy/assessment verification.
    """
    summary = read_json(root / "summary.json")
    run_id = summary["run_id"]
    generation = generation or int(summary.get("review_generation") or 1)
    if state is not None:
        previous = state.latest_submission(run_id)
        if previous and not allow_new_generation and generation <= previous["generation"]:
            generation = int(previous["generation"])

    def persist(phase: Phase, **updates) -> dict:
        summary.update(phase=phase, **updates)
        save_json(root / "summary.json", summary)
        if state is not None and token is not None:
            state.transition(token, phase, reason=updates.get("reason"),
                             review_error=updates.get("review_error"))
        return summary

    if not (summary.get("comparison") or {}).get("eligible"):
        return persist("not_eligible", state="not_eligible",
                       reason="comparison is not eligible for review")

    report = summary["comparison"]
    if not report.get("assurance_policy_sha256") or not summary.get("experiment_id"):
        return persist("blocked", state="blocked",
                       blocked_reason="strict assurance was not declared for this run; "
                                      "it cannot be promoted under the current policy",
                       review_error="assurance_not_declared")

    package = _package(summary)
    submission_key = review_submission_key(run_id, generation)
    expected = expected_request_id(submission_key)
    binding = _binding(summary, package, generation, submission_key)
    binding_sha = content_digest(binding)
    if state is not None:
        state.bind_submission(token, run_id, generation, submission_key=submission_key,
                              expected_request_id=expected, binding_sha256=binding_sha)

    summary.update(state="review_submitting", submission_key=submission_key,
                   review_generation=generation, expected_request_id=expected,
                   review_retryable=False)
    save_json(root / "summary.json", summary)
    if state is not None and token is not None:
        state.transition(token, "review_submitting")

    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
        assessment = await build_assurance(observer.store, artifacts, root).assess(
            context("executor", f"assess-{submission_key}"),
            summary["experiment_id"], ("baseline", "candidate-fixed"))
        summary["assurance"] = {
            "status": assessment.status,
            "effective_inputs": assessment.effective_inputs,
            "terminal_events": assessment.terminal_events,
            "policy_declared": assessment.policy_declared,
            "policy_sha256": assessment.policy_sha256,
            "policy_revision": assessment.policy_revision,
            "blockers": list(assessment.blockers),
            "assessment_ids": [assessment.assessment_id],
            "assessment_artifact": (assessment.assessment_artifact.model_dump(mode="json")
                                    if assessment.assessment_artifact else None),
        }
        if assessment.status != "complete":
            reason = "; ".join(assessment.blockers or assessment.reasons) or \
                f"assurance is {assessment.status}"
            return persist("blocked", state="blocked", assurance=summary["assurance"],
                           blocked_reason=reason, review_error="assurance_incomplete")
        if assessment.policy_sha256 != report.get("assurance_policy_sha256"):
            return persist("blocked", state="blocked", assurance=summary["assurance"],
                           blocked_reason="the bound assurance policy differs from the "
                                          "comparison's declared policy",
                           review_error="assurance_policy_changed")
        if assessment.assessment_id not in tuple(report.get("assurance_assessment_ids") or ()):
            # Re-assessment produced new evidence: the comparison no longer describes
            # this exact observation. A new review generation/run is required.
            return persist("blocked", state="blocked", assurance=summary["assurance"],
                           blocked_reason="retained evidence changed after the comparison; "
                                          "a new run or review generation is required",
                           review_error="assurance_evidence_changed")

        receipt = None
        try:
            receipt = await adapters["requester"].fetch(
                context("requester", submission_key), expected)
        except AuthorizationUnavailable:
            raise
        except NotFound:
            receipt = None
        if receipt is None:
            receipt = await promotion.submit_for_review(
                context("requester", submission_key), package)
        if receipt.request_id != expected:
            raise Conflict("authorization returned an unexpected review identity")
        if state is not None:
            state.record_submission(token, run_id, generation, request_id=receipt.request_id,
                                    action_sha256=receipt.action_sha256, state=receipt.state)
        phase, warning = phase_for_receipt(receipt)
        summary.update(state=phase, phase=phase, approval=receipt.model_dump(mode="json"),
                       review_retryable=False, review_error=warning)
        save_json(root / "summary.json", summary)
        if state is not None and token is not None:
            state.transition(token, phase, review_error=warning)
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


async def decide(root, decision, *, simulated=False, state: AppState | None = None,
                 token: Token | None = None) -> dict:
    summary = read_json(root / "summary.json")
    run_id = summary["run_id"]
    request_id = summary["approval"]["request_id"]
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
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
        phase = "denied"
        if decision == "approved":
            result = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            repeated = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            assert repeated == result
            summary["execution"] = result.model_dump(mode="json")
        final = await adapters["requester"].fetch(
            context("requester", f"final-review-{request_id}"), request_id)
        phase, _warning = phase_for_receipt(final)
        provenance = _provenance(final)
        summary.update(state=phase, phase=phase, approval=final.model_dump(mode="json"),
                       review_provenance=provenance,
                       local_review_url=f"/runs/{run_id}/review",
                       simulated_review=provenance == "self_test")
    save_json(root / "summary.json", summary)
    if state is not None and token is not None:
        state.transition(token, phase)
    return summary


async def review_detail(root, request_id: str) -> dict:
    """Exact ActionDetail plus verified local assurance, resolved from the run binding."""
    summary = read_json(root / "summary.json")
    stored = (summary.get("approval") or {})
    if stored.get("request_id") and stored["request_id"] != request_id:
        raise Conflict("review request is not the run's retained binding")
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
        response = await clients["human"].get(f"/v1/actions/{request_id}/detail")
        response.raise_for_status()
        detail = response.json()
    if stored.get("action_sha256") and detail["receipt"]["action_sha256"] != stored["action_sha256"]:
        raise Conflict("retained action bytes differ from the stored binding")
    return {"run_id": summary["run_id"], "request_id": request_id,
            "action": detail["action"], "receipt": detail["receipt"],
            "policy_reason": detail["policy_reason"], "evidence_pins": detail["evidence_pins"],
            "assurance": summary.get("assurance"),
            "local_review_url": f"/runs/{summary['run_id']}/review",
            "upstream_review_url": detail["receipt"].get("review_url")}


async def read_evidence(root, request_id: str, artifact_id: str, *,
                        max_bytes: int = 1_048_576) -> dict:
    """Authenticated bounded UTF-8 evidence through the real host reader."""
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
        response = await clients["human"].get(
            f"/v1/actions/{request_id}/evidence/{artifact_id}")
        response.raise_for_status()
        return response.json()


async def download_evidence(root, request_id: str, artifact_id: str, *,
                            max_bytes: int = 16 * 1024 * 1024) -> bytes:
    """Exact durable bytes for inspection, authorized against the run's bound action."""
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context,
                               principals):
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


async def revoke_process_credentials(root: Path | None = None) -> dict[str, int]:
    """Teardown: retire every key this process issued, in its originating store."""
    return await CREDENTIALS.retire_all()
