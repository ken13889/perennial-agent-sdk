"""Real authorization service with separate local test identities and a file target."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from continuum_authorization.api.app import create_app
from continuum_authorization.api.auth import DatabaseTokenBackend
from continuum_authorization.claims.host import MemoryHost
from continuum_authorization.config import Settings
from continuum_authorization.identity import Principal, ResourceGrant
from continuum_authorization.persistence import Database as AuthDatabase
from continuum_authorization.policies import PolicyDefinition, PolicyRule, SchemaRegistration
from continuum_authorization.service import AuthorizationService
from continuum_observer.approvals import AuthorizationClient, PromotionService, ReviewPackage
from continuum_observer.contracts import (
    Actor,
    ExecutionReceipt,
    OperationContext,
    RunLink,
    canonical_bytes,
    content_digest,
)
from continuum_observer.persistence import Database
from continuum_observer.snapshots.artifacts import ArtifactStore

from .engine import read_json, save_json

OWNER, TARGET, ENVIRONMENT, POLICY = "demo-owner", "local-file", "local-testing", "local-policy-v1"


class ArtifactHost(MemoryHost):
    """Test-only permission backend; exact evidence is read from durable artifacts."""
    def __init__(self, artifacts, target):
        super().__init__(test_mode=True)
        self.artifact_store, self.target = artifacts, target

    async def verify_evidence(self, action):
        for ref in action.evidence:
            await self.artifact_store.verify(action.actor.owner_id, ref)

    async def current_revision(self, action):
        return read_json(self.target)["revision"] if self.target.exists() else "revision-1"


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
    definitions = {"requester": ("observer", {"submit", "read", "cancel"}),
                   "reviewer": ("human", {"review", "read"}),
                   "executor": ("service", {"execute", "read"}),
                   "recovery": ("service", {"admin", "read"})}
    principals = {name: Principal(owner_id=OWNER, principal_id="local-" + name, role=role,
                                  scopes=frozenset(scopes)) for name, (role, scopes) in definitions.items()}
    if fresh:
        for name, principal in principals.items():
            await service.register_principal(admin, principal)
            if name != "recovery":
                await service.set_grant(admin, ResourceGrant(
                    grant_id="grant-" + name, principal_id=principal.principal_id,
                    operations=principal.scopes, action_kinds=frozenset({"candidate.promote"}),
                    target_ids=frozenset({TARGET}), environments=frozenset({ENVIRONMENT})))
        await service.set_reviewer_group(admin, "local-reviewers", [principals["reviewer"].principal_id])
        await service.register_schema(admin, SchemaRegistration(
            action_kind="candidate.promote", version="1", description="Local candidate review",
            schema_document=ReviewPackage.model_json_schema()))
        await service.register_policy(admin, PolicyDefinition(revision=POLICY, rules=(PolicyRule(
            rule_id="local-human-review", effect="review", action_kinds=("candidate.promote",),
            environments=(ENVIRONMENT,), targets=(TARGET,), reviewer_group="local-reviewers",
            reason="Human review of exact local candidate and evidence is required."),)))
    backend = DatabaseTokenBackend(service)
    application = create_app(service, backend, settings=Settings(
        environment="test", database_url=database.url, cursor_secret="local-testing-disposable-secret-32bytes"))
    clients, tokens = {}, {}
    try:
        for name, kind in {"requester": "service", "reviewer": "reviewer", "executor": "executor", "recovery": "admin"}.items():
            _, tokens[name] = await backend.issue(admin, principals[name].principal_id, kind)
            clients[name] = httpx.AsyncClient(transport=httpx.ASGITransport(app=application),
                                              base_url="http://authorization.test",
                                              headers={"Authorization": "Bearer " + tokens[name]})
        adapters = {name: AuthorizationClient(client, owner_id=OWNER,
                                              principal_id=principals[name].principal_id,
                                              allow_insecure_test_transport=True)
                    for name, client in clients.items() if name != "reviewer"}
        promotion = PromotionService(observer.store, artifacts, adapters["requester"], FilePromotion(root, artifacts),
                                     approval_executor=adapters["executor"], approval_recovery=adapters["recovery"])

        def context(name, key):
            principal = principals[name]
            return OperationContext(operation_id=key, idempotency_key=key,
                                    actor=Actor(owner_id=OWNER, principal_id=principal.principal_id, role=principal.role),
                                    run=RunLink(environment_id="local-controller"))

        yield observer, artifacts, promotion, adapters, clients, context
    finally:
        for client in clients.values():
            await client.aclose()
        await database.dispose()
        await observer.dispose()


async def request_review(root):
    summary = read_json(root / "summary.json")
    if not summary.get("comparison", {}).get("eligible"):
        return summary  # Never fabricate eligibility for the demonstration.
    report = summary["comparison"]
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context):
        package = ReviewPackage(
            candidate_id="candidate-fixed", candidate_sha256=report["candidate_sha256"],
            comparison_id=report["comparison_id"], baseline_sha256=summary["baseline_sha256"],
            evaluator_sha256=report["evaluator_sha256"], evidence=(report["report_artifact"],),
            snapshot_ids=tuple(summary["snapshot_ids"]), target_id=TARGET, target_environment=ENVIRONMENT,
            expected_target_revision="revision-1", policy_revision=POLICY,
            migration_plan="No data migration; only write a local deployment descriptor.",
            rollback_plan="Retain the original source and snapshot; any replacement needs a separate review.",
            limitations=("Synthetic deliberately faulty baseline; not a real-world improvement claim.",
                         "Small sample; no evidence of generalization or statistical significance.",
                         "Trusted local fixture only; not a production sandbox."))
        receipt = await promotion.submit_for_review(context("requester", "local-review"), package)
        summary.update(state="awaiting_review", approval=receipt.model_dump(mode="json"))
    save_json(root / "summary.json", summary)
    return summary


async def decide(root, decision, *, simulated=False):
    summary = read_json(root / "summary.json")
    request_id = summary["approval"]["request_id"]
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context):
        receipt = await adapters["requester"].fetch(context("requester", "read-review"), request_id)
        if receipt.state == "pending":
            response = await clients["reviewer"].post(f"/v1/actions/{request_id}/decision", json={
                "action_sha256": receipt.action_sha256, "expected_revision": receipt.revision,
                "decision": decision,
                "reason": "Explicit simulated local self-test decision." if simulated else "Local UI review of exact candidate and evidence.",
            })
            response.raise_for_status()
        elif receipt.state != decision:
            raise ValueError("The immutable review decision is already different")
        if decision == "approved":
            result = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            # Explicit retry verifies the effect is retained, rather than repeated.
            repeated = await promotion.dispatch(context("executor", "local-dispatch"), request_id)
            assert repeated == result
            summary.update(state=result.state, execution=result.model_dump(mode="json"))
        else:
            summary["state"] = "denied"
        final = await adapters["executor"].fetch(context("executor", "final-review"), request_id)
        summary.update(approval=final.model_dump(mode="json"), simulated_review=simulated)
    save_json(root / "summary.json", summary)
    return summary
