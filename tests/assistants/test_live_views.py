"""Live view emission: ``ui.view.init`` / ``ui.view.delta``, snapshots, escape hatch."""

from datetime import UTC, datetime

import pytest
from loguru import logger
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from orqest.assistants import AssistantRuntime, AssistantSpec, UnknownRecipient
from orqest.assistants._db import transaction
from orqest.assistants.views import ViewStore
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.observability import EventBus
from orqest.observability.events import AgentEvent
from orqest.ui.registry import default_registry
from orqest.ui.view import ViewNode, ViewSpec, fallback_view, resolve_view

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)

DRILLS = [
    {"id": "kick", "label": "Kick sets", "checked": False},
    {"id": "pull", "label": "Pull buoy", "checked": False},
]


def _today(*, extra: ViewNode | None = None) -> ViewSpec:
    children = [
        ViewNode(id="drills", component_type="checklist", bindings={"items": "state.drills"}),
        ViewNode(
            id="streak",
            component_type="stat_tile",
            data={"label": "Streak"},
            bindings={"value": "state.streak"},
        ),
    ]
    if extra is not None:
        children.append(extra)
    return ViewSpec(
        name="today", root=ViewNode(id="root", component_type="layout", children=children)
    )


def _items(*checked: str) -> list[dict]:
    return [
        {"id": d["id"], "label": d["label"], "checked": d["id"] in checked, "detail": None}
        for d in DRILLS
    ]


class Coach:
    """``publish`` publishes the view in ``self.view``; ``tick`` checks a drill;
    ``set`` merges the payload into state."""

    def __init__(self, view: ViewSpec | None = None) -> None:
        self.view = view or _today()

    async def handle(self, m, ctx):
        if m.type == "publish":
            ctx.publish_view(self.view)
        elif m.type == "tick":
            drills = [
                {**d, "checked": d["checked"] or d["id"] == m.payload["id"]}
                for d in ctx.state["drills"]
            ]
            ctx.update_state({"drills": drills})
        elif m.type == "set":
            ctx.update_state(m.payload)


def _state(**extra) -> dict:
    return {"drills": DRILLS, "streak": 3} | extra


class Recorder:
    def __init__(self, bus: EventBus) -> None:
        self.events: list[AgentEvent] = []
        bus.subscribe_all(self.events.append)

    def view_events(self) -> list[AgentEvent]:
        return [e for e in self.events if e.event_type.startswith("ui.view.")]

    def clear(self) -> None:
        self.events.clear()


def _runtime(tmp_path, bus=None, **kw) -> AssistantRuntime:
    return AssistantRuntime(tmp_path / "r.db", clock=lambda: T0, bus=bus, **kw)


async def _commit(rt: AssistantRuntime, message_type: str, payload: dict | None = None) -> str:
    mid = await rt.send("t", "coach", message_type, payload or {})
    assert await rt.tick() == 1
    assert (await rt.inbox.get(mid)).status == "done"
    return mid


def _expected_tree(view: ViewSpec, state: dict) -> dict:
    return resolve_view(view, default_registry(), {"state": state}).tree


