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


# --- default_views: fallback screens -------------------------------------------------


class _Plain:
    async def handle(self, m, ctx):
        if m.type == "publish":
            ctx.publish_view(
                ViewSpec(
                    name="page",
                    root=ViewNode(
                        id="root",
                        component_type="layout",
                        children=[ViewNode(id="t", component_type="text", data={"content": "hi"})],
                    ),
                )
            )
        else:
            ctx.update_state(m.payload)


def _events(bus: EventBus) -> list:
    seen: list = []
    bus.subscribe_all(lambda e: seen.append(e) if e.event_type.startswith("ui.view.") else None)
    return seen


async def _step(rt: AssistantRuntime, kind: str, payload: dict | None = None) -> None:
    await rt.send("t", "coach", kind, payload or {})
    assert await rt.tick() == 1


@pytest.mark.asyncio
async def test_default_views_emit_fallback_for_viewless_assistant(tmp_path):
    bus = EventBus()
    seen = _events(bus)
    async with AssistantRuntime(
        tmp_path / "r.db", clock=lambda: T0, bus=bus, default_views=("card", "page")
    ) as rt:
        await rt.register_code("coach", _Plain(), initial_state={"n": 1})
        await _step(rt, "set", {"n": 2})
        inits = {e.data["view"]: e for e in seen if e.event_type == "ui.view.init"}
        assert set(inits) == {"card", "page"} and len(seen) == 2
        kids = inits["page"].data["tree"]["data"]["children"]
        assert [c["component_type"] for c in kids] == ["json_viewer"]
        seen.clear()
        await _step(rt, "set", {"n": 3})
        assert {e.event_type for e in seen} == {"ui.view.delta"} and len(seen) == 2


@pytest.mark.asyncio
async def test_published_view_replaces_fallback(tmp_path):
    bus = EventBus()
    seen = _events(bus)
    async with AssistantRuntime(
        tmp_path / "r.db", clock=lambda: T0, bus=bus, default_views=("card", "page")
    ) as rt:
        await rt.register_code("coach", _Plain(), initial_state={"n": 1})
        await _step(rt, "set", {"n": 2})
        seen.clear()
        await _step(rt, "publish")
        [event] = [e for e in seen if e.data["view"] == "page"]
        assert event.event_type == "ui.view.init"
        assert all(e.data["view"] != "card" for e in seen)  # card unchanged: no event
        snap = await rt.render_view("coach", "page")
        assert snap.resolved.tree["data"]["children"][0]["component_type"] == "text"


@pytest.mark.asyncio
async def test_list_views_includes_defaults(tmp_path):
    async with AssistantRuntime(
        tmp_path / "r.db", clock=lambda: T0, default_views=("card", "page")
    ) as rt:
        await rt.register_code("coach", _Plain(), initial_state={})
        assert await rt.list_views("coach") == ["card", "page"]
        await _step(rt, "publish")
        assert await rt.list_views("coach") == ["card", "page"]
        async with AssistantRuntime(tmp_path / "s.db", clock=lambda: T0) as bare:
            await bare.register_code("coach", _Plain(), initial_state={})
            assert await bare.list_views("coach") == []


@pytest.mark.asyncio
async def test_emit_views_without_bus_never_touches_connection(tmp_path):
    rt = AssistantRuntime(tmp_path / "r.db", clock=lambda: T0)  # never opened
    await rt._emit_views("coach", [])  # would raise from _conn() if reached
