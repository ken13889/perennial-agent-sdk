"""A host that writes its own timeline runs the SDK's agent on it.

The host appends the user's turn itself (with its own ids, a pending state, voice notes,
calls); ``answer()`` runs the agent on that turn, the host's tools sit next to the SDK's
own, a ``context_provider`` adds the host's current state to each request, a tool reply
can name host records (``ToolResult.refers``) that the answer carries, and memory can be
off. See docs/host-runs.md.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from continuum_agent import (
    AgentSDK,
    Completion,
    ConfigurationError,
    FilesystemBlobStore,
    MemoryConfig,
    Part,
    Relation,
    Timelines,
    ToolResult,
    ToolSpec,
    TurnContext,
)
from continuum_agent import schema as s
from continuum_agent.errors import ProtocolError
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion
from tests.test_attachments import PNG, attached_config

OWNER = "conv:c"
CID = "c"
TID = "conv-c"


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), default_tools=frozenset(), **kwargs)


async def host_timeline(sdk) -> object:
    """The host's own record: a timeline it created for conversation ``c``."""
    mine = Timelines(sdk.store).as_owner(OWNER)
    await mine.create(TID, "multi", conversation_id=CID)
    return mine


def user_turns(model, index=-1) -> list:
    return [m for m in model.calls[index]["messages"] if m["role"] == "user"]


def text_of(message) -> str:
    content = message["content"]
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if p.get("type") == "text")
    return content


async def test_the_agent_answers_the_turn_the_host_wrote(config):
    model = ScriptedModel([Completion("Hello, host.")])
    async with sdk_for(config, model) as sdk:
        mine = await host_timeline(sdk)
        turn = await mine.append(TID, "user", [Part.of_text("hi there")], client_ref="m:1", pending=True)
        result = await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="chat:m:1")
        assert result.status == "completed" and result.content == "Hello, host."
        assert text_of(user_turns(model)[-1]) == "hi there"
        run = await sdk.store.get_run(result.run_id)
        assert run["input_message_id"] == turn.seq, "the host's beat is the run's input"
        beats = await mine.beats(TID, limit=10)
        assert [(b.actor_type, b.text) for b in beats] == [("user", "hi there"), ("model", "Hello, host.")]
        assert beats[0].client_ref == "m:1" and beats[0].state == "pending", \
            "the host's beat is unchanged: its state is the host's"
        again = await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="chat:m:1")
        assert again.run_id == result.run_id, "the same request returns the same run"
        assert len(model.calls) == 1


async def test_only_an_untaken_user_turn_of_the_conversation_can_be_answered(config):
    model = ScriptedModel([Completion("one")])
    async with sdk_for(config, model) as sdk:
        mine = await host_timeline(sdk)
        note = await mine.append(TID, "model", [Part.of_text("a note")])
        with pytest.raises(ProtocolError):
            await sdk.as_owner(OWNER).answer(CID, note.seq, request_id="r0")
        turn = await mine.append(TID, "user", [Part.of_text("question")])
        await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r1")
        with pytest.raises(ProtocolError):
            await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r2")
        failed = await mine.append(TID, "user", [Part.of_text("broken")], pending=True)
        await mine.fail_beat(TID, failed.seq, "not_processed")
        with pytest.raises(ProtocolError):
            await sdk.as_owner(OWNER).answer(CID, failed.seq, request_id="r3")
        with pytest.raises(ValueError):
            await sdk.as_owner(OWNER).answer(CID, 0, request_id="r4")


async def test_a_timeline_for_another_conversation_is_not_adopted(config):
    async with sdk_for(config, ScriptedModel([])) as sdk:
        mine = Timelines(sdk.store).as_owner(OWNER)
        await mine.create(TID, "multi", conversation_id="someone-else")
        with pytest.raises(ConfigurationError):
            await sdk.as_owner(OWNER).create_conversation(CID)
        other = Timelines(sdk.store).as_owner("conv:d")
        await other.create("conv-d", "multi", conversation_id="d")
        with pytest.raises(ConfigurationError):
            await sdk.as_owner("conv:other-owner").create_conversation("d")
        adopted = await sdk.as_owner("conv:d").create_conversation("d")
        assert adopted["timeline_id"] == "conv-d"


