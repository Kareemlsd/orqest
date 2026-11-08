import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import UsageLimits

from orqest.assistants import AssistantRuntime
from orqest.autonomy.factory import AgentFactory
from orqest.healing import FallbackModel
from orqest.observability import EventBus
from tests.assistants.test_runtime_llm import Script, _contracts, _runtime, _spec


def _model(script: Script, name: str) -> FunctionModel:
    return FunctionModel(script.respond, model_name=name)


@pytest.mark.asyncio
async def test_model_for_routes_by_message_type(tmp_path):
    a, b = Script(), Script()
    ma, mb = _model(a, "model-a"), _model(b, "model-b")

    def model_for(record, batch):
        return ma if batch[0].type == "wake" else mb

    async with _runtime(tmp_path, Script(), model_for=model_for) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "wake", {})
        assert await rt.tick() == 1
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert (a.invocations, b.invocations) == (1, 1)


@pytest.mark.asyncio
async def test_usage_event_after_commit(tmp_path):
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.run.completed", lambda e: seen.append(e) or None)
    script = Script([("update_state", {"patch": {"sessions_done": 1}})])
    async with _runtime(tmp_path, script, bus=bus) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 2
    [ev] = seen
    d = ev.data
    assert d["address"] == "swimming" and d["messages"] == 2
    assert d["requests"] == 2 and d["tool_calls"] == 1
    assert d["input_tokens"] > 0 and d["output_tokens"] > 0
    assert isinstance(d["model"], str) and d["model"]


@pytest.mark.asyncio
async def test_usage_limits_stop_tool_loop(tmp_path):
    def forever(messages, info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[ToolCallPart(tool_name="update_state", args={"patch": {"sessions_done": 1}})]
        )

    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(forever),
        usage_limits=UsageLimits(request_limit=3),
        run_timeout_s=30,
    )
    async with rt:
        await rt.create("swimming", _spec())
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(mid)
        assert "limit" in (msg.last_error or "")


@pytest.mark.asyncio
async def test_no_usage_event_on_failed_run(tmp_path):
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.run.completed", lambda e: seen.append(e) or None)
    async with _runtime(tmp_path, Script(error=True), bus=bus) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
    assert seen == []


@pytest.mark.asyncio
async def test_usage_event_model_from_spec_string(tmp_path, monkeypatch):
    script = Script()
    monkeypatch.setattr(
        "orqest.agents.base_agent.resolve_model",
        lambda name, api_key="": _model(script, f"resolved-{name}"),
    )
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.run.completed", lambda e: seen.append(e) or None)
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(default_model="dflt"),
        contracts=_contracts(),
        bus=bus,
    )
    async with rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert seen[0].data["model"] == "resolved-openai:gpt-4.1"  # the spec model string
    assert script.invocations == 1


@pytest.mark.asyncio
async def test_model_for_raising_is_retried(tmp_path):
    def boom(record, batch):
        raise RuntimeError("no model today")

    async with _runtime(tmp_path, Script(), model_for=boom) as rt:
        await rt.create("swimming", _spec())
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        assert "no model today" in ((await rt.inbox.get(mid)).last_error or "")


@pytest.mark.asyncio
async def test_model_for_none_uses_runtime_model(tmp_path):
    script = Script()
    async with _runtime(tmp_path, script, model_for=lambda r, b: None) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert script.invocations == 1


@pytest.mark.asyncio
async def test_failed_run_is_charged_and_record_failure_is_swallowed(tmp_path):
    calls = []

    async def rec(address, usage):
        calls.append((address, usage.requests))
        raise RuntimeError("ledger down")

    def forever(messages, info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(tool_name="update_state", args={"patch": {}})])

    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(forever),
        usage_limits=UsageLimits(request_limit=3),
    )
    rt._record_usage = rec
    async with rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
    assert calls == [("swimming", 3)]


async def _completed_model(tmp_path, model) -> str:
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.run.completed", lambda e: seen.append(e) or None)
    async with _runtime(tmp_path, Script(), bus=bus, model_for=lambda r, b: model) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    [event] = seen
    return event.data["model"]


@pytest.mark.asyncio
async def test_usage_event_model_is_function_model_name(tmp_path):
    assert await _completed_model(tmp_path, _model(Script(), "model-a")) == "model-a"


@pytest.mark.asyncio
async def test_usage_event_model_is_the_model_that_answered(tmp_path):
    def down(messages, info: AgentInfo) -> ModelResponse:
        raise RuntimeError("primary down")

    model = FallbackModel([FunctionModel(down, model_name="primary"), _model(Script(), "backup")])
    assert model.model_name == "fallback(primary,backup)"
    assert await _completed_model(tmp_path, model) == "backup"
