from __future__ import annotations

import copy

import pytest

from continuum_agent import (
    Completion,
    EndpointConfig,
    ProtocolError,
    ProviderContextOverflow,
    ProviderError,
)
from continuum_agent.generation import (
    _SYNTHETIC_REJECTED,
    GenerationLifecycle,
    prepare_endpoint_messages,
)
from continuum_agent.routing import EndpointRouter
from tests.helpers import ScriptedModel, TestCounter


def pair():
    return [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_synthetic", "type": "function",
            "function": {"name": "background_jobs", "arguments": '{"action":"status","ids":["aaa"]}'}}],
         "_sdk_delivery": {"job_ids": ["uuid-of-the-job"], "job_codes": ["aaa"], "tools": ["application"], "states": ["completed"]}},
        {"role": "tool", "content": "SECRET RESULT MARKER", "tool_call_id": "call_synthetic",
         "_sdk_delivery_output": True},
    ]


def test_forms_strip_metadata_and_notice_never_contains_output():
    messages = pair()
    original = copy.deepcopy(messages)
    tool_form, form = prepare_endpoint_messages(messages, notice=False)
    assert form == "tool_call"
    assert all(not key.startswith("_sdk_") for m in tool_form for key in m)
    notice, form = prepare_endpoint_messages(messages, notice=True)
    assert form == "notice" and len(notice) == 1
    assert notice[0]["role"] == "user"
    assert "aaa" in notice[0]["content"] and "uuid-of-the-job" not in notice[0]["content"],         "the notice names the job by its code"
    assert "SECRET RESULT MARKER" not in str(notice)
    assert messages == original, "preparation must leave caller-owned messages unchanged"
    # A realistic result always makes the notice smaller than the pair.
    messages[1]["content"] *= 100
    assert TestCounter().count(prepare_endpoint_messages(messages, notice=True)[0], None) < TestCounter().count(messages, None)


@pytest.mark.parametrize("mutate", [
    lambda m: m.pop(),
    lambda m: m[1].update(tool_call_id="wrong"),
    lambda m: m.append(copy.deepcopy(m[1])),
])
def test_protocol_errors_never_reach_provider(mutate):
    messages = pair()
    mutate(messages)
    with pytest.raises(ProtocolError):
        prepare_endpoint_messages(messages, notice=False)


async def lifecycle(config, model, policy="auto", hooks=None):
    _SYNTHETIC_REJECTED.clear()
    endpoint = EndpointConfig(synthetic_tool_calls=policy)
    tuned = config.model_copy(update={"model": endpoint, "model_fallbacks": ()})
    return GenerationLifecycle(model, TestCounter(), endpoint, hooks,
        model_is_injected=True, router=EndpointRouter(tuned, model, admission=False))


async def complete(generation):
    return await generation.complete(pair(), tools=None, max_output_tokens=100,
        conversation_id="c", run_id="run", request_id=None, kind="agent")


async def test_auto_retries_once_caches_only_success_and_preserves_original_error(config):
    class Model:
        def __init__(self):
            self.messages = []
        async def complete(self, messages, **kwargs):
            self.messages.append(messages)
            assert all(not k.startswith("_sdk_") for m in messages for k in m)
            if len(self.messages) == 1:
                raise ProviderError("reject", status_code=400, error_type="invalid_request_error")
            return Completion("ok")
    model = Model()
    generation = await lifecycle(config, model)
    events = []
    async def event(*args):
        events.append(args)
    generation.delivery_event = event
    assert (await complete(generation)).raw["delivery_form"] == "notice"
    assert len(model.messages) == 2 and len(events) == 1
    assert _SYNTHETIC_REJECTED
    await complete(generation)
    assert model.messages[-1][0]["role"] == "user"
    assert "SECRET RESULT MARKER" not in str(model.messages[-1])

    error = ProviderError("original", status_code=400)
    class Fails:
        async def complete(self, *args, **kwargs):
            if not hasattr(self, "called"):
                self.called = True
                raise error
            raise ProviderError("retry", status_code=500)
    generation = await lifecycle(config, Fails())
    with pytest.raises(ProviderError) as caught:
        await complete(generation)
    assert caught.value is error
    assert not _SYNTHETIC_REJECTED


@pytest.mark.parametrize("error", [
    ProviderError("auth", status_code=401), ProviderError("limited", status_code=429),
    ProviderError("server", status_code=500), ProviderError("unprocessable", status_code=422),
    ProviderError("bad", status_code=400, error_type="other"),
    ProviderContextOverflow("overflow", status_code=400), TimeoutError(),
])
async def test_narrow_fallback_trigger(config, error):
    class Model:
        calls = 0
        async def complete(self, *args, **kwargs):
            self.calls += 1
            raise error
    model = Model()
    generation = await lifecycle(config, model)
    with pytest.raises(type(error)):
        await complete(generation)
    assert model.calls == 1 and not _SYNTHETIC_REJECTED


async def test_always_raises_and_never_sends_notice(config):
    class Model:
        calls = 0
        async def complete(self, messages, **kwargs):
            self.calls += 1
            assert messages[0]["role"] == "assistant"
            raise ProviderError("reject", status_code=400)
    model = Model()
    with pytest.raises(ProviderError):
        await complete(await lifecycle(config, model, "always"))
    assert model.calls == 1
    scripted = ScriptedModel([Completion("ok")])
    assert (await complete(await lifecycle(config, scripted, "never"))).raw["delivery_form"] == "notice"
