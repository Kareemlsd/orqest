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
