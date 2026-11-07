"""Recovery invariants beyond the initial plan implementation's happy paths."""
from __future__ import annotations

import pytest
from sqlalchemy import delete, inspect, select
from sqlalchemy.schema import CreateTable

from continuum_agent import AgentConfig, Completion, EndpointConfig, ProtocolError
from continuum_agent import schema as s
from continuum_agent.compaction import SECTIONS, Compactor
from continuum_agent.context import ContextBudgetPolicy, Projection, RequestProfile
from continuum_agent.events import EventBus
from continuum_agent.providers import provider_error_from_body
from tests.helpers import SUMMARY, ScriptedModel, TestCounter
from tests.test_compaction import seed_rounds
from tests.test_context_recovery import MeteredModel, sdk_for, sized


def policy(**kwargs):
    return ContextBudgetPolicy(AgentConfig(**kwargs), RequestProfile("http://test", "m"))


def test_initial_projection_preserves_configured_output_and_floor_never_expands():
    budget = policy(context_window=8000, max_output_tokens=6500,
                    summary_output_tokens=500, safety_tokens=100)
    assert budget.projection("agent").max_output_tokens == 6500
    tiny = policy(context_window=1024, max_output_tokens=100,
                  summary_output_tokens=100, safety_tokens=0)
    smaller = tiny.on_overflow("agent")
    assert smaller.window <= 1024


def test_success_and_restart_keep_learned_preview_and_expiry_restores_it(monkeypatch):
    budget = policy()
    smaller = budget.on_overflow("agent", limit_tokens=6000)
    for _ in range(10):
        budget.on_success("agent", input_tokens=100)
    assert budget.projection("agent").max_tool_context_chars == smaller.max_tool_context_chars
    assert budget.window("agent") == smaller.window
    checkpoint = budget.snapshot("agent")
    other = policy()
    other.seed("agent", window=checkpoint["window"], overflowed=True,
               observations=checkpoint["observations"], usage=checkpoint["usage"])
    assert other.projection("agent").max_tool_context_chars == smaller.max_tool_context_chars
    assert not other.seed("invalid-kind", window=2000, overflowed=True, observations=0)
    expiry = checkpoint["usage"]["recovery"]["learned_at"] + 3601
    monkeypatch.setattr("continuum_agent.context.time.time", lambda: expiry)
    assert other.projection("agent").window == other.config.context_window
    assert other.projection("agent").max_tool_context_chars == other.config.max_tool_context_chars


async def test_output_only_reduction_recovers_and_consumes_one_retry(config):
    tuned = sized(config, window=50000, output=6000)
    model = MeteredModel([Completion("done")], limit_agent=5000)
    async with sdk_for(tuned, model) as sdk:
        result = await sdk.run("c", "task")
        assert result.status == "completed"
        assert len(model.rejected) == 1
        assert len(model.accepted) == 1
        assert model.accepted[0]["output"] < model.rejected[0]["output"]
        target = (await sdk._context_policy("c")).window("agent")
        assert target == 5000  # one rejection must not apply two geometric decreases


async def test_rejected_calls_obey_max_steps(config):
    tuned = sized(config, window=50000, output=6000, max_steps=1)
    model = MeteredModel([Completion("never")], limit_agent=5000)
    async with sdk_for(tuned, model) as sdk:
        result = await sdk.run("c", "task")
        assert result.reason == "step_limit"
        assert len(model.rejected) == 1
        assert not model.accepted


async def test_paused_recovery_is_persisted_before_any_success(config):
    tuned = sized(config, window=50000, output=6000, max_steps=1)
    async with sdk_for(tuned, MeteredModel([], limit_agent=5000)) as sdk:
        await sdk.run("c", "task")
        learned = (await sdk._context_policy("c")).window("agent")
    async with sdk_for(tuned, MeteredModel([], limit_agent=5000)) as sdk:
        assert (await sdk._context_policy("c")).window("agent") == learned


