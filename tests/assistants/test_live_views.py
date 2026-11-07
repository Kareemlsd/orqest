"""Live view emission: ``ui.view.init`` / ``ui.view.delta``, snapshots, escape hatch."""

import asyncio
import time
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


# --- fix round 1 (P2-R6) ------------------------------------------------------


def _pair(order: tuple[str, str], *, importance: str = "secondary") -> ViewSpec:
    nodes = {
        "a": ViewNode(
            id="a",
            component_type="stat_tile",
            data={"label": "A", "value": 1},
            hints={"importance": importance},
        ),
        "b": ViewNode(id="b", component_type="stat_tile", data={"label": "B", "value": 2}),
    }
    return ViewSpec(
        name="today",
        root=ViewNode(id="root", component_type="layout", children=[nodes[i] for i in order]),
    )


class Republisher:
    async def handle(self, m, ctx):
        ctx.publish_view(ViewSpec.model_validate(m.payload["view"]))


async def _republish_cycle(tmp_path, first: ViewSpec, second: ViewSpec) -> list[AgentEvent]:
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Republisher(), initial_state={})
        await _commit(rt, "publish", {"view": first.model_dump(mode="json")})
        rec.clear()
        await _commit(rt, "publish", {"view": second.model_dump(mode="json")})
        snap = await rt.render_view("coach", "today")
    [event] = rec.view_events()
    assert event.event_type == "ui.view.init"
    assert event.data["tree"] == snap.tree
    return [event]


@pytest.mark.asyncio
async def test_republish_with_reordered_children_reinits(tmp_path):
    [event] = await _republish_cycle(tmp_path, _pair(("a", "b")), _pair(("b", "a")))
    assert [c["component_id"] for c in event.data["tree"]["data"]["children"]] == ["b", "a"]


@pytest.mark.asyncio
async def test_republish_with_changed_hints_reinits(tmp_path):
    [event] = await _republish_cycle(
        tmp_path, _pair(("a", "b")), _pair(("a", "b"), importance="primary")
    )
    a = event.data["tree"]["data"]["children"][0]
    assert a["metadata"]["hints"]["importance"] == "primary"


@pytest.mark.asyncio
async def test_identical_republish_emits_nothing(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        rec.clear()
        await _commit(rt, "publish")
    assert rec.view_events() == []


def _llm_runtime(tmp_path, bus, **kw) -> AssistantRuntime:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        output = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=output, args={"summary": "ok"})])

    return _runtime(tmp_path, bus, factory=AgentFactory(), model=FunctionModel(respond), **kw)


def _llm_spec(version: int = 1, state: dict | None = None) -> AssistantSpec:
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
        initial_state=_state() if state is None else state,
    )


async def _seed_view(rt: AssistantRuntime, view: ViewSpec) -> None:
    async with transaction(rt._db) as db:  # test-only: seed a stored view
        await ViewStore(db).put("coach", view)


