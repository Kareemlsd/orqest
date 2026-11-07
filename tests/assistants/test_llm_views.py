"""LLM runtime tools ``publish_view`` and ``describe_blocks``."""

import json

import pytest

from orqest.observability import EventBus
from tests.assistants.test_runtime_llm import Script, _runtime, _spec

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
    blocks = json.loads(ret.content)
    assert "items" in blocks["checklist"]["properties"]
    assert "importance" in blocks["hints"]["properties"]
    assert "unknown" not in blocks


@pytest.mark.asyncio
async def test_describe_blocks_unknown_type(tmp_path):
    script = Script([("describe_blocks", {"types": ["checklist", "nope"]})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        await rt.tick()
        [ret] = script.returns
    blocks = json.loads(ret.content)
    assert set(blocks) == {"checklist", "hints", "unknown"}
    assert blocks["unknown"] == ["nope"]
