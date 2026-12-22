"""Authorization is structural: every public conversation method must fail closed."""

import inspect

import pytest

from perennial_agent import AgentSDK, Completion, OwnerScope, UnknownConversation
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import callback_hooks, make_sdk


def test_sdk_has_no_unscoped_conversation_methods():
    for name, method in inspect.getmembers(AgentSDK, inspect.isfunction):
        if not name.startswith("_"):
            assert "conversation_id" not in inspect.signature(method).parameters, name
    assert not hasattr(OwnerScope, "list_runnable")
    assert not hasattr(OwnerScope, "reconcile_pending_tools")
    assert not hasattr(OwnerScope, "prune_orchestration_records")


@pytest.mark.parametrize("owner", ["", "x" * 129, "bad\nowner", "bad\x00owner", None])
def test_owner_validation(config, owner):
    with pytest.raises(ValueError):
        make_sdk(config, ScriptedModel([])).as_owner(owner)


async def test_every_conversation_method_hides_foreign_and_missing_ids(config):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await sdk.as_owner("alice").create_conversation("private")
        bob = sdk.as_owner("bob")
        for name, method in inspect.getmembers(bob, callable):
            if name.startswith("_"):
                continue
            signature = inspect.signature(method)
            id_parameter = "conversation_id" if "conversation_id" in signature.parameters else "source_id"
            if id_parameter not in signature.parameters:
                continue
            errors = []
            for cid in ("private", "missing"):
                arguments = {id_parameter: cid}
                for parameter in signature.parameters.values():
                    if parameter.name != id_parameter and parameter.default is parameter.empty:
                        arguments[parameter.name] = None
                # Creation is allowed for absent IDs, but must not disclose foreign ones.
                if cid == "missing" and name in {"create_conversation", "run", "answer", "enqueue"}:
                    continue
                with pytest.raises(UnknownConversation) as error:
                    result = method(**arguments)
                    if inspect.isasyncgen(result):
                        await anext(result)
                    else:
                        await result
                errors.append((type(error.value), str(error.value)))
            if len(errors) == 2:
                # The error refers only to the caller's supplied ID.
                assert errors[0][0] is errors[1][0], name
                assert errors[0][1].replace("private", "missing") == errors[1][1], name
        assert await bob.list_conversations() == []
        assert await bob.list_pending_tools() == []
        assert await bob.list_pending_authorizations() == []


async def test_owner_listing_paginates_and_system_creation_requires_owner(config):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        alice = sdk.as_owner("alice")
        await alice.create_conversation("one")
        await alice.create_conversation("two")
        await sdk.as_owner("bob").create_conversation("other")
        page = await alice.list_conversations(limit=1)
        rest = await alice.list_conversations(after=page[0]["id"])
        assert {row["id"] for row in page + rest} == {"one", "two"}
        # Operational listings never expose the system prompt, identity context, or
        # other internal columns.
        assert set(page[0]) == {
            "id", "status", "created_at", "summary_until", "history_search",
            "active_run_id", "parent_id", "parent_until", "metadata",
        }
        with pytest.raises(TypeError):
            await sdk.as_system().create_conversation("system")
        await sdk.as_system().create_conversation("system", owner_id="service")
        assert (await sdk.store.conversation("system"))["owner_id"] == "service"


async def test_callbacks_receive_stored_owner_on_system_resume(config):
    from perennial_agent import GenerationHooks, LifecycleHooks, ToolDecision

    owners = []

    async def generation(request):
        owners.append(request.owner_id)

    async def before_tool(request):
        owners.append(request.owner_id)
        return ToolDecision.allow()

    async def lifecycle(context):
        owners.append(context.owner_id)

    async def execute(arguments, context):
        owners.append(context.owner_id)
        return "done"

    model = ScriptedModel([tool_completion("run_command", {"command": "true"}), Completion("ok")])
    async with make_sdk(
        config,
        model,
        run_command=execute,
        generation_hooks=GenerationHooks(before_generation=generation),
        tool_hooks=callback_hooks(before=before_tool),
        lifecycle_hooks=LifecycleHooks(before_run=lifecycle),
    ) as sdk:
        await sdk.as_owner("alice").enqueue("c", "go")
        assert (await sdk.as_system().resume("c")).content == "ok"
        assert len(owners) >= 5 and set(owners) == {"alice"}


async def test_secondary_identifiers_and_global_listings_are_owner_scoped(config):
    from perennial_agent import UnknownExecution
    from tests.orch import PendingExecutor, build_then_answer

    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("done"), run_command=executor) as sdk:
        alice, bob = sdk.as_owner("alice"), sdk.as_owner("bob")
        result = await alice.run("private", "go")
        await bob.create_conversation("public")
        key = result.waiting_on[0]
        assert len(await alice.list_pending_tools()) == 1
        assert await bob.list_pending_tools() == []
        with pytest.raises(UnknownConversation):
            await bob.get_run_result("public", result.run_id)
        with pytest.raises(UnknownExecution):
            await bob.resolve_tool("public", key, "stolen")
        with pytest.raises(UnknownExecution):
            await bob.submit_tool_result("public", execution_key=key, result="stolen")
        jobs = await alice.jobs("private")
        for job in jobs["jobs"]:
            assert await bob.get_job("public", job["job_id"]) is None
        await alice.submit_tool_result(
            "private", execution_key=key, result="ok", executor_ref="docker-gw"
        )
        assert (await alice.resume("private")).content == "done"


async def test_events_authorizes_once_per_fetched_batch(config, monkeypatch):
    """A busy stream must not read ownership once per yielded event."""
    async with make_sdk(config, ScriptedModel([])) as sdk:
        alice = sdk.as_owner("alice")
        await alice.create_conversation("c")
        for i in range(5):
            await sdk.store.emit("c", "tick", {"i": i})
        calls = []
        original = alice._authorize

        async def spy(conversation_id, *, creating=False):
            calls.append(conversation_id)
            return await original(conversation_id, creating=creating)

        monkeypatch.setattr(alice, "_authorize", spy)
        streamed = [event async for event in alice.events("c", follow=False)]
        assert len(streamed) == 5
        # One authorization for the page of events and one for the terminal empty page,
        # never one per event.
        assert calls == ["c", "c"]


async def test_events_stream_stops_when_the_conversation_is_deleted(config):
    """Authorization is re-checked per page, so a deleted conversation still ends the stream."""
    async with make_sdk(config, ScriptedModel([])) as sdk:
        alice = sdk.as_owner("alice")
        await alice.create_conversation("c")
        await sdk.store.emit("c", "one")
        iterator = alice.events("c", after=0, follow=True).__aiter__()
        assert (await iterator.__anext__()).kind == "one"
        await alice.delete_conversation("c")
        with pytest.raises(UnknownConversation):
            await iterator.__anext__()
