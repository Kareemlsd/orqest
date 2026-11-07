"""View snapshots per spec version; rollback restores them."""

from datetime import UTC, datetime

import pytest
from loguru import logger
from pydantic_ai.models.test import TestModel

from orqest.assistants import AssistantRuntime, AssistantSpec
from orqest.assistants._db import transaction
from orqest.assistants.views import ViewStore
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.observability import EventBus
from orqest.ui.view import ViewNode, ViewSpec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


def _view(name: str, kind: str) -> ViewSpec:
    data = {"label": "Streak"} if kind == "stat_tile" else {}
    bindings = {"value": "state.streak"} if kind == "stat_tile" else {"items": "state.drills"}
    return ViewSpec(
        name=name,
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[ViewNode(id="n", component_type=kind, data=data, bindings=bindings)],
        ),
    )


def _kind(view: ViewSpec | None) -> str | None:
    return None if view is None else view.root.children[0].component_type


def _spec(version: int) -> AssistantSpec:
    return AssistantSpec(
        version=version,
        agent=AgentSpec(
            name="coach",
            system_prompt="You coach.",
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        ),
        state_schema={"type": "object"},
        initial_state={"streak": 3, "drills": []},
    )


def _rt(tmp_path, bus: EventBus | None = None) -> AssistantRuntime:
    return AssistantRuntime(
        tmp_path / "r.db", clock=lambda: T0, bus=bus, factory=AgentFactory(), model=TestModel()
    )


async def _put(rt: AssistantRuntime, *views: ViewSpec) -> None:
    async with transaction(rt._db) as db:  # test-only: seed stored views
        for v in views:
            await ViewStore(db).put("coach", v)


async def _kinds(rt: AssistantRuntime) -> dict[str, str | None]:
    async with transaction(rt._db) as db:
        return {v.name: _kind(v) for v in await ViewStore(db).list("coach")}


async def _snapshot_rows(rt: AssistantRuntime) -> list[tuple[int, str]]:
    cur = await rt._db.execute("SELECT version, name FROM view_versions ORDER BY version, name")
    return [(r["version"], r["name"]) for r in await cur.fetchall()]


@pytest.mark.asyncio
async def test_rollback_restores_views_of_that_version(tmp_path):
    bus = EventBus()
    events = []
    bus.subscribe_all(events.append)
    async with _rt(tmp_path, bus) as rt:
        await rt.create("coach", _spec(1))
        await _put(rt, _view("page", "stat_tile"))
        await rt.redesign("coach", _spec(2))
        await _put(rt, _view("page", "checklist"), _view("extra", "stat_tile"))
        await rt.refresh_views("coach")
        events.clear()
        rec = await rt.rollback("coach", 1)
        assert rec.version == 3
        # v1's views came back; "extra" did not exist in v1 so it is gone.
        assert await _kinds(rt) == {"page": "stat_tile"}
        assert any(e.event_type == "ui.view.init" for e in events)
        removed = [e for e in events if e.event_type == "ui.view.remove"]
        assert [e.data["view"] for e in removed] == ["extra"]
        assert removed[0].data["address"] == "coach" and removed[0].data["seq"] >= 2
        snap = await rt.render_view("coach", "extra")  # fallback, not the stale cache
        assert snap.seq == 0
        events.clear()
        await _put(rt, _view("extra", "stat_tile"))  # identical to the removed one
        await rt.refresh_views("coach")
        assert [e.event_type for e in events if e.data.get("view") == "extra"] == ["ui.view.init"]


@pytest.mark.asyncio
async def test_rollback_without_snapshot_keeps_current_views(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(1))
        await rt.redesign("coach", _spec(2))  # snapshots v1 (no views: zero rows)
        await _put(rt, _view("page", "checklist"))
        await rt.rollback("coach", 1)
        assert await _kinds(rt) == {"page": "checklist"}


@pytest.mark.asyncio
async def test_redesign_snapshot_is_atomic(tmp_path, monkeypatch):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(1))
        await _put(rt, _view("page", "stat_tile"))

        async def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(type(rt._sched()), "sync_spec_wakes", boom)
        with pytest.raises(RuntimeError, match="boom"):
            await rt.redesign("coach", _spec(2))
        assert await _snapshot_rows(rt) == []
        assert await _kinds(rt) == {"page": "stat_tile"}
        assert (await rt.get("coach")).version == 1


@pytest.mark.asyncio
async def test_rollback_failure_after_restore_leaves_everything(tmp_path, monkeypatch):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(1))
        await _put(rt, _view("page", "stat_tile"))
        await rt.redesign("coach", _spec(2))
        await _put(rt, _view("page", "checklist"))
        before = await _snapshot_rows(rt)

        async def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(type(rt._sched()), "sync_spec_wakes", boom)
        with pytest.raises(RuntimeError, match="boom"):
            await rt.rollback("coach", 1)
        assert await _kinds(rt) == {"page": "checklist"}
        assert await _snapshot_rows(rt) == before
        assert (await rt.get("coach")).version == 2


@pytest.mark.asyncio
async def test_snapshot_replaces_same_version_rows(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(1))
        await _put(rt, _view("a", "stat_tile"), _view("b", "stat_tile"))
        async with transaction(rt._db) as db:
            await ViewStore(db).snapshot("coach", 1)
            await db.execute("DELETE FROM views WHERE name='b'")
            await ViewStore(db).snapshot("coach", 1)
        assert await _snapshot_rows(rt) == [(1, "a")]


@pytest.mark.asyncio
async def test_restore_without_rows_changes_nothing_and_skips_undecodable(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(1))
        await _put(rt, _view("page", "stat_tile"))
        async with transaction(rt._db) as db:
            store = ViewStore(db)
            assert await store.restore("coach", 9) is False
            await db.execute(
                "INSERT INTO view_versions (address, version, name, spec_json)"
                " VALUES ('coach', 2, 'bad', '{nope')"
            )
            logs: list[str] = []
            sink = logger.add(lambda m: logs.append(str(m)), level="ERROR")
            try:
                assert await store.restore("coach", 2) is False
            finally:
                logger.remove(sink)
            assert len(logs) == 1
        assert await _kinds(rt) == {"page": "stat_tile"}