async def test_host_beats_are_read_with_their_files_transcripts_and_calls(config, tmp_path):
    model = ScriptedModel([Completion("seen")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        mine = await host_timeline(sdk)
        image = await sdk.files.upload(OWNER, PNG, media_type="image/png", filename="shot.png")
        audio = await sdk.files.upload(OWNER, b"RIFF....WAVE", media_type="audio/wav", filename="note.wav")
        shot = await mine.append(TID, "user", [Part.of_text("look"), Part("image", file_id=image)])
        await mine.put_derivation(TID, "description", "a red square", producer="test", seq=shot.seq, part=1)
        await mine.append(TID, "user", [Part("audio", file_id=audio), Part.of_text("spoken words", spoken=True)])
        call, _ = await mine.open_session(TID, "call-1", kind="speech", merge=True, title="Call")
        await mine.append(call.id, "user", [Part.of_text("said in the call")])
        await mine.close(call.id, summarize=False)
        await mine.put_derivation(call.id, "summary_detailed", "they agreed on Tuesday", producer="test")
        dropped = await mine.append(TID, "user", [Part.of_text("never answered")], pending=True)
        await mine.fail_beat(TID, dropped.seq, "not_processed")
        turn = await mine.append(TID, "user", [Part.of_text("what now?")])
        await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r")
    turns = user_turns(model)
    texts = [text_of(m) for m in turns]
    assert "look\n[image shot.png: a red square]" in texts[0]
    assert turns[0]["content"][1]["type"] == "image_url", "an endpoint with vision sees the image"
    assert texts[1] == "spoken words", "a voice note is its spoken text, without its audio"
    assert texts[2] == "[call summary: they agreed on Tuesday]"
    assert texts[3] == "what now?", "a turn the host failed is not shown"
    assert "said in the call" not in " ".join(texts)


async def test_only_the_newest_images_are_sent_as_images(config, tmp_path):
    model = ScriptedModel([Completion("ok")])
    configured = attached_config(config, tmp_path, max_context_images=1)
    async with sdk_for(configured, model) as sdk:
        mine = await host_timeline(sdk)
        first = await sdk.files.upload(OWNER, PNG + b"1", media_type="image/png", filename="one.png")
        second = await sdk.files.upload(OWNER, PNG + b"2", media_type="image/png", filename="two.png")
        await mine.append(TID, "user", [Part.of_text("first"), Part("image", file_id=first)])
        turn = await mine.append(TID, "user", [Part.of_text("second"), Part("image", file_id=second)])
        await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r")
    older, newer = user_turns(model)
    assert [p["type"] for p in older["content"]] == ["text", "text"], "the older image is its note"
    assert [p["type"] for p in newer["content"]] == ["text", "image_url"]


class Ask(BaseModel):
    topic: str


async def test_the_hosts_tools_sit_next_to_the_sdks_and_name_host_records(config):
    def make_task(arguments, controller):
        return ToolResult('{"task_id": "t-1"}', refers=("task:t-1",))
    tool = ToolSpec("delegate", "Start a task", Ask, make_task)
    model = ScriptedModel([tool_completion("delegate", {"topic": "report"}), Completion("Started.")])
    async with sdk_for(config, model, tools=[tool]) as sdk:
        mine = await host_timeline(sdk)
        turn = await mine.append(TID, "user", [Part.of_text("start a report")])
        result = await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r")
        assert result.status == "completed"
        beats = await mine.beats(TID, limit=10)
        answer = beats[-1]
        assert answer.text == "Started."
        assert Relation("refers", ref="task:t-1") in answer.relations
        steps = next(p.data for p in answer.parts if p.type == "data")["steps"]
        assert [step["tool"] for step in steps] == ["delegate"]
    names = {t["function"]["name"] for t in model.calls[0]["tools"]}
    assert "delegate" in names


async def test_a_beat_the_host_posts_during_a_tool_round_follows_its_results(config):
    holder = {}

    async def show(arguments, controller):
        # The tool's own effect: the host posts a message to the user mid-round.
        await holder["mine"].append(TID, "model", [Part.of_text("Here is your widget.")])
        return ToolResult('{"shown": true}')
    tool = ToolSpec("show_widget", "Show a widget", Ask, show)
    model = ScriptedModel([tool_completion("show_widget", {"topic": "calc"}), Completion("Ready.")])
    async with sdk_for(config, model, tools=[tool]) as sdk:
        holder["mine"] = mine = await host_timeline(sdk)
        turn = await mine.append(TID, "user", [Part.of_text("make a calculator")])
        result = await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r")
        assert result.status == "completed" and result.content == "Ready."
        beats = await mine.beats(TID, limit=10)
        assert [b.text for b in beats] == ["make a calculator", "Here is your widget.", "Ready."],             "the record keeps the order things happened"
    sent = model.calls[1]["messages"]
    roles = [m["role"] for m in sent[1:]]
    assert roles == ["user", "assistant", "tool", "assistant"], "the host's beat renders after the result"
    assert text_of(sent[-1]) == "Here is your widget."


def test_refers_are_validated():
    assert ToolResult("x", refers=["a:1", "a:1"]).refers == ("a:1",)
    with pytest.raises(ValueError):
        ToolResult("x", refers=("not a ref",))
    with pytest.raises(TypeError):
        ToolResult("x", refers="a:1")
    with pytest.raises(ValueError):
        ToolResult("x", refers=tuple(f"a:{i}" for i in range(17)))


async def test_the_host_context_follows_the_system_prompt_and_is_never_stored(config):
    state = {"value": "tasks: none"}
    seen: list[TurnContext] = []

    async def provide(context: TurnContext) -> str:
        seen.append(context)
        return "Current state: " + state["value"]
    model = ScriptedModel([Completion("one"), Completion("two")])
    async with sdk_for(config, model, context_provider=provide) as sdk:
        mine = await host_timeline(sdk)
        first = await mine.append(TID, "user", [Part.of_text("a")])
        await sdk.as_owner(OWNER).answer(CID, first.seq, request_id="r1")
        state["value"] = "tasks: t-1 running"
        second = await mine.append(TID, "user", [Part.of_text("b")])
        await sdk.as_owner(OWNER).answer(CID, second.seq, request_id="r2")
        stored = (await sdk.store.conversation(CID))["system_prompt"]
    systems = [call["messages"][0]["content"] for call in model.calls]
    assert systems[0].endswith("Current state: tasks: none")
    assert systems[1].endswith("Current state: tasks: t-1 running")
    assert "Current state" not in stored
    assert seen[0].conversation_id == CID and seen[0].owner_id == OWNER


async def test_a_failing_context_provider_fails_the_run(config):
    async def broken(context):
        raise RuntimeError("host state unavailable")
    async with sdk_for(config, ScriptedModel([]), context_provider=broken) as sdk:
        mine = await host_timeline(sdk)
        turn = await mine.append(TID, "user", [Part.of_text("a")])
        with pytest.raises(RuntimeError):
            await sdk.as_owner(OWNER).answer(CID, turn.seq, request_id="r")
        run = await sdk.store.call(lambda c: dict(c.execute(select(s.runs)).mappings().one()), write=False)
        assert run["status"] == "failed", "a failed run stays resumable"


async def test_memory_off_needs_no_index_and_offers_no_history(config):
    off = config.model_copy(update={"memory": MemoryConfig(enabled=False)})
    assert off.memory.history_search is False
    model = ScriptedModel([Completion("fine")])
    async with AgentSDK(off, model=model, token_counter=TestCounter()) as sdk:
        names = {t["function"]["name"] for t in sdk.tool_schemas}
        assert not names & {"search_history", "read_history"}
        with pytest.raises(ConfigurationError):
            await sdk.as_owner("o").create_conversation("x", history_search=True)
        result = await sdk.as_owner("o").run("y", "hello")
        assert result.content == "fine"
    with pytest.raises(ValueError):
        MemoryConfig(enabled=False, history_search=True)


async def test_the_host_passes_its_own_file_storage(config, tmp_path):
    store = FilesystemBlobStore(tmp_path / "host-objects")
    async with sdk_for(config, ScriptedModel([]), attachment_store=store) as sdk:
        file_id = await sdk.files.upload(OWNER, b"hello", media_type="text/plain", filename="a.txt")
        assert await sdk.files.read(OWNER, file_id) == b"hello"
    stored = [p for p in Path(tmp_path / "host-objects").rglob("*") if p.is_file()]  # noqa: ASYNC240
    assert stored and all(b"hello" not in p.read_bytes() for p in stored), "sealed at rest"


async def test_the_system_prompt_names_only_the_offered_modes(config):
    from tests.test_async_jobs import async_config
    tool = ToolSpec("delegate", "Start a task", Ask, lambda a, c: "ok")
    async with sdk_for(async_config(config), ScriptedModel([]), tools=[tool]) as sdk:
        prompt = sdk._system_prompt(False)
    modes = ", ".join(f"`{m}`" for m in async_config(config).async_tools.model_modes)
    assert f"`execution_mode`: {modes}" in prompt


def test_a_summary_never_ends_after_a_settled_beat():
    from continuum_agent import Message
    from continuum_agent.compaction import select_boundary, settle_host_beats
    host = {"host_turn": True}
    call = {"id": "k", "type": "function", "function": {"name": "show", "arguments": "{}"}}
    record = [Message("c", 1, "user", "first", raw=host), Message("c", 2, "assistant", "ok"),
              Message("c", 3, "user", "second", raw=host),
              Message("c", 4, "assistant", tool_calls=[call]),
              Message("c", 5, "assistant", "widget", raw=host),
              Message("c", 6, "tool", "{}", tool_call_id="k")]
    settled = settle_host_beats(record)
    assert [m.id for m in settled] == [1, 2, 3, 4, 6, 5]
    boundary = select_boundary(settled)
    assert boundary == 2, "the newest user request starts the tail"
    assert max(m.id for m in settled[:boundary]) < min(m.id for m in settled[boundary:])
    # Were the settled beat a request, the boundary moves back past the round it follows.
    record[4] = Message("c", 5, "user", "widget", raw=host)
    settled = settle_host_beats(record)
    boundary = select_boundary(settled)
    assert boundary == 3 and [m.id for m in settled[boundary:]] == [4, 6, 5]
