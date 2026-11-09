"""Tool results tell an LLM assistant when its wake is nearly out of model requests."""

from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import UsageLimits

from orqest.assistants import AssistantRuntime
from orqest.assistants.llm import HOW_TO_ACT, NEARLY_OUT, build_runtime_tools
from orqest.autonomy.factory import AgentFactory
from tests.assistants.test_runtime_llm import _contracts, _spec, _with_planner

SEND = {"count": 1}


def _suffix(used: int, limit: int) -> str:
    return (
        f" [wake nearly out of model requests ({used} of {limit}): finish now — return your output]"
    )


class Steps:
    """One response per model request: a list of tool calls, then the output."""

    def __init__(self, steps: list[list[tuple[str, dict]]]):
        self.steps = steps
        self.returns: dict[int, list[str]] = {}  # request number -> tool results it saw

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        n = sum(isinstance(m, ModelResponse) for m in messages) + 1
        last = messages[-1]
        if isinstance(last, ModelRequest):
            self.returns[n] = [p.content for p in last.parts if isinstance(p, ToolReturnPart)]
        if n <= len(self.steps):
            return ModelResponse(
                parts=[ToolCallPart(tool_name=t, args=a) for t, a in self.steps[n - 1]]
            )
        output_tool = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=output_tool, args={"summary": "ok"})])


def _runtime(tmp_path, steps: Steps, limits: UsageLimits | None) -> AssistantRuntime:
    return AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(steps.respond),
        usage_limits=limits,
        run_timeout_s=30,
    )


@pytest.mark.asyncio
async def test_results_from_the_last_requests_carry_the_nudge(tmp_path):
    steps = Steps(
        [
            [("update_state", {"patch": {"sessions_done": 1}})],  # request 1
            [("planner__time_request", SEND)],  # request 2 = limit - 2
            [("update_state", {"patch": {"sessions_done": 2}})],  # request 3
        ]
    )
    async with _runtime(tmp_path, steps, UsageLimits(request_limit=4)) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1

    [first] = steps.returns[2]  # produced while request 1 had been made
    assert first == "updated: sessions_done"
    [queued] = steps.returns[3]  # produced after request 2
    assert queued.startswith("queued: ")
    assert queued.endswith(_suffix(2, 4))
    assert queued.count("[wake nearly out") == 1
    [updated] = steps.returns[4]
    assert updated == "updated: sessions_done" + _suffix(3, 4)


@pytest.mark.asyncio
async def test_default_request_limit_is_used_when_none_is_configured(tmp_path):
    steps = Steps([[("update_state", {"patch": {"sessions_done": i}})] for i in range(1, 50)])
    async with _runtime(tmp_path, steps, None) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert not steps.returns[48][0].endswith("]")  # after request 47
    assert steps.returns[49][0].endswith(_suffix(48, 50))  # after request 48 = 50 - 2


@pytest.mark.asyncio
async def test_no_nudge_without_a_request_limit(tmp_path):
    steps = Steps([[("update_state", {"patch": {"sessions_done": 1}})]])
    async with _runtime(tmp_path, steps, UsageLimits(request_limit=None)) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert steps.returns[2] == ["updated: sessions_done"]


@pytest.mark.asyncio
async def test_every_tool_nudges_and_prefixes_stay(tmp_path):
    from orqest.assistants.context import WakeContext
    from orqest.assistants.store import AssistantRecord
    from orqest.ui.registry import default_registry
    from tests.assistants.test_runtime_llm import T0

    registry = default_registry()
    ctx = WakeContext(
        address="swimming",
        now=T0,
        state={},
        state_schema=None,
        contracts=_contracts(),
        ui_registry=registry,
    )
    record = AssistantRecord(
        address="swimming",
        kind="llm",
        status="active",
        version=1,
        state={},
        state_schema=None,
        spec=_spec(),
    )
    tools = build_runtime_tools(
        ctx,
        record,
        _contracts(),
        [],
        known_addresses=frozenset({"planner"}),
        ui_registry=registry,
        request_limit=4,
    )
    by_name = {t.name: t for t in tools}
    assert all(t.takes_ctx for t in tools)
    for t in tools:  # RunContext is not a model-visible argument
        assert "run" not in t.tool_def.parameters_json_schema.get("properties", {})

    late = SimpleNamespace(usage=SimpleNamespace(requests=3))
    early = SimpleNamespace(usage=SimpleNamespace(requests=1))
    root = {"id": "root", "component_type": "layout", "children": []}
    describe = by_name["describe_blocks"].function
    assert not describe(early, ["checklist"]).endswith("]")
    assert describe(late, ["checklist"]).endswith(_suffix(3, 4))
    publish = by_name["publish_view"].function
    assert (await publish(late, "v", root)) == "published: v" + _suffix(3, 4)
    assert (await publish(late, "v", {"id": "x"})).startswith("ERROR: ")
    assert NEARLY_OUT.format(used=3, limit=4) == _suffix(3, 4)


