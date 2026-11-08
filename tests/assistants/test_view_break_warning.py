"""``update_state`` warns when a patch breaks one of the assistant's views."""

import inspect
from functools import partial
from types import SimpleNamespace
from typing import Literal

import pytest
from pydantic import BaseModel, field_validator

import orqest.assistants.context as context_module
from orqest.assistants import AssistantRecord, WakeContext
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.llm import (
    MAX_VIEW_PROBLEM_CHARS,
    MAX_VIEW_PROBLEMS,
    NEARLY_OUT,
    build_runtime_tools,
)
from orqest.ui import UIComponentSpec, default_registry
from orqest.ui.view import ViewNode, ViewSpec, node_problems
from tests.assistants.test_runtime_llm import T0, Script, _runtime, _spec

EVENT = {"id": "e1", "title": "Swim", "start": "2026-11-08T07:00:00+00:00", "status": "planned"}
BAD = {**EVENT, "status": "booked"}


def _timeline(node_id: str = "tl", path: str = "state.booked") -> dict:
    return {"id": node_id, "component_type": "timeline", "bindings": {"events": path}}


def _page(*children: dict, name: str = "page") -> ViewSpec:
    root = {"id": "root", "component_type": "layout", "children": list(children)}
    return ViewSpec(name=name, root=ViewNode.model_validate(root))


def _tools(state, stored_views=(), request_limit=None, registry=None):
    registry = registry or default_registry()
    ctx = WakeContext(
        address="a",
        now=T0,
        state=state,
        state_schema=None,
        contracts=ContractRegistry(),
        ui_registry=registry,
        stored_views=list(stored_views),
    )
    record = AssistantRecord(
        address="a", kind="llm", status="active", version=1, state={}, state_schema=None
    )
    tools = build_runtime_tools(
        ctx,
        record,
        ContractRegistry(),
        [],
        known_addresses=frozenset(),
        ui_registry=registry,
        request_limit=request_limit,
    )
    run = SimpleNamespace(usage=SimpleNamespace(requests=3))  # the tools' RunContext
    return ctx, {t.name: partial(t.function, run) for t in tools}


def test_node_problems_names_the_degraded_node():
    spec = _page(_timeline())
    assert node_problems(spec, default_registry(), {"state": {"booked": [EVENT]}}) == []
    [(node, message)] = node_problems(spec, default_registry(), {"state": {"booked": [BAD]}})
    assert node == "tl" and "status" in message


@pytest.mark.asyncio
async def test_breaking_patch_warns_and_still_applies():
    ctx, tools = _tools({"booked": [EVENT]}, [_page(_timeline())])
    out = await tools["update_state"]({"booked": [BAD]})
    assert out.startswith("updated: booked (view problems: page/tl: ")
    assert "status" in out and out.endswith(")")
    assert "at node" not in out  # the node is named once, in the prefix
    assert ctx.state == {"booked": [BAD]}


@pytest.mark.asyncio
async def test_view_published_earlier_in_the_wake_is_checked():
    ctx, tools = _tools({"booked": [EVENT]})
    root = _page(_timeline()).root.model_dump()
    assert await tools["publish_view"]("page", root) == "published: page"
    out = await tools["update_state"]({"booked": [BAD]})
    assert out.startswith("updated: booked (view problems: page/tl: ")


@pytest.mark.asyncio
async def test_published_view_replaces_the_stored_one():
    stored = _page(_timeline())
    ctx, tools = _tools({"booked": [EVENT]}, [stored])
    unbound = {"id": "root", "component_type": "layout", "children": []}
    assert await tools["publish_view"]("page", unbound) == "published: page"
    assert await tools["update_state"]({"booked": [BAD]}) == "updated: booked"


@pytest.mark.asyncio
async def test_unrelated_key_skips_resolution(monkeypatch):
    calls = []

    def spy(*args, **kwargs):
        calls.append(args)
        return node_problems(*args, **kwargs)

    monkeypatch.setattr(context_module, "node_problems", spy)
    ctx, tools = _tools({"booked": [EVENT], "note": "x"}, [_page(_timeline())])
    assert await tools["update_state"]({"note": "y"}) == "updated: note"
    assert calls == []
    assert await tools["update_state"]({"booked": [EVENT, {**EVENT, "id": "e2"}]}) == (
        "updated: booked"
    )
    assert len(calls) == 2  # before and after, one view