@pytest.mark.asyncio
async def test_redesign_emits_migrated_state(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _llm_runtime(tmp_path, bus) as rt:
        await rt.create("coach", _llm_spec())
        await _seed_view(rt, _today())
        await _commit(rt, "nudge")  # first emission: init
        rec.clear()
        await rt.redesign("coach", _llm_spec(2), migrate=lambda s: {**s, "streak": 10})
    [event] = rec.view_events()
    assert event.event_type == "ui.view.delta"
    assert [(d["component_id"], d["value"]) for d in event.data["deltas"]] == [("streak", 10)]


@pytest.mark.asyncio
async def test_rollback_emits_restored_state(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _llm_runtime(tmp_path, bus) as rt:
        await rt.create("coach", _llm_spec())
        await _seed_view(rt, _today())
        await rt.redesign("coach", _llm_spec(2), migrate=lambda s: {**s, "streak": 10})
        rec.clear()
        await rt.rollback("coach", 1)
    [event] = rec.view_events()  # redesign already sent the init; this is the delta
    assert event.event_type == "ui.view.delta"
    assert [(d["component_id"], d["value"]) for d in event.data["deltas"]] == [("streak", 3)]


@pytest.mark.asyncio
async def test_hanging_builder_falls_back_within_its_budget(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    bus = EventBus()
    rec = Recorder(bus)

    async def builder(record):
        await asyncio.sleep(30)
        return {}

    try:
        async with _runtime(tmp_path, bus, view_context=builder, view_context_timeout_s=0.05) as rt:
            await rt.register_code("coach", Coach(), initial_state=_state())
            started = time.monotonic()
            await _commit(rt, "publish")  # message done, not timed out
            elapsed = time.monotonic() - started
    finally:
        logger.remove(sink)
    assert elapsed < 2  # run builder + emission builder each bounded by 0.05s
    [event] = rec.view_events()
    assert event.data["tree"] == _expected_tree(_today(), _state())
    assert any("view_context failed" in line and "TimeoutError" in line for line in logs)


def test_view_context_timeout_must_be_positive(tmp_path):
    with pytest.raises(ValueError, match="view_context_timeout_s"):
        _runtime(tmp_path, view_context_timeout_s=0)


@pytest.mark.parametrize(
    ("view_budget", "run_budget", "expected"),
    [(5.0, 300.0, 5.0), (5.0, 0.5, 0.5), (None, 0.5, 0.5), (0.1, None, 0.1), (None, None, None)],
)
def test_builder_budget_is_capped_by_run_timeout(tmp_path, view_budget, run_budget, expected):
    rt = _runtime(tmp_path, view_context_timeout_s=view_budget, run_timeout_s=run_budget)
    assert rt._view_context.timeout_s == expected  # internal: the effective builder budget


@pytest.mark.asyncio
async def test_render_view_leaves_existing_cache_entry_intact(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        await rt.render_view("coach", "today")
        rec.clear()
        await _commit(rt, "tick", {"id": "kick"})
    assert [e.event_type for e in rec.view_events()] == ["ui.view.delta"]


@pytest.mark.asyncio
async def test_two_addresses_emit_in_one_tick(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await rt.register_code("other", Coach(), initial_state=_state())
        await rt.send("t", "coach", "publish", {})
        await rt.send("t", "other", "publish", {})
        assert await rt.tick() == 2
    events = rec.view_events()
    assert sorted((e.event_type, e.data["address"]) for e in events) == [
        ("ui.view.init", "coach"),
        ("ui.view.init", "other"),
    ]


@pytest.mark.asyncio
async def test_render_view_on_paused_address(tmp_path):
    async with _runtime(tmp_path) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        await rt.pause("coach")
        snap = await rt.render_view("coach", "today")
    assert snap.tree == _expected_tree(_today(), _state())


class MutatingSubscriber:
    """Mutates every tree / delta payload it receives."""

    def __call__(self, event: AgentEvent) -> None:
        if "tree" in event.data:
            event.data["tree"]["data"]["children"].clear()
        for d in event.data.get("deltas", []):
            d["value"] = "corrupted"


@pytest.mark.asyncio
async def test_subscribers_cannot_corrupt_the_cache(tmp_path):
    bus = EventBus()
    rec = Recorder(bus)
    bus.subscribe_all(MutatingSubscriber())
    async with _runtime(tmp_path, bus) as rt:
        await rt.register_code("coach", Coach(), initial_state=_state())
        await _commit(rt, "publish")
        _, cached = rt._live._last[("coach", "today")]  # internal: the cached resolution
        assert len(cached.tree["data"]["children"]) == 2
        rec.clear()
        await _commit(rt, "tick", {"id": "kick"})
        await _commit(rt, "tick", {"id": "pull"})
    assert [e.event_type for e in rec.view_events()] == ["ui.view.delta", "ui.view.delta"]


class CancellingBus(EventBus):
    def __init__(self) -> None:
        super().__init__()
        self.broken = False

    async def emit(self, event: AgentEvent) -> None:
        if self.broken and event.event_type.startswith("ui.view."):
            raise KeyboardInterrupt  # any BaseException mid-send
        await super().emit(event)


@pytest.mark.asyncio
async def test_base_exception_mid_send_drops_cache_entry():
    from orqest.assistants.live_views import LiveViews

    bus = CancellingBus()
    live = LiveViews(bus, default_registry())
    await live.emit("coach", [_today()], {"state": _state()}, [])
    assert live.cached("coach") == ["today"]
    bus.broken = True
    with pytest.raises(KeyboardInterrupt):
        await live.emit("coach", [_today()], {"state": _state(streak=4)}, [])
    assert live.cached("coach") == []  # no stale entry: the next emission re-inits