@pytest.mark.asyncio
async def test_async_tools_nudge_with_prefixes_intact():
    from orqest.assistants.context import WakeContext
    from orqest.assistants.store import AssistantRecord
    from orqest.ui.registry import default_registry
    from tests.assistants.test_runtime_llm import T0

    registry = default_registry()
    ctx = WakeContext(
        address="swimming",
        now=T0,
        state={},
        state_schema=None,
        contracts=_contracts(),
        ui_registry=registry,
    )
    record = AssistantRecord(
        address="swimming",
        kind="llm",
        status="active",
        version=1,
        state={},
        state_schema=None,
        spec=_spec(),
    )
    tools = build_runtime_tools(
        ctx,
        record,
        _contracts(),
        [],
        known_addresses=frozenset({"planner"}),
        ui_registry=registry,
        request_limit=4,
    )
    f = {t.name: t.function for t in tools}
    late = SimpleNamespace(usage=SimpleNamespace(requests=2))
    s = _suffix(2, 4)
    assert (await f["update_state"](late, {"sessions_done": 1})) == "updated: sessions_done" + s
    assert (await f["update_state"](late, {"sessions_done": 1})).startswith("unchanged: ")
    assert (await f["reply_to_message"](late, "nope", "t", {})) == "ERROR: unknown message id" + s
    assert (await f["schedule_wake"](late, "2099-01-01T00:00:00+00:00", "r")).startswith(
        "scheduled: "
    )
    first = await f["planner__time_request"](late, **SEND)
    again = await f["planner__time_request"](late, **SEND)
    assert first.startswith("queued: ") and first.endswith(s)
    assert again.startswith("already queued: ") and again.endswith(s)


def test_how_to_act_asks_to_finish_in_a_few_requests():
    assert (
        "Each wake has a limited number of model requests; aim to finish in two or three."
        in HOW_TO_ACT
    )


@pytest.mark.asyncio
async def test_calls_batched_with_the_output_still_run(tmp_path):
    """A response may hold a wake's calls and its output: nothing of it may be lost silently."""
    batched = [
        ("update_state", {"patch": {"sessions_done": 1}}),
        ("planner__time_request", SEND),
        ("final_result", {"summary": "done"}),
    ]
    steps = Steps([batched])
    async with _runtime(tmp_path, steps, UsageLimits(request_limit=4)) as rt:
        await _with_planner(rt)
        await rt.create("swim", _spec())
        await rt.send("ui", "swim", "ping", {})
        await rt.tick()
        record = await rt.get("swim")
        assert record.state["sessions_done"] == 1
        sent = await rt.inbox.list(recipient="planner")
        assert [(m.sender, m.type) for m in sent] == [("swim", "time_request")]
        message = (await rt.inbox.list(recipient="swim"))[0]
        assert message.status == "done"
    assert set(steps.returns) == {1}  # one model request: the batch ended the wake


class Filler:
    """A model that keeps writing its state while it has any tool besides the output."""

    def __init__(self) -> None:
        self.tools_seen: list[list[str]] = []

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        names = [t.name for t in info.function_tools]
        self.tools_seen.append(names)
        if "update_state" in names:
            patch = {"sessions_done": len(self.tools_seen)}
            return ModelResponse(parts=[ToolCallPart("update_state", {"patch": patch})])
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"summary": "had to end"})]
        )


@pytest.mark.asyncio
async def test_the_last_allowed_request_can_only_end_the_wake(tmp_path):
    """A model that must call some tool can fill a wake with state writes; its work is kept."""
    filler = Filler()
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(filler.respond),
        usage_limits=UsageLimits(request_limit=4),
        run_timeout_s=30,
    )
    async with rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        message_id = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        message = await rt.inbox.get(message_id)
        assert message.status == "done" and message.attempts == 1
        assert (await rt.get("swimming")).state["sessions_done"] == 3
    assert len(filler.tools_seen) == 4
    assert all("update_state" in names for names in filler.tools_seen[:3])
    assert filler.tools_seen[3] == []


@pytest.mark.asyncio
async def test_with_no_request_limit_every_tool_stays(tmp_path):
    steps = Steps([[("update_state", {"patch": {"sessions_done": 1}})]])
    async with _runtime(tmp_path, steps, UsageLimits(request_limit=None)) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        assert (await rt.get("swimming")).state["sessions_done"] == 1


@pytest.mark.asyncio
async def test_an_invalid_output_on_the_last_request_cannot_be_repaired(tmp_path):
    """No request is left for a retry, so the run fails and its work rolls back."""

    def respond(messages, info: AgentInfo) -> ModelResponse:
        if info.function_tools:
            patch = {"sessions_done": 1}
            return ModelResponse(parts=[ToolCallPart("update_state", {"patch": patch})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"wrong": 1})])

    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(respond),
        usage_limits=UsageLimits(request_limit=4),
        run_timeout_s=30,
    )
    async with rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        message_id = await rt.send("t", "swimming", "nudge", {})
        await rt.tick()
        message = await rt.inbox.get(message_id)
        assert message.status != "done" and "UsageLimitExceeded" in (message.last_error or "")
        assert (await rt.get("swimming")).state["sessions_done"] == 0  # the write rolled back