def test_classifier_checks_type_even_with_generic_code_and_keeps_auth_errors():
    from continuum_agent.errors import ProviderContextOverflow
    body = {"error": {"code": "invalid_request_error", "type": "context_length_exceeded"}}
    assert isinstance(provider_error_from_body(400, body), ProviderContextOverflow)
    assert provider_error_from_body(401, body) is None
    assert provider_error_from_body(429, body) is None
    assert provider_error_from_body(400, {"error": {
        "message": "context window must be an integer"}}) is None
    assert isinstance(provider_error_from_body(400, {
        "detail": {"code": "context_length_exceeded"}}), ProviderContextOverflow)


@pytest.mark.parametrize("field", ["max_tokens", "max_output_tokens"])
def test_extra_body_cannot_override_output_reservations(field):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        EndpointConfig(extra_body={field: 999999})


async def test_same_boundary_refinement_commits_and_stale_writer_is_rejected(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY), Completion(
        "<summary>" + "\n".join(section + ": verified." for section in SECTIONS) + "</summary>")])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    await compactor.compact(lease, await store.conversation("c"),
                            await store.read_messages("c"), None, run["id"])
    first = await store.get_summary((await store.conversation("c"))["summary_id"])
    conv = await store.conversation("c")
    await compactor.compact(lease, conv,
        await store.read_messages("c", conv["summary_until"] + 1), first, run["id"],
        allow_refine=True)
    current = await store.conversation("c")
    assert current["summary_until"] == first["through_id"]
    assert current["summary_id"] != first["id"]
    assert await store.get_summary(first["id"]) == first
    with pytest.raises(ProtocolError, match="Stale"):
        await store.commit_summary(lease, "c", first["through_id"], "stale", first["attempt_id"],
                                   None, expected_id=first["id"], allow_same_boundary=True)
    await store.release(lease)


async def test_summary_fit_uses_agent_preview_not_smaller_summary_preview(store, memory, config):
    from continuum_agent import CompactionError
    lease, run = await seed_rounds(store)
    await store.append_message(lease, "c", role="user", content="z" * 8000,
                               raw={"sdk_generated": "background_job_result"})
    compactor = Compactor(store, ScriptedModel([]), memory, TestCounter(), config.agent,
                           EventBus(store))
    with pytest.raises(CompactionError):
        await compactor.compact(lease, await store.conversation("c"),
            await store.read_messages("c"), None, run["id"],
            projection=Projection(50000, 2000, 128),
            agent_projection=Projection(50000, 1000, 12000), input_budget=700)
    assert (await store.conversation("c"))["summary_id"] is None
    await store.release(lease)


async def test_profile_isolated_by_counter_configuration(config):
    from tests.test_context_recovery import LinearCounter
    first, second = LinearCounter(), LinearCounter()
    first.context_profile = "tokenizer-v1"
    second.context_profile = "tokenizer-v2"
    async with sdk_for(config, ScriptedModel([]), counter=first) as sdk:
        first_key = sdk._request_profile().key
    async with sdk_for(config, ScriptedModel([]), counter=second) as sdk:
        assert sdk._request_profile().key != first_key


async def test_refinement_rejects_a_growing_handoff(store, memory, config):
    from continuum_agent import CompactionError
    lease, run = await seed_rounds(store)
    bigger = SUMMARY.replace("</summary>", "x" * 3000 + "</summary>")
    compactor = Compactor(store, ScriptedModel([], [Completion(SUMMARY), Completion(bigger),
                         Completion(bigger)]), memory, TestCounter(), config.agent, EventBus(store))
    await compactor.compact(lease, await store.conversation("c"),
                            await store.read_messages("c"), None, run["id"])
    conv = await store.conversation("c")
    first = await store.get_summary(conv["summary_id"])
    with pytest.raises(CompactionError):
        await compactor.compact(lease, conv,
            await store.read_messages("c", conv["summary_until"] + 1), first, run["id"],
            allow_refine=True)
    assert (await store.conversation("c"))["summary_id"] == first["id"]
    await store.release(lease)


