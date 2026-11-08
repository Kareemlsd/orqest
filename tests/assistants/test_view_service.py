"""ViewService: lifecycle calls from the view-context builder during emission."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import pytest
from loguru import logger
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from orqest.assistants import AssistantRuntime, AssistantSpec
from orqest.assistants._db import transaction
from orqest.assistants.views import ViewStore
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.observability import EventBus
from orqest.ui.view import ViewNode, ViewSpec
from tests.assistants.test_runtime_llm import Script
from tests.assistants.test_runtime_llm import _runtime as llm_runtime
from tests.assistants.test_runtime_llm import _spec as llm_spec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)

VIEW = ViewSpec(
    name="today",
    root=ViewNode(
        id="root",
        component_type="layout",
        children=[
            ViewNode(
                id="streak",
                component_type="stat_tile",
                data={"label": "Streak"},
                bindings={"value": "state.streak"},
            )
        ],
    ),
)


def _spec(version: int) -> AssistantSpec:
    return AssistantSpec(
        version=version,
        agent=AgentSpec(
            name="coach",
            system_prompt="You coach swimming.",
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        ),
        state_schema={"type": "object"},
        initial_state={"streak": 3},
    )


class PausingBuilder:
    """A view-context builder that, once armed, tries to pause its own address."""

    def __init__(self) -> None:
        self.rt: AssistantRuntime | None = None
        self.armed = False
        self.errors: list[BaseException] = []

    async def __call__(self, record) -> dict:
        if self.armed:
            assert self.rt is not None
            try:
                await self.rt.pause(record.address)
            except RuntimeError as exc:
                self.errors.append(exc)
                raise
        return {"state": record.state}


def _runtime(tmp_path, builder: PausingBuilder) -> AssistantRuntime:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        output = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=output, args={"summary": "ok"})])

    rt = AssistantRuntime(
        tmp_path / "r.db",
        clock=lambda: T0,
        bus=EventBus(),
        factory=AgentFactory(),
        model=FunctionModel(respond),
        view_context=builder,
        view_context_timeout_s=30.0,  # a blocked builder must not be rescued by its budget
    )
    builder.rt = rt
    return rt


async def _seed_view(rt: AssistantRuntime) -> None:
    async with transaction(rt._db) as db:  # test-only: seed a stored view
        await ViewStore(db).put("coach", VIEW)


async def _guarded_call(
    builder: PausingBuilder, rt: AssistantRuntime, call: Callable[[], Awaitable[object]]
) -> list[str]:
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    builder.armed = True
    try:
        await asyncio.wait_for(call(), 2)
    finally:
        builder.armed = False
        logger.remove(sink)
    return logs


def _assert_guarded(builder: PausingBuilder, logs: list[str]) -> None:
    [error] = builder.errors
    assert isinstance(error, RuntimeError) and "inside its own run" in str(error)
    assert any("view_context failed" in line and "RuntimeError" in line for line in logs)


@pytest.mark.asyncio
async def test_builder_lifecycle_call_during_redesign_emission_raises(tmp_path):
    builder = PausingBuilder()
    async with _runtime(tmp_path, builder) as rt:
        await rt.create("coach", _spec(1))
        await _seed_view(rt)
        logs = await _guarded_call(builder, rt, lambda: rt.redesign("coach", _spec(2)))
        _assert_guarded(builder, logs)
        assert (await rt.get("coach")).version == 2
        await asyncio.wait_for(rt.pause("coach"), 2)  # the guard does not outlive the emission
        assert (await rt.get("coach")).status == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["rollback", "refresh_views"])
async def test_builder_lifecycle_call_during_rollback_or_refresh_emission_raises(tmp_path, op):
    builder = PausingBuilder()
    async with _runtime(tmp_path, builder) as rt:
        await rt.create("coach", _spec(1))
        await _seed_view(rt)
        await rt.redesign("coach", _spec(2))
        if op == "rollback":
            logs = await _guarded_call(builder, rt, lambda: rt.rollback("coach", 1))
        else:
            logs = await _guarded_call(builder, rt, lambda: rt.refresh_views("coach"))
        _assert_guarded(builder, logs)
        await asyncio.wait_for(rt.pause("coach"), 2)
        assert (await rt.get("coach")).status == "paused"


# --- default_views: fallback screens (llm assistants only) ---------------------------

TEXT_ROOT = {
    "id": "root",
    "component_type": "layout",
    "children": [{"id": "t", "component_type": "text", "data": {"content": "hi"}}],
}


class _Plain:
    async def handle(self, m, ctx):
        if m.type == "publish":
            ctx.publish_view(ViewSpec.model_validate({"name": "page", "root": TEXT_ROOT}))
        else:
            ctx.update_state(m.payload)


def _events(bus: EventBus) -> list:
    seen: list = []
    bus.subscribe_all(lambda e: seen.append(e) if e.event_type.startswith("ui.view.") else None)
    return seen


def _llm_runtime(tmp_path, script: Script, **kw) -> AssistantRuntime:
    return llm_runtime(tmp_path, script, default_views=("card", "page"), **kw)


async def _llm_step(rt: AssistantRuntime, script: Script, calls: list) -> None:
    script.calls = calls
    await rt.send("t", "swimming", "nudge", {})
    assert await asyncio.wait_for(rt.tick(), 2) == 1


def _patch(n: int) -> list:
    return [("update_state", {"patch": {"sessions_done": n}})]


@pytest.mark.asyncio
async def test_default_views_emit_fallback_for_viewless_llm_assistant(tmp_path):
    bus, script = EventBus(), Script()
    seen = _events(bus)
    async with _llm_runtime(tmp_path, script, bus=bus) as rt:
        await rt.create("swimming", llm_spec(allowed_contracts=[]))
        await _llm_step(rt, script, _patch(1))
        inits = {e.data["view"]: e for e in seen if e.event_type == "ui.view.init"}
        assert set(inits) == {"card", "page"} and len(seen) == 2
        kids = inits["page"].data["tree"]["data"]["children"]
        assert [c["component_type"] for c in kids] == ["json_viewer"]
        seen.clear()
        await _llm_step(rt, script, _patch(2))
        assert {e.event_type for e in seen} == {"ui.view.delta"} and len(seen) == 2


@pytest.mark.asyncio
async def test_published_view_replaces_fallback(tmp_path):
    bus, script = EventBus(), Script()
    seen = _events(bus)
    async with _llm_runtime(tmp_path, script, bus=bus) as rt:
        await rt.create("swimming", llm_spec(allowed_contracts=[]))
        await _llm_step(rt, script, _patch(1))
        seen.clear()
        await _llm_step(rt, script, [("publish_view", {"name": "page", "root": TEXT_ROOT})])
        [event] = [e for e in seen if e.data["view"] == "page"]
        assert event.event_type == "ui.view.init"
        assert all(e.data["view"] != "card" for e in seen)  # card unchanged: no event
        snap = await rt.render_view("swimming", "page")
        assert snap.resolved.tree["data"]["children"][0]["component_type"] == "text"


@pytest.mark.asyncio
async def test_list_views_includes_defaults_for_llm_assistants_only(tmp_path):
    script = Script()
    async with _llm_runtime(tmp_path, script) as rt:
        await rt.create("swimming", llm_spec(allowed_contracts=[]))
        assert await rt.list_views("swimming") == ["card", "page"]
        await rt.register_code("coach", _Plain(), initial_state={})
        assert await rt.list_views("coach") == []
        await rt.send("t", "coach", "publish", {})
        assert await asyncio.wait_for(rt.tick(), 2) == 1
        assert await rt.list_views("coach") == ["page"]  # stored views still work


@pytest.mark.asyncio
async def test_code_assistant_gets_no_default_views(tmp_path):
    bus = EventBus()
    seen = _events(bus)
    async with AssistantRuntime(
        tmp_path / "r.db", clock=lambda: T0, bus=bus, default_views=("home",)
    ) as rt:
        await rt.register_code("planner", _Plain(), initial_state={"token": "secret-oauth"})
        await rt.send("t", "planner", "set", {"n": 1})
        assert await asyncio.wait_for(rt.tick(), 2) == 1
        assert seen == []  # no fallback screen leaks a code service's state
        await rt.send("t", "planner", "publish", {})
        assert await asyncio.wait_for(rt.tick(), 2) == 1
        assert [(e.event_type, e.data["view"]) for e in seen] == [("ui.view.init", "page")]


def test_invalid_default_view_name_raises_at_construction(tmp_path):
    with pytest.raises(ValueError, match="Home Page"):
        AssistantRuntime(tmp_path / "r.db", default_views=("Home Page",))


@pytest.mark.asyncio
async def test_emit_views_without_bus_never_touches_connection(tmp_path):
    rt = AssistantRuntime(tmp_path / "r.db", clock=lambda: T0)  # never opened
    await rt._emit_views("coach", [])  # would raise from _conn() if reached