@pytest.mark.asyncio
async def test_whole_state_binding_is_always_checked(monkeypatch):
    calls = []

    def spy(*args, **kwargs):
        calls.append(args)
        return node_problems(*args, **kwargs)

    monkeypatch.setattr(context_module, "node_problems", spy)
    whole = {"id": "j", "component_type": "json_viewer", "bindings": {"data": "state"}}
    _, tools = _tools({"note": "x"}, [_page(whole)])
    assert await tools["update_state"]({"note": "y"}) == "updated: note"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_existing_problems_are_not_repeated():
    views = [_page(_timeline(), _timeline("gone", "state.missing"))]
    ctx, tools = _tools({"booked": [BAD]}, views)
    # tl was already broken and "gone" already unresolved: nothing new.
    assert await tools["update_state"]({"booked": [BAD, EVENT]}) == "updated: booked"
    assert ctx.state["booked"] == [BAD, EVENT]


@pytest.mark.asyncio
async def test_deleting_a_bound_key_reports_the_new_unresolved_binding():
    ctx, tools = _tools({"booked": [EVENT]}, [_page(_timeline())])
    out = await tools["update_state"]({"booked": None})
    assert out == (
        "updated: booked (view problems: page/tl: binding 'state.booked' did not resolve)"
    )


@pytest.mark.asyncio
async def test_problems_are_capped():
    nodes = [_timeline(f"t{i}", f"state.k{i}") for i in range(5)]
    ctx, tools = _tools({f"k{i}": [EVENT] for i in range(5)}, [_page(*nodes)])
    out = await tools["update_state"]({f"k{i}": [BAD] for i in range(5)})
    head, _, rest = out.partition(" (view problems: ")
    assert head == "updated: k0, k1, k2, k3, k4"
    problems = rest.removesuffix(")").split("; ")
    assert len(problems) == MAX_VIEW_PROBLEMS == 3
    assert [p.split(": ")[0] for p in problems] == ["page/t0", "page/t1", "page/t2"]
    assert ctx.state["k4"] == [BAD]


class LongData(BaseModel):
    value: int

    @field_validator("value")
    @classmethod
    def _small(cls, v: int) -> int:
        if v > 1:
            raise ValueError("too big " * 60)
        return v


class LongBlock(UIComponentSpec[LongData]):
    component_type: Literal["long_block"] = "long_block"
    data: LongData


@pytest.mark.asyncio
async def test_problem_messages_are_truncated():
    registry = default_registry()
    registry.register(LongBlock)
    node = {"id": "n", "component_type": "long_block", "bindings": {"value": "state.v"}}
    _, tools = _tools({"v": 1}, [_page(node)], registry=registry)
    out = await tools["update_state"]({"v": 2})
    prefix = "updated: v (view problems: page/n: "
    assert out.startswith(prefix) and out.endswith("…)")
    assert len(out.removeprefix(prefix).removesuffix(")")) == MAX_VIEW_PROBLEM_CHARS == 200


@pytest.mark.asyncio
async def test_nudge_stays_last():
    _, tools = _tools({"booked": [EVENT]}, [_page(_timeline())], request_limit=4)
    out = await tools["update_state"]({"booked": [BAD]})
    suffix = NEARLY_OUT.format(used=3, limit=4)
    assert out.endswith(")" + suffix)
    assert out.startswith("updated: booked (view problems: page/tl: ")


@pytest.mark.asyncio
async def test_stored_view_from_an_earlier_wake_is_checked(tmp_path):
    schema = {"type": "object"}
    root = _page(_timeline()).root.model_dump()
    script = Script([("publish_view", {"name": "page", "root": root})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create(
            "swimming",
            _spec(allowed_contracts=[], state_schema=schema, initial_state={"booked": [EVENT]}),
        )
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        script.calls = [("update_state", {"patch": {"booked": [BAD]}})]
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        [ret] = script.returns
        assert ret.content.startswith("updated: booked (view problems: page/tl: ")
        record = await rt._conn()[2].get("swimming")
        assert record.state == {"booked": [BAD]}


def test_publish_view_is_async_like_update_state():
    # Sync tools run in worker threads: a publish and an update_state in one
    # response could then interleave, so the update would miss the new view.
    _, tools = _tools({})
    assert inspect.iscoroutinefunction(tools["publish_view"].func)
    assert inspect.iscoroutinefunction(tools["update_state"].func)


@pytest.mark.asyncio
async def test_publish_then_breaking_update_in_one_response(tmp_path):
    schema = {"type": "object"}
    root = _page(_timeline()).root.model_dump()
    script = Script(
        [
            ("publish_view", {"name": "page", "root": root}),
            ("update_state", {"patch": {"booked": [BAD]}}),
        ]
    )
    async with _runtime(tmp_path, script) as rt:
        await rt.create(
            "swimming",
            _spec(allowed_contracts=[], state_schema=schema, initial_state={"booked": [EVENT]}),
        )
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        out = {r.tool_name: r.content for r in script.returns}
    assert out["publish_view"] == "published: page"
    assert out["update_state"].startswith("updated: booked (view problems: page/tl: ")