def rewind_summary_constraint_to_v6(conn):
    """Build the actual old constraint, preserving rows and their stable IDs."""
    ddl = str(CreateTable(s.summaries).compile(dialect=conn.dialect)).rstrip()
    ddl = ddl[:ddl.rfind(")")] + ", CONSTRAINT uq_summary_boundary UNIQUE (conversation_id, through_id))"
    conn.exec_driver_sql("ALTER TABLE summaries RENAME TO summaries_backup")
    conn.exec_driver_sql(ddl)
    columns = ", ".join(column.name for column in s.summaries.columns)
    conn.exec_driver_sql(f"INSERT INTO summaries ({columns}) SELECT {columns} FROM summaries_backup")
    conn.exec_driver_sql("DROP TABLE summaries_backup")
    conn.execute(delete(s.versions))
    conn.execute(s.versions.insert().values(version=6))


async def verify_v7_migration(store, conversation="c"):
    await store.create_conversation(conversation, "system")
    lease = await store.acquire("run:" + conversation, 30)
    run = await store.start_run(lease, conversation, "task", "request")
    await store.append_message(lease, conversation, role="user", content="tail")
    attempt = await store.record_summary_attempt(lease, conversation, run["id"], 1, "full", {}, None, 1)
    first = await store.commit_summary(lease, conversation, 1, "original", attempt, None)
    await store.call(rewind_summary_constraint_to_v6)
    original_migration = store._migrate_v7

    def interrupted_migration(conn):
        original_migration(conn)
        raise RuntimeError("injected migration interruption")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "_migrate_v7", interrupted_migration)
        with pytest.raises(RuntimeError, match="injected migration"):
            await store.migrate()
    assert (await store.get_summary(first))["text"] == "original"
    old_constraints = await store.call(
        lambda conn: inspect(conn).get_unique_constraints("summaries"), write=False)
    assert any(set(row["column_names"]) == {"conversation_id", "through_id"}
               for row in old_constraints), "interrupted DDL must roll back"
    await store.migrate()
    await store.migrate()
    await store.check_schema()
    assert (await store.get_summary(first))["text"] == "original"
    second = await store.commit_summary(lease, conversation, 1, "refined", attempt, None,
                                        expected_id=first, allow_same_boundary=True)
    assert second != first
    rows = await store.call(lambda conn: list(conn.execute(select(s.summaries).where(
        s.summaries.c.conversation_id == conversation)).mappings()), write=False)
    assert len(rows) == 2
    constraints = await store.call(lambda conn: inspect(conn).get_unique_constraints("summaries"),
                                   write=False)
    assert not any(set(row["column_names"]) == {"conversation_id", "through_id"}
                   for row in constraints)
    await store.release(lease)


async def test_v6_to_v7_migration_preserves_existing_summary_and_allows_refinement(store):
    await verify_v7_migration(store)


def test_full_summary_trim_keeps_original_user_requirement(config):
    from continuum_agent.compaction import SUMMARY_REQUEST
    from continuum_agent.types import Message
    compactor = Compactor(object(), object(), object(), TestCounter(), config.agent, object())
    prefix = [Message("c", 1, "user", "CRITICAL REQUIREMENT"),
              Message("c", 2, "assistant", "x" * 20000),
              Message("c", 3, "user", "recent"),
              Message("c", 4, "assistant", "verified")]
    base = TestCounter().count(compactor.full_prompt([prefix[0], *prefix[2:]], None), [])
    prompt = compactor._summary_prompt("full", prefix, None, history_search=True,
        budget=Projection(50000, 1000, 12000), ceiling=base + 10, schemas=[])
    assert "CRITICAL REQUIREMENT" in str(prompt)
    assert prompt[-1]["content"] == SUMMARY_REQUEST
