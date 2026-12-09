"""Realtime calls: the OpenAI Realtime dialect, recording into timelines, images, tools,
delegated work with phone approval, audio retention, and the conversation delegate."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest

from perennial_agent import (
    ConversationDelegate,
    ModelCard,
    ModelRegistry,
    OpenAIRealtimeSession,
    Part,
    RealtimeCall,
    Timelines,
)
from perennial_agent.realtime import realtime_url
from tests.test_timeline import MemoryFiles

OWNER = "owner-a"
LFM3 = ModelCard("lfm3", "realtime", frozenset({"text", "audio", "image"}), frozenset({"text", "audio"}),
                 context_tokens=8192, reserved_tokens=2048, max_images=1, max_audio_seconds=60, tools=True)


def audio_event(pcm: bytes) -> dict:
    return {"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode()}


def say(text: str, pcm: bytes = b"\x01\x00" * 4) -> list[dict]:
    return [{"type": "response.output_audio_transcript.delta", "delta": text}, audio_event(pcm),
            {"type": "response.done", "response": {"status": "completed", "output": []}}]


def tool(name: str, arguments: dict, call_id: str = "c1") -> list[dict]:
    item = {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}
    return [{"type": "response.output_item.added", "item": {**item, "arguments": ""}},
            {"type": "response.function_call_arguments.done", "call_id": call_id, "arguments": item["arguments"]},
            {"type": "response.done", "response": {"status": "completed", "output": [item]}}]


class FakeServer:
    """A WebSocket that behaves like llama.cpp's realtime endpoint for LFM3: one scripted
    response per ``response.create``; ``hear`` emits server events immediately."""

    def __init__(self, responses: list[list[dict]], *, rate: int = 16000) -> None:
        self.responses = list(responses)
        self.sent: list[dict] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.url = self.headers = None
        self.closed = False
        self.inbox.put_nowait({"type": "session.created",
                               "session": {"audio": {"output": {"format": {"rate": rate}}}}})

    async def connect(self, url, headers):
        self.url, self.headers = url, headers
        return self

    async def send(self, message: str) -> None:
        payload = json.loads(message)
        self.sent.append(payload)
        if payload["type"] == "session.update":
            await self.inbox.put({"type": "session.updated"})
        elif payload["type"] == "response.create":
            for event in self.responses.pop(0) if self.responses else []:
                await self.inbox.put(event)

    async def hear(self, *events: dict) -> None:
        for event in events:
            await self.inbox.put(event)

    async def recv(self):
        event = await self.inbox.get()
        if event is None:
            raise ConnectionError("closed")
        return json.dumps(event)

    async def close(self) -> None:
        self.closed = True
        await self.inbox.put(None)

    def of(self, kind: str) -> list[dict]:
        return [p for p in self.sent if p["type"] == kind]


async def settle(condition, limit: float = 3.0) -> None:
    """Poll a condition on plain test state (there is nothing to wait on)."""
    async def wait():
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), limit)


@pytest.fixture
def timelines(store):
    return Timelines(store)


async def open_call(timelines, server, **options):
    mine = timelines.as_owner(OWNER)
    await mine.create("chat", "multi", conversation_id="conv-1")
    await mine.append("chat", "user", [Part.of_text("My dentist appointment is on Friday")])
    session = OpenAIRealtimeSession("http://127.0.0.1:8090/v1", model="lfm3", api_key="k",
                                    connect=server.connect)
    events = []

    async def sink(event):
        events.append(event)
    call = await RealtimeCall.open(mine, session, LFM3, call_id="call-1", parent_id="chat",
                                   instructions="You are Relay.", on_event=sink, **options)
    return mine, call, events


def test_realtime_url_is_derived_from_a_base_url():
    assert realtime_url("http://127.0.0.1:8090/v1", "lfm3") == "ws://127.0.0.1:8090/v1/realtime?model=lfm3"
    assert realtime_url("wss://api.example/v1/realtime") == "wss://api.example/v1/realtime"
    with pytest.raises(ValueError):
        realtime_url("ftp://x")
    with pytest.raises(ValueError):
        realtime_url("https://user:pw@x/v1")


async def test_a_call_is_briefed_recorded_and_summarized(timelines):
    server = FakeServer([say("Hello! Your dentist is on Friday.")])
    registry = ModelRegistry([LFM3, ModelCard("llm", tools=True)])

    async def transcribe(wav: bytes, media_type: str) -> str:
        assert wav[:4] == b"RIFF" and media_type == "audio/wav"
        return "when is my dentist"
    mine, call, events = await open_call(timelines, server, transcriber=transcribe, registry=registry,
                                         input_sample_rate=16000)
    update = server.of("session.update")[0]["session"]
    assert server.url == "ws://127.0.0.1:8090/v1/realtime?model=lfm3"
    assert server.headers == {"Authorization": "Bearer k"}
    assert "My dentist appointment is on Friday" in update["instructions"]
    assert "llm (llm)" in update["instructions"] and "phone app" in update["instructions"]
    assert {t["name"] for t in update["tools"]} == {"list_models", "search_history", "read_history"}
    assert update["audio"]["input"]["turn_detection"] is None
    assert call.session.output_sample_rate == 16000

    await call.push_audio(b"\x00\x01" * 2000)
    await call.commit()
    await settle(lambda: any(e.type == "response_done" for e in events))
    assert [p["type"] for p in server.sent[-3:]] == ["input_audio_buffer.append", "input_audio_buffer.commit",
                                                     "response.create"]
    assert b"".join(e.data for e in events if e.type == "audio") == b"\x01\x00" * 4
    info = await call.close()
    assert info.state == "closed" and server.closed

    beats = await mine.beats("call-1")
    assert [(b.actor_type, b.text) for b in beats] == [
        ("user", "when is my dentist"), ("model", "Hello! Your dentist is on Friday.")]
    assert all(p.type == "text" and p.spoken for b in beats for p in b.parts), "no audio kept by default"
    parent = await mine.beats("chat")
    assert parent[-1].kind == "session" and parent[-1].session_id == "call-1"
    whole = {d.kind: d for d in await mine.derivations("call-1", seq=0)}
    assert (await mine.transcript("call-1")).startswith("User: when is my dentist\nlfm3: Hello!")
    assert whole["summary_short"].state == whole["summary_detailed"].state == "pending"


async def test_server_transcripts_keep_the_spoken_order(timelines):
    server = FakeServer([say("Sure.")])
    mine, call, events = await open_call(timelines, server)
    await call.push_audio(b"\x00\x00" * 100)
    await call.commit()
    await settle(lambda: any(e.type == "response_done" for e in events))
    # The server finishes transcribing the user's turn after the reply.
    await server.hear({"type": "conversation.item.input_audio_transcription.completed",
                       "transcript": "  can you help  "})
    await settle(lambda: len(events) and any(e.type == "user_transcript" for e in events))
    await call.close()
    assert [(b.actor_type, b.text) for b in await mine.beats("call-1")] == [("user", "can you help"),
                                                                            ("model", "Sure.")]


async def test_shared_screenshots_reach_the_model_and_are_kept(timelines, store):
    files = MemoryFiles(store)
    server = FakeServer([])
    mine, call, _ = await open_call(timelines, server, files=files)
    beat = await call.share_image(b"\x89PNGdata", "image/png", name="screen.png")
    item = server.of("conversation.item.create")[-1]["item"]
    assert item["content"][0] == {"type": "input_image",
                                  "image_url": "data:image/png;base64," + base64.b64encode(b"\x89PNGdata").decode()}
    assert beat.parts[0].type == "image" and files.blobs[beat.parts[0].ref] == b"\x89PNGdata"
    pending = await mine.derivations("call-1", seq=beat.seq)
    assert [(d.kind, d.state) for d in pending] == [("description", "pending")], "for models without vision"
    with pytest.raises(ValueError):
        await call.share_image(b"x", "application/pdf")
    await call.close()


async def test_audio_is_kept_only_when_retention_is_on(timelines, store):
    files = MemoryFiles(store)
    server = FakeServer([say("Kept.", b"\x02\x00" * 8)])
    mine, call, events = await open_call(timelines, server, files=files, retain_audio=True,
                                         transcriber=lambda wav, mt: asyncio.sleep(0, result="keep this"))
    await call.push_audio(b"\x03\x00" * 50)
    await call.commit()
    await settle(lambda: any(e.type == "response_done" for e in events))
    await call.close()
    user, model = await mine.beats("call-1")
    assert [p.type for p in user.parts] == ["text", "audio"] and [p.type for p in model.parts] == ["text", "audio"]
    assert files.blobs[model.parts[1].ref][:4] == b"RIFF"
    assert await mine.derivations("call-1", seq=user.seq) == [], "a spoken text part needs no transcript job"


async def test_history_tools_answer_inline(timelines):
    server = FakeServer([tool("search_history", {"query": "dentist"}), say("Friday."),
                         tool("read_history", {"seq": 1}, "c2"), say("Yes."),
                         tool("read_history", {"seq": 1, "timeline_id": "other"}, "c3"), say("No.")])
    mine, call, events = await open_call(timelines, server)
    await timelines.as_owner(OWNER).create("other", "text")
    for _ in range(3):
        await call.push_audio(b"\x00\x00")
        await call.commit()
        count = sum(e.type == "response_done" for e in events)
        await settle(lambda count=count: sum(e.type == "response_done" for e in events) >= count + 2)
    outputs = [json.loads(p["item"]["output"]) for p in server.of("conversation.item.create")
               if p["item"]["type"] == "function_call_output"]
    assert outputs[0]["results"][0]["snippet"].startswith("My dentist appointment")
    assert outputs[1] == {"seq": 1, "who": "user", "text": "My dentist appointment is on Friday"}
    assert "error" in outputs[2], "only this conversation and its calls are readable"
    await call.close()


class FakeDelegate:
    def __init__(self):
        self.started = []

    async def start(self, task, *, call, ticket):
        self.started.append((task, ticket))


async def test_delegated_work_never_blocks_and_approvals_go_to_the_phone(timelines):
    delegate = FakeDelegate()
    server = FakeServer([tool("delegate_task", {"task": "email the dentist"}), say("Started."),
                         say("Please check your phone to approve the email."), say("The email was sent.")])
    mine, call, events = await open_call(timelines, server, delegate=delegate)
    assert "delegate_task" in {t["name"] for t in server.of("session.update")[0]["session"]["tools"]}
    await call.push_audio(b"\x00\x00")
    await call.commit()
    await settle(lambda: sum(e.type == "response_done" for e in events) == 2)
    assert delegate.started == [("email the dentist", "call-1:1")]
    result = json.loads([p for p in server.of("conversation.item.create")
                         if p["item"]["type"] == "function_call_output"][0]["item"]["output"])
    assert result["status"] == "started"

    await call.notify("call-1:1", "awaiting_approval", "approval to use send_email")
    await settle(lambda: sum(e.type == "response_done" for e in events) == 3)
    note = [p["item"] for p in server.of("conversation.item.create") if p["item"]["type"] == "message"][-1]
    assert note["role"] == "system" and "accept or reject it there" in note["content"][0]["text"]
    await call.notify("call-1:1", "completed", "Email sent.")
    await settle(lambda: sum(e.type == "response_done" for e in events) == 4)
    await call.close()
    await call.notify("call-1:1", "completed", "Also archived.")
    states = [b.parts[1].data["state"] for b in await mine.beats("call-1") if b.kind == "tool"]
    assert states == ["queued", "awaiting_approval", "completed"]
    after = [b for b in await mine.beats("chat") if b.kind == "tool"]
    assert after[0].text == "Also archived.", "late results land in the parent conversation"


async def test_conversation_delegate_follows_the_run_through_approval():
    runs = {"status": "waiting_authorization"}

    class Scope:
        async def run(self, conversation_id, prompt, *, request_id):
            assert conversation_id == "conv-1" and request_id == "call-task:call-1:1"
            assert prompt.endswith("email the dentist")
            return SimpleNamespace(run_id="r1", status=runs["status"], content="")

        async def list_pending_authorizations(self, conversation_id):
            return [SimpleNamespace(run_id="r1", authorization_request_id="a1", tool_name="send_email"),
                    SimpleNamespace(run_id="other", authorization_request_id="a2", tool_name="x")]

        async def get_run_result(self, conversation_id, run_id):
            return SimpleNamespace(run_id=run_id, status=runs["status"], content="Email sent.")

    notes = []

    class Call:
        call_id = "call-1"

        async def notify(self, ticket, state, text=""):
            notes.append((state, text))
            if state == "awaiting_approval":
                runs["status"] = "completed"   # the user approves on the phone
    delegate = ConversationDelegate(Scope(), "conv-1", poll_seconds=0.01)
    await delegate.start("email the dentist", call=Call(), ticket="call-1:1")
    await settle(lambda: notes and notes[-1][0] == "completed")
    assert notes == [("awaiting_approval", "approval to use send_email"), ("completed", "Email sent.")]
    await delegate.aclose()
