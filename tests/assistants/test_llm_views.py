"""LLM runtime tools ``publish_view`` and ``describe_blocks``."""

import json
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from orqest.assistants import AssistantRecord, StateValidationError, WakeContext
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.llm import build_runtime_tools
from orqest.observability import EventBus
from orqest.ui import UIComponentSpec, default_registry
from tests.assistants.test_runtime_llm import T0, Script, _runtime, _spec

ROOT = {
    "id": "root",
    "component_type": "layout",
    "children": [
        {
            "id": "drills",
            "component_type": "checklist",
            "data": {"items": [{"id": "kick", "label": "Kick sets", "checked": False}]},
        }
    ],
}


@pytest.mark.asyncio
async def test_llm_publishes_view(tmp_path):
    script = Script([("publish_view", {"name": "today", "root": ROOT})])
    bus = EventBus()
    seen = []
    bus.subscribe("ui.view.init", lambda e: seen.append(e))
    async with _runtime(tmp_path, script, bus=bus) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        [ret] = script.returns
        assert ret.content == "published: today"
        view = await rt._view_store().get("swimming", "today")
        assert view is not None and view.root.children[0].id == "drills"
    assert [e.data["view"] for e in seen] == ["today"]


@pytest.mark.asyncio
async def test_publish_view_errors_keep_previous_view(tmp_path):
    bad = {**ROOT, "children": [{"id": "x", "component_type": "hologram"}]}
    script = Script([("publish_view", {"name": "today", "root": ROOT})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        await rt.tick()
        before = await rt._view_store().get("swimming", "today")
        script.calls = [
            ("publish_view", {"name": "today", "root": bad}),
            ("publish_view", {"name": "today", "root": {"id": "r"}}),
        ]
        await rt.send("tester", "swimming", "nudge", {})
        await rt.tick()
        errors = {r.tool_call_id: r.content for r in script.returns}
        assert len(errors) == 2 and all(c.startswith("ERROR:") for c in errors.values())
        assert any("hologram" in c for c in errors.values())
        assert await rt._view_store().get("swimming", "today") == before


@pytest.mark.asyncio
async def test_describe_blocks_lists_new_blocks(tmp_path):
    script = Script([("describe_blocks", {})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        await rt.tick()
        [ret] = script.returns
    out = json.loads(ret.content)
    assert set(out) == {"blocks", "hints", "view_node", "unknown"}
    assert "items" in out["blocks"]["checklist"]["properties"]
    assert "importance" in out["hints"]["properties"]
    assert out["unknown"] == []
    node = out["view_node"]
    node_schema = node["schema"]["$defs"]["ViewNode"]
    assert node_schema["additionalProperties"] is False
    assert {"id", "component_type", "data", "bindings", "hints", "children"} <= set(
        node_schema["properties"]
    )
    for phrase in ("root must be a layout", "unique", "state.plan.today.drills.0"):
        assert phrase in node["note"]


@pytest.mark.asyncio
async def test_describe_blocks_unknown_type(tmp_path):
    script = Script([("describe_blocks", {"types": ["checklist", "nope", "nope", "hints"]})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        await rt.tick()
        [ret] = script.returns
    out = json.loads(ret.content)
    assert set(out["blocks"]) == {"checklist"}
    assert out["unknown"] == ["nope", "hints"]


class Opaque:  # not a pydantic model and has no schema
    pass


class DictData(UIComponentSpec[Any]):
    component_type: Literal["dict_block"] = "dict_block"
    data: dict[str, int]


class OpaqueData(UIComponentSpec[Any]):
    component_type: Literal["opaque_block"] = "opaque_block"
    data: Opaque


def _tools(registry, state=None):
    ctx = WakeContext(
        address="a",
        now=T0,
        state=state or {},
        state_schema=None,
        contracts=ContractRegistry(),
        ui_registry=registry,
    )
    record = AssistantRecord(
        address="a", kind="llm", status="active", version=1, state={}, state_schema=None
    )
    tools = build_runtime_tools(
        ctx, record, ContractRegistry(), [], known_addresses=frozenset(), ui_registry=registry
    )
    run = SimpleNamespace(usage=SimpleNamespace(requests=1))  # the tools' RunContext
    return ctx, {t.name: partial(t.function, run) for t in tools}


def test_describe_blocks_survives_third_party_data_annotations():
    registry = default_registry()
    registry.register(DictData)
    registry.register(OpaqueData)
    _, tools = _tools(registry)
    out = json.loads(tools["describe_blocks"](["dict_block", "opaque_block", "checklist"]))
    assert out["blocks"]["dict_block"] == {
        "additionalProperties": {"type": "integer"},
        "type": "object",
    }
    assert out["blocks"]["opaque_block"] is None
    assert "items" in out["blocks"]["checklist"]["properties"]
    assert out["unknown"] == []
    json.loads(tools["describe_blocks"]())  # all types, no raise


def _root(*children):
    return {"id": "root", "component_type": "layout", "children": list(children)}


@pytest.mark.asyncio
async def test_publish_view_reports_typo_keys_and_unresolved_bindings():
    ctx, tools = _tools(default_registry(), state={"done": 2})
    tile = {"id": "n", "component_type": "stat_tile", "data": {"label": "L"}}
    # The reviewer's probe: ``props`` instead of ``data`` is rejected, not dropped.
    out = await tools["publish_view"]("v", _root({**tile, "props": {"label": "x"}}))
    assert out.startswith("ERROR:") and "props" in out
    # A binding key that is not a field of the block's data is structural.
    out = await tools["publish_view"]("v", _root({**tile, "bindings": {"valeu": "state.done"}}))
    assert out == (
        "ERROR: unknown binding field 'valeu' at node 'n' (stat_tile data has no such field)"
    )
    # A layout may not bind its children.
    out = await tools["publish_view"](
        "v", _root({"id": "c", "component_type": "layout", "bindings": {"children": "state.x"}})
    )
    assert out.startswith("ERROR:") and "must not bind 'children'" in out
    assert ctx.views == []
    # An unresolved binding publishes, with a warning.
    out = await tools["publish_view"]("v", _root({**tile, "bindings": {"value": "state.x"}}))
    assert out == "published: v (warnings: binding 'state.x' did not resolve at node 'n')"
    out = await tools["publish_view"]("v", _root({**tile, "bindings": {"value": "state.done"}}))
    assert out == "published: v"
    assert [v.name for v in ctx.views] == ["v"]


@pytest.mark.asyncio
async def test_create_rejects_non_finite_initial_state(tmp_path):
    async with _runtime(tmp_path, Script()) as rt:
        with pytest.raises(StateValidationError):
            await rt.create(
                "swimming",
                _spec(allowed_contracts=[], state_schema={}, initial_state={"x": float("nan")}),
            )