@pytest.mark.asyncio
async def test_publish_emits_init(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    [event] = rec.view_events()
    assert event.event_type == "ui.view.init" and event.agent_name == "coach"
    assert event.data == {
        "address": "coach",
        "view": "today",
        "version": 1,
        "tree": _expected_tree(_today(), _state()),
    }


@pytest.mark.asyncio
async def test_state_change_emits_only_changed_blocks(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        rec.clear()
        await _commit(rt, "tick", {"id": "kick"})
    [event] = rec.view_events()
    assert event.event_type == "ui.view.delta"
    assert event.data == {
        "address": "coach",
        "view": "today",
        "version": 1,
        "deltas": [
            {
                "component_id": "drills",
                "component_type": "checklist",
                "op": "replace",
                "path": "items",
                "value": _items("kick"),
            }
        ],
    }


@pytest.mark.asyncio
async def test_one_delta_event_carries_all_changes(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        rec.clear()
        await _commit(rt, "set", {"drills": [], "streak": 4})
    [event] = rec.view_events()
    assert [(d["component_id"], d["path"], d["value"]) for d in event.data["deltas"]] == [
        ("drills", "items", []),
        ("streak", "value", 4),
    ]


@pytest.mark.asyncio
async def test_unrelated_commit_emits_nothing(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        rec.clear()
        await _commit(rt, "set", {"notes": "felt strong"})
    assert rec.view_events() == []


@pytest.mark.asyncio
async def test_first_emission_after_restart_is_init(tmp_path):
    async with _runtime(tmp_path, EventBus()) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:  # a new process: empty last-emitted cache
        await rt.register_code("coach", Coach())
        await _commit(rt, "tick", {"id": "kick"})
    [event] = rec.view_events()
    assert event.event_type == "ui.view.init"
    assert event.data["tree"] == _expected_tree(_today(), _state(drills=_items("kick")))


@pytest.mark.asyncio
async def test_reopening_the_same_runtime_starts_with_init(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    rt = _runtime(tmp_path, bus)
    async with rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    rec.clear()
    async with rt:
        await rt.register_code("coach", Coach())
        await _commit(rt, "tick", {"id": "kick"})
    assert [e.event_type for e in rec.view_events()] == ["ui.view.init"]


@pytest.mark.asyncio
async def test_placeholder_recovery_reinits(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state={"drills": DRILLS})  # no streak
        await _commit(rt, "publish")
        [init] = rec.view_events()
        streak = init.data["tree"]["data"]["children"][1]
        assert streak["component_type"] == "text"  # degraded to a placeholder
        rec.clear()
        await _commit(rt, "set", {"streak": 5})
    [event] = rec.view_events()
    assert event.event_type == "ui.view.init"  # component_type changed: not diffable
    assert event.data["tree"]["data"]["children"][1]["component_type"] == "stat_tile"


class RaisingBus(EventBus):
    """An event bus whose ``emit`` itself raises for ``ui.view.*`` events."""

    def __init__(self) -> None:
        super().__init__()
        self.broken = True

    async def emit(self, event: AgentEvent) -> None:
        if self.broken and event.event_type.startswith("ui.view."):
            raise ConnectionError("renderer gone")
        await super().emit(event)


@pytest.mark.asyncio
async def test_emission_failure_does_not_fail_commit(tmp_path):
    bus = EventBus()

    def boom(event):
        raise RuntimeError("handler broke")

    bus.subscribe("ui.view.init", boom)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")  # asserts the message is done


@pytest.mark.asyncio
async def test_bus_emit_raising_does_not_fail_commit_and_next_emission_reinits(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    bus = RaisingBus()
    rec = Recorder(bus)
    try:
        async with _runtime(tmp_path, bus) as rt:
            await rt.register_code("coach", Coach(), initial_state=_state())
            await _commit(rt, "publish")
            assert (await rt.get("coach")).state == _state()
            bus.broken = False
            await _commit(rt, "tick", {"id": "kick"})
    finally:
        logger.remove(sink)
    assert any("renderer gone" in line for line in logs)
    # The failed init never reached a renderer, so the next emission re-inits.
    assert [e.event_type for e in rec.view_events()] == ["ui.view.init"]


@pytest.mark.asyncio
async def test_no_bus_no_emission_work(tmp_path):
    calls = []

    async def builder(record):
        calls.append(record.address)
        return {"state": record.state}

    async with _runtime(tmp_path, view_context=builder) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    assert calls == ["coach"]  # once for the run; no emission without a bus


@pytest.mark.asyncio
async def test_render_view_snapshot_and_fallback(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach())
        snap = await rt.render_view("coach", "today")
        assert snap == resolve_view(_today(), default_registry(), {"state": _state()})
        assert await rt.render_view("coach", "week") == resolve_view(
            fallback_view("week"), default_registry(), {"state": _state()}
        )
        with pytest.raises(UnknownRecipient):
            await rt.render_view("nobody", "today")
        # render_view does not fill the cache: the next commit still re-inits.
        rec.clear()
        await _commit(rt, "tick", {"id": "kick"})
        assert [e.event_type for e in rec.view_events()] == ["ui.view.init"]
        await rt.retire("coach")
        with pytest.raises(UnknownRecipient):
            await rt.render_view("coach", "today")


@pytest.mark.asyncio
async def test_render_view_uses_view_context_builder(tmp_path):
    view = ViewSpec(
        name="totals",
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[
                ViewNode(
                    id="total",
                    component_type="stat_tile",
                    data={"label": "Total"},
                    bindings={"value": "queries.total"},
                )
            ],
        ),
    )

    async def builder(record):
        return {"queries": {"total": 42}}

    async with _runtime(tmp_path, view_context=builder) as rt:
        await rt.register_code("coach", Coach(view), initial_state=_state())
        await _commit(rt, "publish")
        snap = await rt.render_view("coach", "totals")
    assert snap.blocks["total"]["data"]["value"] == 42


@pytest.mark.asyncio
async def test_escape_hatch_event_once(tmp_path):
    html = ViewNode(id="custom", component_type="sandboxed_html", data={"html": "<b>hi</b>"})
    nested = ViewNode(id="box", component_type="layout", children=[html])
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(_today(extra=nested)), initial_state=_state())
        await _commit(rt, "publish")
        await _commit(rt, "publish")  # republished: no second signal
        await _commit(rt, "set", {"streak": 9})
    hatches = [e for e in rec.events if e.event_type == "ui.view.escape_hatch"]
    assert [e.data for e in hatches] == [{"address": "coach", "view": "today", "node_id": "custom"}]
    assert hatches[0].agent_name == "coach"


@pytest.mark.asyncio
async def test_retire_clears_cache(tmp_path):
    async with _runtime(tmp_path, EventBus()) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await rt.register_code("other", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        mid = await rt.send("t", "other", "publish", {})
        assert await rt.tick() == 1 and (await rt.inbox.get(mid)).status == "done"
        assert rt._live.cached("coach") == ["today"]  # internal: the last-emitted cache
        await rt.retire("coach")
        assert rt._live.cached("coach") == []
        assert rt._live.cached("other") == ["today"]


@pytest.mark.asyncio
async def test_builder_failure_falls_back_to_default_context(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    bus = EventBus()
    rec = Recorder(bus)

    async def builder(record):
        raise RuntimeError("query failed")

    try:
        async with _runtime(tmp_path, bus, view_context=builder) as rt:
            await rt.register_code("coach", Coach(), initial_state=_state())
            await _commit(rt, "publish")  # message done despite the failing builder
            await _commit(rt, "tick", {"id": "kick"})
            drills = (await rt.get("coach")).state["drills"]
            assert [d["checked"] for d in drills] == [True, False]
    finally:
        logger.remove(sink)
    assert [e.event_type for e in rec.view_events()] == ["ui.view.init", "ui.view.delta"]
    assert rec.view_events()[0].data["tree"] == _expected_tree(_today(), _state())
    failures = [line for line in logs if "query failed" in line]
    assert len(failures) == 1  # once per failure streak, not per call


@pytest.mark.asyncio
async def test_builder_returning_non_dict_falls_back(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)

    async def builder(record):
        return ["not", "a", "dict"]

    async with _runtime(tmp_path, bus, view_context=builder) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
    [event] = rec.view_events()
    assert event.data["tree"] == _expected_tree(_today(), _state())


@pytest.mark.asyncio
async def test_llm_commit_emits(tmp_path):
    def respond(messages, info: AgentInfo) -> ModelResponse:
        if sum(isinstance(m, ModelResponse) for m in messages) == 0:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="update_state", args={"patch": {"streak": 4}})]
            )
        output = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=output, args={"summary": "ok"})])

    spec = AssistantSpec(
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
        initial_state=_state(),
    )
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus, factory=AgentFactory(), model=FunctionModel(respond)) as rt:
        await rt.create("coach", spec)
        async with transaction(rt._db) as db:  # test-only: seed a stored view
            await ViewStore(db).put("coach", _today())
        await _commit(rt, "nudge")
    [event] = rec.view_events()
    assert event.event_type == "ui.view.init"
    assert event.data["tree"] == _expected_tree(_today(), _state(streak=4))
