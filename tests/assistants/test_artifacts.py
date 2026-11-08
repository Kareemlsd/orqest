"""Artifact lifecycle over views: show, update, pin, dismiss, expire, act."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from loguru import logger

from orqest.assistants import (
    AssistantRuntime,
    Contract,
    ContractRegistry,
    ContractViolation,
    UnknownArtifact,
    ViewValidationError,
)
from orqest.observability import EventBus
from orqest.ui.view import ViewNode
from tests.assistants.test_compartment_tools import (
    LEAK,
    LEAK_UNCHECKED,
    SECRET,
    Scripted,
    stored,
    wake,
    world,
)
from tests.assistants.test_runtime_llm import Script, _runtime, _spec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)

pytestmark = pytest.mark.asyncio


def tree(text: str = "hello") -> ViewNode:
    item = {"id": "one", "label": text, "checked": False}
    child = ViewNode(id="list", component_type="checklist", data={"items": [item]})
    return ViewNode(id="root", component_type="layout", children=[child])


def root(text: str = "hello") -> dict:
    return tree(text).model_dump(mode="json")


def tree_text(snapshot) -> str:
    return json.dumps(snapshot.resolved.tree)


def bare_ctx():
    from orqest.assistants.context import WakeContext

    return WakeContext(
        address="helper", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


class Shower:
    """Code handler: ``show`` / ``dismiss`` / ``boom`` act on the payload; ``ui.action`` is kept."""

    def __init__(self) -> None:
        self.actions: list[dict] = []

    async def handle(self, m, ctx):
        p = dict(m.payload)
        if m.type == "show":
            ctx.show_artifact(
                p.pop("id"),
                intent=p.pop("intent", "show the plan"),
                title=p.pop("title", "Plan"),
                a11y_label="Plan",
                root=tree(p.pop("text", "hello")),
                **p,
            )
        elif m.type == "dismiss":
            ctx.dismiss_artifact(p["id"])
        elif m.type == "twice":
            for text in ("first", "second"):
                ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=tree(text))
        elif m.type == "boom":
            ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=tree())
            raise RuntimeError("boom")
        elif m.type == "ui.action":
            self.actions.append(m.payload)


class Fixed:
    """Shows an artifact whose text is its own, never in a message."""

    def __init__(self, text: str) -> None:
        self.text = text

    async def handle(self, m, ctx):
        if m.type == "show":
            ctx.show_artifact(
                "plan", intent=self.text, title=self.text, a11y_label="a", root=tree(self.text)
            )
        else:
            ctx.dismiss_artifact("plan")


class Env:
    def __init__(self, rt: AssistantRuntime, clock: Clock, bus: EventBus, shower: Shower):
        self.rt, self.clock, self.bus, self.shower = rt, clock, bus, shower
        self.events: list[tuple[str, dict]] = []
        bus.subscribe_all(lambda e: self.events.append((e.event_type, e.data)))

    async def dismiss(self, id="plan", address="helper") -> None:
        await self.rt.send("app", address, "dismiss", {"id": id})
        await self.rt.tick()

    async def show(self, id="plan", address="helper", **payload) -> None:
        await self.rt.send("app", address, "show", {"id": id, **payload})
        await self.rt.tick()

    def kinds(self) -> list[str]:
        return [t for t, _ in self.events if t.startswith("ui.artifact")]


@pytest_asyncio.fixture
async def env(tmp_path):
    clock, bus, shower = Clock(), EventBus(), Shower()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus) as rt:
        await rt.register_code("helper", shower)
        await rt.register_code("other", Shower())
        yield Env(rt, clock, bus, shower)


@pytest.fixture
def rt(env):
    return env.rt


async def test_show_creates_active_artifact_and_emits(env):
    await env.show(expires_in_s=60, allowed_actions=["done"], source_refs=["s1"])
    [meta] = await env.rt.list_artifacts()
    assert (meta.artifact_id, meta.address, meta.view_name) == ("plan", "helper", "art-plan")
    assert (meta.status, meta.version, meta.title) == ("active", 1, "Plan")
    assert meta.expires_at == T0 + timedelta(seconds=60) and meta.freshness == T0
    assert meta.allowed_actions == ["done"] and meta.source_refs == ["s1"]
    assert meta.search_text == "plan show the plan"
    assert env.kinds() == ["ui.artifact.show"]
    assert [d for t, d in env.events if t == "ui.artifact.show"] == [
        {"artifact_id": "plan", "version": 1, "status": "active"}
    ]
    assert await env.rt.list_views("helper") == ["art-plan"]
    assert "hello" in tree_text(await env.rt.render_view("helper", "art-plan"))


async def test_show_same_id_updates_and_bumps_version(env):
    await env.show()
    await env.show(text="changed", title="Plan v2")
    [meta] = await env.rt.list_artifacts()
    assert (meta.version, meta.title, meta.created_at, meta.updated_at) == (2, "Plan v2", T0, T0)
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.update"]
    view = await env.rt._view_store().get("helper", "art-plan")
    assert view.version == 2


async def test_same_id_twice_in_one_wake_last_wins_one_bump(env):
    await env.show()
    await env.rt.send("app", "helper", "twice", {})
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.version == 2
    view = await env.rt._view_store().get("helper", "art-plan")
    assert view.root.children[0].data["items"][0]["label"] == "second"


async def test_dismiss_keeps_it_searchable_but_not_active(env):
    await env.show(title="Evening review")
    await env.rt.send("app", "helper", "dismiss", {"id": "plan"})
    await env.rt.tick()
    assert await env.rt.list_artifacts(status={"active", "pinned"}) == []
    [found] = await env.rt.search_artifacts("evening")
    assert found.status == "dismissed" and found.version == 1
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.dismiss"]
    snap = await env.rt.render_view("helper", "art-plan")  # from its snapshot
    assert "hello" in tree_text(snap)
    assert await env.rt.list_views("helper") == []
    assert await env.rt._view_store().get("helper", "art-plan") is None


async def test_dismissing_twice_or_unknown_emits_nothing(env):
    await env.show()
    for _ in range(2):
        await env.rt.send("app", "helper", "dismiss", {"id": "plan"})
    await env.rt.send("app", "helper", "dismiss", {"id": "nope"})
    await env.rt.tick()
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.dismiss"]


async def test_dismissed_shown_again_becomes_active_with_a_new_version(env):
    await env.show()
    await env.rt.send("app", "helper", "dismiss", {"id": "plan"})
    await env.rt.tick()
    await env.show()
    [meta] = await env.rt.list_artifacts()
    assert (meta.status, meta.version) == ("active", 2)
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.dismiss", "ui.artifact.show"]


async def test_expiry_marks_it_expired_and_emits_once(env):
    await env.show(expires_in_s=60)
    await env.rt.tick()
    assert env.kinds() == ["ui.artifact.show"]
    env.clock.advance(seconds=61)
    await env.rt.tick()
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.status == "expired"
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.expire"]
    assert await env.rt.search_artifacts("plan")
    assert "hello" in tree_text(await env.rt.render_view("helper", "art-plan"))
    assert await env.rt.list_views("helper") == []


async def test_expiry_removes_the_live_view(env):
    seen = []
    env.bus.subscribe_all(lambda e: seen.append((e.event_type, e.data.get("view"))))
    await env.show(expires_in_s=60)
    env.clock.advance(seconds=61)
    await env.rt.tick()
    assert ("ui.view.remove", "art-plan") in seen


async def test_expired_shown_again_is_active_with_a_fresh_deadline(env):
    await env.show(expires_in_s=60)
    env.clock.advance(seconds=61)
    await env.rt.tick()
    await env.show(expires_in_s=60)
    [meta] = await env.rt.list_artifacts()
    assert meta.status == "active" and meta.expires_at == env.clock.now + timedelta(seconds=60)


async def test_expiry_in_run_forever(tmp_path):
    import asyncio

    clock, bus = Clock(), EventBus()
    seen = []
    bus.subscribe("ui.artifact.expire", lambda e: seen.append(e.data))
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus) as rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan", "expires_in_s": 5})
        await rt.tick()
        clock.advance(seconds=6)
        task = asyncio.create_task(rt.run_forever(poll_interval_s=0.01))
        for _ in range(100):
            if seen:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert seen == [{"artifact_id": "plan", "version": 1, "status": "expired"}]


async def test_pinned_never_expires(env):
    await env.show(expires_in_s=60)
    pinned = await env.rt.pin_artifact("helper", "plan", True)
    assert pinned.status == "pinned"
    env.clock.advance(days=30)
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.status == "pinned"
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.pin"]


async def test_pinned_artifact_updated_stays_pinned(env):
    await env.show()
    await env.rt.pin_artifact("helper", "plan", True)
    await env.show(text="newer")
    [meta] = await env.rt.list_artifacts()
    assert (meta.status, meta.version) == ("pinned", 2)
    assert env.kinds()[-1] == "ui.artifact.update"


async def test_pin_is_idempotent_and_unpin_returns_to_active(env):
    await env.show()
    await env.rt.pin_artifact("helper", "plan", True)
    await env.rt.pin_artifact("helper", "plan", True)
    assert (await env.rt.pin_artifact("helper", "plan", False)).status == "active"
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.pin", "ui.artifact.pin"]


async def test_unpin_of_an_unpinned_artifact_is_a_no_op(env):
    await env.show()
    meta = await env.rt.pin_artifact("helper", "plan", False)
    assert meta.status == "active"
    assert env.kinds() == ["ui.artifact.show"]


async def test_pin_unknown_raises(env):
    with pytest.raises(UnknownArtifact):
        await env.rt.pin_artifact("helper", "nope", True)


async def test_pin_a_dismissed_screen_keeps_its_snapshot(env):
    await env.show()
    await env.dismiss()
    pinned = await env.rt.pin_artifact("helper", "plan", True)
    assert (pinned.status, pinned.frozen) == ("pinned", True)
    assert "ui.artifact.pin" in env.kinds()
    assert "hello" in tree_text(await env.rt.render_view("helper", "art-plan"))
    assert await env.rt.list_views("helper") == []
    assert (await env.rt.pin_artifact("helper", "plan", False)).status == "dismissed"


async def test_pin_an_expired_screen_works_with_no_live_assistant(env):
    await env.show(expires_in_s=1)
    env.clock.advance(seconds=5)
    await env.rt.tick()
    await env.rt.retire("helper")
    assert (await env.rt.pin_artifact("helper", "plan", True)).status == "pinned"
    env.clock.advance(days=5)
    await env.rt.tick()
    assert (await env.rt.list_artifacts())[0].status == "pinned"


async def test_unpinning_a_live_one_brings_its_old_deadline_back(env):
    await env.show(expires_in_s=60)
    await env.rt.pin_artifact("helper", "plan", True)
    env.clock.advance(days=1)
    await env.rt.tick()
    assert (await env.rt.list_artifacts())[0].status == "pinned"
    assert (await env.rt.pin_artifact("helper", "plan", False)).status == "active"
    await env.rt.tick()  # its deadline passed long ago
    assert (await env.rt.list_artifacts())[0].status == "expired"
    assert env.kinds().count("ui.artifact.expire") == 1


async def test_a_model_cannot_dismiss_a_pinned_artifact(env):
    await env.show()
    await env.rt.pin_artifact("helper", "plan", True)
    await env.dismiss()
    [meta] = await env.rt.list_artifacts()
    assert (meta.status, meta.frozen) == ("pinned", False)
    assert "ui.artifact.dismiss" not in env.kinds()
    assert await env.rt.list_views("helper") == ["art-plan"]


async def test_expired_stays_expired_after_a_restart(tmp_path):
    clock, bus = Clock(), EventBus()
    events = []
    bus.subscribe_all(lambda e: events.append(e.event_type))
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=clock, bus=bus) as rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan", "expires_in_s": 60})
        await rt.tick()
        clock.advance(seconds=61)
        await rt.tick()
    assert events.count("ui.artifact.expire") == 1
    async with AssistantRuntime(path, clock=clock, bus=bus) as rt:
        await rt.tick()
        [meta] = await rt.list_artifacts()
        assert meta.status == "expired"
    assert events.count("ui.artifact.expire") == 1


async def test_expiry_emission_failure_never_breaks_a_tick(env):
    await env.show(expires_in_s=60)

    async def failing(event):
        raise RuntimeError("bus down")

    env.rt._bus = type("B", (), {"emit": staticmethod(failing)})()
    env.clock.advance(seconds=61)
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.status == "expired"


async def test_action_not_allowed_is_refused(env):
    await env.show(allowed_actions=["done"])
    with pytest.raises(ValueError, match="not allowed"):
        await env.rt.artifact_action("helper", "plan", "delete", {}, sender="app")
    assert await env.rt.inbox.list(recipient="helper", status="pending") == []


async def test_action_unknown_or_off_screen_is_refused(env):
    with pytest.raises(UnknownArtifact):
        await env.rt.artifact_action("helper", "nope", "done", {}, sender="app")
    await env.show(allowed_actions=["done"], expires_in_s=1)
    env.clock.advance(seconds=2)
    await env.rt.tick()
    with pytest.raises(ValueError, match="expired"):
        await env.rt.artifact_action("helper", "plan", "done", {}, sender="app")


async def test_allowed_action_reaches_the_assistant(env):
    await env.show(allowed_actions=["done"])
    mid = await env.rt.artifact_action("helper", "plan", "done", {"n": 1}, sender="app")
    message = await env.rt.inbox.get(mid)
    assert (message.sender, message.recipient, message.type) == ("app", "helper", "ui.action")
    await env.rt.tick()
    assert env.shower.actions == [{"artifact_id": "plan", "action": "done", "value": {"n": 1}}]


async def test_failed_run_shows_no_artifact(env):
    await env.rt.send("app", "helper", "boom", {})
    await env.rt.tick()
    assert await env.rt.list_artifacts() == []
    assert await env.rt.list_views("helper") == []
    assert env.kinds() == []


async def test_invalid_tree_is_refused_like_publish_view(env):
    bad = ViewNode(
        id="root", component_type="layout", children=[ViewNode(id="x", component_type="hologram")]
    )
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry

    ctx = WakeContext(
        address="helper", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ViewValidationError, match="hologram"):
        ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=bad)
    assert ctx.artifacts == {}


@pytest.mark.parametrize("bad", ["../x", "a b", "", "x" * 61, "-x"])
async def test_bad_ids_are_refused(env, bad):
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry

    ctx = WakeContext(
        address="helper", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ValueError):
        ctx.show_artifact(bad, intent="i", title="t", a11y_label="a", root=tree())


async def test_search_matches_title_and_intent(env):
    await env.show("a", title="Evening review", intent="plan the drills")
    await env.show("b", title="Groceries", intent="weekly list")
    assert [m.artifact_id for m in await env.rt.search_artifacts("review")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("DRILLS plan")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("weekly")] == ["b"]
    assert await env.rt.search_artifacts("100%") == []
    assert await env.rt.search_artifacts("") == []
    assert len(await env.rt.search_artifacts("e", limit=1)) == 1


async def test_two_addresses_can_use_the_same_id(env):
    await env.show("plan", address="helper", text="one")
    await env.show("plan", address="other", text="two")
    metas = {m.address: m for m in await env.rt.list_artifacts()}
    assert {a: m.version for a, m in metas.items()} == {"helper": 1, "other": 1}
    assert "one" in tree_text(await env.rt.render_view("helper", "art-plan"))
    assert "two" in tree_text(await env.rt.render_view("other", "art-plan"))
    await env.rt.pin_artifact("other", "plan", True)
    assert {m.address: m.status for m in await env.rt.list_artifacts()} == {
        "helper": "active",
        "other": "pinned",
    }
    await env.rt.retire("helper")
    await env.show("plan", address="other", text="three")  # unaffected by the other's retirement
    versions = {m.address: m.version for m in await env.rt.list_artifacts()}
    assert versions == {"helper": 1, "other": 2}


async def test_publish_view_cannot_write_artifact_views(env):
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry
    from orqest.ui.view import ViewSpec

    ctx = WakeContext(
        address="helper", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ViewValidationError, match="reserved"):
        ctx.publish_view(ViewSpec(name="art-plan", root=tree()))


async def test_artifact_id_cannot_take_over_an_existing_view(env):
    from orqest.assistants._db import transaction
    from orqest.ui.view import ViewSpec

    async with transaction(env.rt._db):
        await env.rt._view_store().put("helper", ViewSpec(name="art-plan", root=tree()))
    await env.show("plan")
    assert await env.rt.list_artifacts() == []
    view = await env.rt._view_store().get("helper", "art-plan")
    assert view.root.children[0].data["items"][0]["label"] == "hello"


# LLM tools


def llm_root():
    return root("hello")


SHOW = {
    "artifact_id": "plan",
    "intent": "show the plan",
    "title": "Plan",
    "a11y_label": "Plan",
    "root": root(),
}


async def test_llm_show_and_dismiss_artifact(tmp_path):
    script = Script(
        [
            ("show_artifact", {**SHOW, "expires_in_s": 30}),
            ("dismiss_artifact", {"artifact_id": "plan"}),
        ]
    )
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert await rt.list_artifacts() == []  # a dismissal after the show drops it
    assert {r.tool_name: r.content for r in script.returns} == {
        "show_artifact": "shown: plan",
        "dismiss_artifact": "dismissed: plan",
    }


async def test_llm_show_artifact_result_and_refusals(tmp_path):
    script = Script(
        [
            ("show_artifact", SHOW),
            ("show_artifact", {**SHOW, "artifact_id": "../x"}),
            ("show_artifact", {**SHOW, "expires_in_s": -1, "artifact_id": "b"}),
            ("show_artifact", {**SHOW, "artifact_id": "c", "root": {"id": "r"}}),
            ("dismiss_artifact", {"artifact_id": "ghost"}),
        ]
    )
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert [m.artifact_id for m in await rt.list_artifacts()] == ["plan"]
    results = [r.content for r in script.returns]
    assert results[0] == "shown: plan"
    assert all(r.startswith("ERROR:") for r in results[1:])
    assert "no such artifact" in results[4]


async def test_llm_can_use_an_id_another_assistant_has(tmp_path):
    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.register_code("briefer", Shower())
        await rt.send("app", "briefer", "show", {"id": "plan"})
        await rt.tick()
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert sorted(m.address for m in await rt.list_artifacts()) == ["briefer", "helper"]
    assert [r.content for r in script.returns] == ["shown: plan"]


# Leak guard


def secret_show(**over):
    return {**SHOW, **over}


@pytest.mark.parametrize(
    "call",
    [
        secret_show(root=root(SECRET)),
        secret_show(title=f"About {SECRET}"),
        secret_show(intent=f"Re {SECRET}"),
        secret_show(a11y_label=f"{SECRET} list"),
        secret_show(source_refs=[SECRET]),
        secret_show(allowed_actions=[SECRET]),
        secret_show(artifact_id="unique-secret-123"),
    ],
    ids=["tree", "title", "intent", "a11y", "source_refs", "actions", "id"],
)
async def test_show_artifact_with_a_stored_value_is_refused_and_buffers_nothing(tmp_path, call):
    script = Scripted([[("show_artifact", SHOW)], [("show_artifact", call)]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await wake(rt)
        artifacts = await rt.list_artifacts()
        assert [(m.artifact_id, m.version) for m in artifacts] == [("plan", 1)]
    assert script.results("show_artifact") == ["shown: plan", LEAK.format("note")]


async def test_refused_artifact_commits_nothing_new(tmp_path):
    script = Scripted([[("show_artifact", secret_show(title=SECRET))]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await wake(rt)
        assert await rt.list_artifacts() == []
        assert await rt.list_views("a") == []


async def test_unchecked_when_the_keeper_cannot_check(tmp_path):
    script = Scripted([[("show_artifact", SHOW)]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)

        async def broken(*a, **k):
            from orqest.compartments import CompartmentDenied

            raise CompartmentDenied("no")

        keeper.leak_check = broken
        await wake(rt)
        assert await rt.list_artifacts() == []
    assert script.results("show_artifact") == [LEAK_UNCHECKED]


async def test_no_grant_sees_no_change(tmp_path):
    script = Scripted([[("show_artifact", secret_show(title=SECRET))]])
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("somebody-else", "c", "read_write", approved_by="owner")
        await wake(rt)
        [meta] = await rt.list_artifacts()
        assert meta.title == SECRET


# Emission cannot stop the runtime


async def test_a_hung_subscriber_cannot_stall_expiry(tmp_path):
    clock, bus = Clock(), EventBus()
    hang = asyncio.Event()

    async def stuck(event):
        await hang.wait()

    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus, run_timeout_s=0.2) as rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan", "expires_in_s": 1})
        await rt.tick()
        bus.subscribe("ui.artifact.expire", stuck)
        clock.advance(seconds=2)
        await asyncio.wait_for(rt.tick(), 3)
        assert (await rt.list_artifacts())[0].status == "expired"
        hang.set()


@pytest.mark.parametrize("event", ["ui.artifact.expire", "ui.artifact.pin", "ui.artifact.delete"])
async def test_a_cancelled_subscriber_does_not_end_the_loop(tmp_path, event):
    clock, bus = Clock(), EventBus()

    async def cancelled(e):
        raise asyncio.CancelledError()

    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus) as rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan", "expires_in_s": 1})
        await rt.tick()
        bus.subscribe(event, cancelled)
        if event == "ui.artifact.expire":
            clock.advance(seconds=2)
            task = asyncio.create_task(rt.run_forever(0.01))
            await asyncio.sleep(0.3)
            assert not task.done()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert (await rt.list_artifacts())[0].status == "expired"
        elif event == "ui.artifact.pin":
            await rt.pin_artifact("helper", "plan", True)
        else:
            await rt.delete_artifact("helper", "plan")
            assert await rt.list_artifacts() == []


# Text, deadlines, search


async def test_unencodable_text_is_refused_when_buffered(env):
    ctx = bare_ctx()
    for field in ("title", "intent", "a11y_label"):
        fields = {"intent": "i", "title": "t", "a11y_label": "a", field: "bad \ud800"}
        with pytest.raises(ValueError, match="not valid text"):
            ctx.show_artifact("plan", root=tree(), **fields)
    with pytest.raises(ValueError):
        ctx.show_artifact(
            "plan", intent="i", title="t", a11y_label="a", root=tree(), source_refs=["\ud800"]
        )
    assert ctx.artifacts == {}


async def test_reshow_without_a_deadline_keeps_the_existing_one(env):
    await env.show(expires_in_s=60)
    await env.show(text="again")
    [meta] = await env.rt.list_artifacts()
    assert meta.expires_at == T0 + timedelta(seconds=60)
    env.clock.advance(seconds=30)
    await env.show(text="again", expires_in_s=600)
    [meta] = await env.rt.list_artifacts()
    assert meta.expires_at == env.clock.now + timedelta(seconds=600)


async def test_reshow_after_expiry_does_not_inherit_the_dead_deadline(env):
    await env.show(expires_in_s=1)
    env.clock.advance(seconds=5)
    await env.rt.tick()
    await env.show()
    env.clock.advance(seconds=5)
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert (meta.status, meta.expires_at) == ("active", None)


async def test_the_deadline_counts_from_commit_not_from_wake_start(tmp_path):
    clock = Clock()

    class Slow:
        async def handle(self, m, ctx):
            clock.advance(seconds=120)  # a long run
            ctx.show_artifact(
                "plan", intent="i", title="t", a11y_label="a", root=tree(), expires_in_s=60
            )

    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("helper", Slow())
        await rt.send("app", "helper", "go", {})
        await rt.tick()
        [meta] = await rt.list_artifacts()
        assert (meta.status, meta.expires_at) == ("active", clock.now + timedelta(seconds=60))


async def test_search_ignores_case_in_any_script(env):
    await env.show("a", title="Één plan", intent="x")
    await env.show("b", title="STRASSE", intent="x")
    assert [m.artifact_id for m in await env.rt.search_artifacts("één")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("ÉÉN")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("straße")] == ["b"]


async def test_search_escapes_like_wildcards(env):
    for i, title in enumerate(["a_b", "axb", "100%", "1000", "back\\slash", "backXslash"]):
        await env.show(f"t{i}", title=title, intent="x")

    async def titles(q):
        return sorted(m.title for m in await env.rt.search_artifacts(q))

    assert await titles("a_b") == ["a_b"]
    assert await titles("100%") == ["100%"]
    assert await titles("%") == ["100%"]
    assert await titles("_") == ["a_b"]
    assert await titles("back\\slash") == ["back\\slash"]
    assert await titles("\\") == ["back\\slash"]


async def test_search_is_bounded(env):
    await env.show("a", title="word", intent="x")
    assert await env.rt.search_artifacts("\ud800") == []
    many = "word " + "zzz " * 30  # the terms past the 20th are ignored, the rest must all match
    assert await env.rt.search_artifacts(many) == []
    assert len(await env.rt.search_artifacts("word " * 40)) == 1
    assert len(await env.rt.search_artifacts("word", limit=0)) == 1  # clamped up to 1
    assert len(await env.rt.search_artifacts("word", limit=10**9)) == 1
    assert len(await env.rt.search_artifacts("x" * 5000)) == 0
    assert len(await env.rt.search_artifacts("word" + " " * 2000 + "nothere")) == 1  # cut at 1000


async def test_action_value_must_be_a_dict(env):
    await env.show(allowed_actions=["done"])
    with pytest.raises(TypeError):
        await env.rt.artifact_action("helper", "plan", "done", ["x"], sender="app")


async def test_action_respects_the_assistants_contracts(tmp_path):
    contracts = ContractRegistry()
    contracts.register(
        Contract(
            address="helper",
            message_type="show",
            payload_schema={"type": "object"},
            description="d",
        )
    )
    async with AssistantRuntime(tmp_path / "r.db", clock=Clock(), contracts=contracts) as rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan", "allowed_actions": ["done"]})
        await rt.tick()
        with pytest.raises(ContractViolation):
            await rt.artifact_action("helper", "plan", "done", {}, sender="app")


async def test_a_corrupt_row_is_skipped_and_logged_once(env):
    await env.show("good")
    await env.show("bad", expires_in_s=1)
    await env.rt._db.execute("UPDATE artifacts SET source_refs_json='{' WHERE artifact_id='bad'")
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="ERROR")
    try:
        env.clock.advance(seconds=5)
        for _ in range(3):
            await env.rt.tick()
            assert [m.artifact_id for m in await env.rt.list_artifacts()] == ["good"]
    finally:
        logger.remove(sink)
    assert len([ln for ln in lines if "could not be decoded" in ln]) == 1


# Frozen trees


async def test_artifact_view_is_emitted_live_then_removed_on_dismissal(env):
    views = []
    env.bus.subscribe_all(lambda e: views.append((e.event_type, e.data.get("view"))))
    await env.show()
    assert ("ui.view.init", "art-plan") in views
    views.clear()
    await env.dismiss()
    assert ("ui.view.remove", "art-plan") in views
    views.clear()
    await env.show("other-one")
    assert all(v != "art-plan" for _, v in views)


async def test_a_frozen_artifact_costs_a_commit_nothing(env):
    for i in range(5):
        await env.show(f"t{i}")
        await env.dismiss(f"t{i}")
    assert await env.rt.list_views("helper") == []
    cur = await env.rt._db.execute("SELECT COUNT(*) FROM views")
    assert (await cur.fetchone())[0] == 0
    cur = await env.rt._db.execute("SELECT COUNT(*) FROM artifacts WHERE snapshot IS NOT NULL")
    assert (await cur.fetchone())[0] == 5


async def test_reshow_of_a_frozen_artifact_goes_live_again(env):
    await env.show(text="old")
    await env.dismiss()
    await env.show(text="new")
    assert await env.rt.list_views("helper") == ["art-plan"]
    cur = await env.rt._db.execute("SELECT snapshot FROM artifacts")
    assert (await cur.fetchone())[0] is None
    assert "new" in tree_text(await env.rt.render_view("helper", "art-plan"))


async def test_snapshot_is_resolved_against_state_when_frozen(tmp_path):
    clock = Clock()

    class Bound:
        async def handle(self, m, ctx):
            if m.type == "show":
                ctx.update_state({"items": [{"id": "a", "label": "from state", "checked": False}]})
                node = ViewNode(
                    id="l", component_type="checklist", bindings={"items": "state.items"}
                )
                ctx.show_artifact(
                    "plan",
                    intent="i",
                    title="t",
                    a11y_label="a",
                    root=ViewNode(id="root", component_type="layout", children=[node]),
                )
            elif m.type == "dismiss":
                ctx.update_state(
                    {"items": [{"id": "a", "label": "changed later", "checked": False}]}
                )
                ctx.dismiss_artifact("plan")

    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("helper", Bound(), initial_state={}, state_schema={"type": "object"})
        await rt.send("app", "helper", "show", {})
        await rt.tick()
        await rt.send("app", "helper", "dismiss", {})
        await rt.tick()
        text = tree_text(await rt.render_view("helper", "art-plan"))
        assert "changed later" in text  # as of the moment it was frozen
        await rt.send("app", "helper", "noop", {})
        await rt.tick()
        assert "changed later" in tree_text(await rt.render_view("helper", "art-plan"))


# Retire and delete


async def test_retire_freezes_artifacts_and_keeps_them_renderable(env):
    await env.show("a")
    await env.show("b")
    await env.rt.pin_artifact("helper", "b", True)
    await env.show("c", address="other")
    await env.rt.retire("helper")
    by_id = {m.artifact_id: m for m in await env.rt.list_artifacts() if m.address == "helper"}
    assert (by_id["a"].status, by_id["a"].frozen) == ("dismissed", True)
    assert (by_id["b"].status, by_id["b"].frozen) == ("pinned", True)
    assert [m.status for m in await env.rt.list_artifacts() if m.address == "other"] == ["active"]
    assert [d for t, d in env.events if t == "ui.artifact.dismiss"] == [
        {"artifact_id": "a", "version": 1, "status": "dismissed"}
    ]
    assert "hello" in tree_text(await env.rt.render_view("helper", "art-a"))
    assert "hello" in tree_text(await env.rt.render_view("helper", "art-b"))
    assert [m.artifact_id for m in await env.rt.search_artifacts("plan") if m.address == "helper"]
    with pytest.raises(ValueError, match="no longer on screen"):
        await env.rt.artifact_action("helper", "b", "done", {}, sender="app")
    cur = await env.rt._db.execute("SELECT COUNT(*) FROM views WHERE address='helper'")
    assert (await cur.fetchone())[0] == 0


async def test_delete_removes_the_text_for_real(tmp_path):
    secret = "ZEBRAQUARTZ-4417"
    clock, bus = Clock(), EventBus()
    seen = []
    bus.subscribe("ui.artifact.delete", lambda e: seen.append((e.agent_name, e.data)))
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=clock, bus=bus) as rt:
        await rt.register_code("helper", Shower())
        await rt.register_code("sec", Fixed(secret))
        await rt.send("app", "sec", "show", {})
        await rt.tick()
        await rt.send("app", "sec", "dismiss", {})
        await rt.tick()
        await rt.send("app", "helper", "show", {"id": "keep", "title": "other"})
        await rt.tick()
        with pytest.raises(UnknownArtifact):
            await rt.delete_artifact("sec", "nope")
        await rt.delete_artifact("sec", "plan")
        assert [m.artifact_id for m in await rt.list_artifacts()] == ["keep"]
        assert await rt.search_artifacts(secret) == []
        raw = b"".join(f.read_bytes() for f in tmp_path.glob("r.db*"))
    assert secret.encode() not in raw
    assert seen == [("sec", {"artifact_id": "plan", "version": 1, "status": "dismissed"})]


async def test_delete_of_a_live_artifact_removes_its_view(env):
    await env.show()
    await env.rt.delete_artifact("helper", "plan")
    assert await env.rt.list_views("helper") == []


# Rollback leaves artifacts alone


async def test_rollback_leaves_artifacts_alone(tmp_path):
    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.redesign("helper", _spec(allowed_contracts=[], version=2))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()  # artifact created after v1
        await rt.rollback("helper", 1)
        assert await rt.list_views("helper") == ["art-plan"]
        assert [m.status for m in await rt.list_artifacts()] == ["active"]

        script.calls = [("show_artifact", {**SHOW, "root": root("updated")})]
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()  # updated after the target version
        await rt.rollback("helper", 1)
        [meta] = await rt.list_artifacts()
        assert meta.version == 2
        assert "updated" in tree_text(await rt.render_view("helper", "art-plan"))
        cur = await rt._db.execute("SELECT name FROM view_versions WHERE name LIKE 'art-%'")
        assert await cur.fetchall() == []


# What the model sees and does


async def test_prompt_lists_the_assistants_artifacts(tmp_path):
    script = Script([("show_artifact", {**SHOW, "title": "Evening\nplan"})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert "## Your artifacts" not in script.prompts[0]
        script.calls = []
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        prompt = script.prompts[0]
        assert "## Your artifacts\n- plan: Evening plan" in prompt
        assert "show_artifact" in prompt.split("## Your artifacts")[1]
        await rt.pin_artifact("helper", "plan", True)
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert "- plan: Evening plan (pinned)" in script.prompts[0]


async def test_prompt_artifact_list_is_bounded(env):
    from orqest.assistants.artifacts import MAX_PROMPT_ARTIFACTS
    from orqest.assistants.llm import render_wake_prompt

    for i in range(MAX_PROMPT_ARTIFACTS + 5):
        await env.show(f"t{i}", title=f"title {i}")
    metas = await env.rt._artifact_store().list(address="helper")
    assert len(metas) == MAX_PROMPT_ARTIFACTS + 5
    record = await env.rt.get("helper")
    prompt = render_wake_prompt(
        record,
        [],
        [],
        T0,
        known_addresses=frozenset(),
        contracts=ContractRegistry(),
        artifacts=metas,
    )
    assert prompt.count("\n- t") == MAX_PROMPT_ARTIFACTS


async def test_model_cannot_dismiss_a_pinned_artifact(tmp_path):
    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        await rt.pin_artifact("helper", "plan", True)
        script.calls = [("dismiss_artifact", {"artifact_id": "plan"})]
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert "pinned" in script.returns[-1].content and "unpin" in script.returns[-1].content
        assert (await rt.list_artifacts())[0].status == "pinned"


async def test_show_refuses_an_id_that_names_a_legacy_view(tmp_path):
    from orqest.assistants._db import transaction
    from orqest.ui.view import ViewSpec

    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        async with transaction(rt._db):
            await rt._view_store().put("helper", ViewSpec(name="art-plan", root=tree()))
        await rt.send("t", "helper", "nudge", {})
        assert await rt.tick() == 1  # the run completes: the tool refused early
        assert "names one of your views" in script.returns[-1].content
        assert await rt.list_artifacts() == []


async def test_update_state_checks_artifacts_shown_in_the_same_wake(tmp_path):
    bound = {
        "id": "root",
        "component_type": "layout",
        "children": [
            {"id": "l", "component_type": "checklist", "bindings": {"items": "state.items"}}
        ],
    }
    good = [{"id": "a", "label": "x", "checked": False}]
    script = Scripted(
        [
            [("update_state", {"patch": {"items": good}})],
            [("show_artifact", {**SHOW, "root": bound})],
            [("update_state", {"patch": {"items": "not a list"}})],
        ]
    )
    async with world(tmp_path, script) as (rt, keeper):
        await wake(rt)
    last = script.results("update_state")[-1]
    assert "view problems: art-plan/l" in last


# Round 2


def _held_reader(path):
    import sqlite3

    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM artifacts").fetchall()
    return reader


def _files_hold(tmp_path, text: str) -> bool:
    return text.encode() in b"".join(f.read_bytes() for f in tmp_path.glob("r.db*"))


async def test_delete_with_a_held_reader_returns_fast_warns_and_purges_later(tmp_path):
    import time

    secret = "ZEBRAQUARTZ-9921"
    clock = Clock()
    path = tmp_path / "r.db"
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        async with AssistantRuntime(path, clock=clock) as rt:
            await rt.register_code("sec", Fixed(secret))
            await rt.send("app", "sec", "show", {})
            await rt.tick()
            reader = _held_reader(path)
            t0 = time.monotonic()
            await rt.delete_artifact("sec", "plan")
            assert time.monotonic() - t0 < 2
            assert await rt.list_artifacts() == []
            assert _files_hold(tmp_path, secret)  # still in the log
            assert any("purge pending" in ln and "'plan'" in ln for ln in lines)
            assert rt._purge_pending
            reader.close()
            await rt.tick()  # the next poll retries
            assert not rt._purge_pending
            assert not _files_hold(tmp_path, secret)
    finally:
        logger.remove(sink)


async def test_delete_restores_the_busy_timeout(env):
    await env.show()
    db = env.rt._conn()[0]
    before = (await (await db.execute("PRAGMA busy_timeout")).fetchone())[0]
    await env.rt.delete_artifact("helper", "plan")
    assert (await (await db.execute("PRAGMA busy_timeout")).fetchone())[0] == before


async def test_a_model_show_on_a_kept_screen_is_refused_and_ignored(tmp_path):
    script = Script([("show_artifact", {**SHOW, "root": root("model rewrite")})])
    async with _runtime(tmp_path, script) as rt:
        await rt.register_code("briefer", Shower())
        await rt.send("app", "briefer", "show", {"id": "plan"})
        await rt.tick()
        await rt.send("app", "briefer", "dismiss", {"id": "plan"})
        await rt.tick()
        await rt.pin_artifact("briefer", "plan", True)
        # the tool refuses
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.register_code("briefer2", Shower())
        assert "hello" in tree_text(await rt.render_view("briefer", "art-plan"))
        # code path: the commit ignores it
        lines = []
        sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
        try:
            await rt.send("app", "briefer", "show", {"id": "plan", "text": "rewrite"})
            await rt.tick()
        finally:
            logger.remove(sink)
        [meta] = await rt.list_artifacts()
        assert (meta.status, meta.frozen, meta.version) == ("pinned", True, 1)
        assert "hello" in tree_text(await rt.render_view("briefer", "art-plan"))
        assert any("ignored" in ln for ln in lines)
        # a pinned live one can still be updated
        await rt.send("app", "briefer", "show", {"id": "live"})
        await rt.tick()
        await rt.pin_artifact("briefer", "live", True)
        await rt.send("app", "briefer", "show", {"id": "live", "text": "newer"})
        await rt.tick()
        got = {m.artifact_id: m for m in await rt.list_artifacts()}
        assert (got["live"].status, got["live"].version) == ("pinned", 2)


async def test_the_tool_refuses_a_show_on_a_kept_screen(tmp_path):
    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("helper", _spec(allowed_contracts=[]))
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        script.calls = [("dismiss_artifact", {"artifact_id": "plan"})]
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        await rt.pin_artifact("helper", "plan", True)
        script.calls = [("show_artifact", {**SHOW, "root": root("rewrite")})]
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert "kept that artifact" in script.returns[-1].content
        [meta] = await rt.list_artifacts()
        assert (meta.version, meta.frozen) == (1, True)
        script.calls = []
        await rt.send("t", "helper", "nudge", {})
        await rt.tick()
        assert "plan: Plan (kept, read-only)" in script.prompts[0]
        assert "kept one is frozen" in script.prompts[0]


async def test_one_bound_for_a_whole_batch_of_events(tmp_path):
    import time

    clock, bus = Clock(), EventBus()

    async def slow(event):
        await asyncio.sleep(10)

    bus.subscribe("ui.artifact.expire", slow)
    lines = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        async with AssistantRuntime(
            tmp_path / "r.db", clock=clock, bus=bus, run_timeout_s=0.3
        ) as rt:
            await rt.register_code("helper", Shower())
            for i in range(6):
                await rt.send("app", "helper", "show", {"id": f"t{i}", "expires_in_s": 1})
            await rt.tick()
            clock.advance(seconds=5)
            t0 = time.monotonic()
            await rt.tick()
            assert time.monotonic() - t0 < 1.5  # not 6 x 0.3 s
            assert all(m.status == "expired" for m in await rt.list_artifacts())
    finally:
        logger.remove(sink)
    assert any("6 of 6 artifact events dropped" in ln for ln in lines)


async def test_an_idle_poll_opens_no_write_transaction(env):
    stmts = []
    await env.rt._db.set_trace_callback(stmts.append)
    await env.rt._expire_artifacts(env.clock.now)
    assert not [s for s in stmts if "BEGIN" in s]


async def test_update_state_reports_stored_views_of_live_artifacts():
    from orqest.assistants.context import WakeContext
    from orqest.ui.view import ViewSpec

    bound = ViewNode(
        id="root",
        component_type="layout",
        children=[ViewNode(id="l", component_type="checklist", bindings={"items": "state.items"})],
    )
    good = [{"id": "a", "label": "x", "checked": False}]
    stored = [ViewSpec(name="art-plan", root=bound), ViewSpec(name="today", root=bound)]
    ctx = WakeContext(
        address="helper",
        now=T0,
        state={"items": good},
        state_schema=None,
        contracts=ContractRegistry(),
        stored_views=stored,
    )
    before = ctx.state
    ctx.update_state({"items": "not a list"})
    breaks = ctx._view_breaks(before, ["items"])
    assert [b.split("/")[0] for b in breaks] == ["art-plan", "today"]
    # shown in this wake, it is checked too
    ctx.update_state({"items": good})
    ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=bound)
    before = ctx.state
    ctx.update_state({"items": "not a list"})
    assert "art-plan" in [b.split("/")[0] for b in ctx._view_breaks(before, ["items"])]


# Final fix wave


def _sql(path, query: str, *args) -> list[tuple]:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(query, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


class Stateful:
    """Holds private text in its state and shows a screen that doesn't bind it."""

    async def handle(self, m, ctx):
        if m.type == "show":
            ctx.update_state({"private": "STATE-SENTINEL-TEXT"})
            ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=tree())
        else:
            ctx.dismiss_artifact("plan")


async def test_render_view_of_a_deleted_or_unknown_artifact_never_shows_raw_state(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db", clock=Clock()) as rt:
        await rt.register_code("helper", Stateful())
        await rt.send("app", "helper", "show", {})
        await rt.tick()
        assert "STATE-SENTINEL-TEXT" not in tree_text(await rt.render_view("helper", "art-plan"))
        await rt.delete_artifact("helper", "plan")
        with pytest.raises(UnknownArtifact):
            await rt.render_view("helper", "art-plan")
        with pytest.raises(UnknownArtifact):
            await rt.render_view("helper", "art-never-was")
        # An ordinary name keeps its fallback.
        assert "STATE-SENTINEL-TEXT" in tree_text(await rt.render_view("helper", "main"))


async def test_render_view_of_an_undecodable_live_artifact_never_shows_raw_state(tmp_path):
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=Clock()) as rt:
        await rt.register_code("helper", Stateful())
        await rt.send("app", "helper", "show", {})
        await rt.tick()
        _sql(path, "UPDATE views SET spec_json='not json' WHERE name='art-plan'")
        with pytest.raises(UnknownArtifact):
            await rt.render_view("helper", "art-plan")


async def test_render_view_of_a_frozen_artifact_with_a_bad_snapshot_never_shows_raw_state(
    tmp_path,
):
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=Clock()) as rt:
        await rt.register_code("helper", Stateful())
        await rt.send("app", "helper", "show", {})
        await rt.tick()
        await rt.send("app", "helper", "dismiss", {})
        await rt.tick()
        _sql(path, "UPDATE artifacts SET snapshot='not json'")
        with pytest.raises(UnknownArtifact):
            await rt.render_view("helper", "art-plan")


@pytest.mark.parametrize("damage", ["UPDATE views SET spec_json='not json'", "DELETE FROM views"])
async def test_a_freeze_with_no_usable_view_keeps_an_empty_layout_not_the_state(tmp_path, damage):
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=Clock()) as rt:
        await rt.register_code("helper", Stateful())
        await rt.send("app", "helper", "show", {})
        await rt.tick()
        _sql(path, damage)
        await rt.send("app", "helper", "dismiss", {})
        await rt.tick()
        snap = await rt.render_view("helper", "art-plan")
        assert "STATE-SENTINEL-TEXT" not in tree_text(snap)
        assert snap.resolved.tree["component_type"] == "layout"
        assert snap.resolved.tree.get("children", []) == []
        [(raw,)] = _sql(path, "SELECT snapshot FROM artifacts")
        assert "STATE-SENTINEL-TEXT" not in raw


@pytest.fixture
def sqlite_build_without_secure_delete(monkeypatch):
    """Every new connection starts with the off setting python.org and Homebrew builds use."""
    import aiosqlite

    connect = aiosqlite.connect

    async def off(*args, **kwargs):
        db = await connect(*args, **kwargs)
        await db.execute("PRAGMA secure_delete=OFF")
        return db

    monkeypatch.setattr(aiosqlite, "connect", off)


async def test_secure_delete_is_on_from_the_open(tmp_path, sqlite_build_without_secure_delete):
    from orqest.assistants._db import open_db

    db = await open_db(tmp_path / "r.db")
    try:
        assert (await (await db.execute("PRAGMA secure_delete")).fetchone())[0] == 1
    finally:
        await db.close()


TEXTS = {
    "old": "OLDTEXT-ZEBRA-1111",
    "new": "NEWTEXT-QUARTZ-2222",
    "a": "AAAATEXT-ZEBRA-1111",
    "b": "BBBBTEXT-ZEBRA-2222",
}


class Versioned:
    """``show`` puts ``TEXTS[payload['text']]`` on screen, so messages never hold the text."""

    async def handle(self, m, ctx):
        if m.type == "show":
            text = TEXTS[m.payload["text"]]
            ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=tree(text))
        else:
            ctx.dismiss_artifact("plan")


@pytest.mark.parametrize("then", ["nothing", "update", "dismiss"])
async def test_delete_leaves_no_old_text_whatever_the_screen_went_through(
    tmp_path, then, sqlite_build_without_secure_delete
):
    async with AssistantRuntime(tmp_path / "r.db", clock=Clock()) as rt:
        await rt.register_code("helper", Versioned())
        await rt.send("app", "helper", "show", {"text": "old"})
        await rt.tick()
        await rt._truncate_wal()
        if then == "update":
            await rt.send("app", "helper", "show", {"text": "new"})
            await rt.tick()
        elif then == "dismiss":
            await rt.send("app", "helper", "dismiss", {})
            await rt.tick()
        await rt._truncate_wal()
        await rt.delete_artifact("helper", "plan")
        assert not _files_hold(tmp_path, TEXTS["old"])


async def test_two_concurrent_deletes_both_leave_nothing(
    tmp_path, sqlite_build_without_secure_delete
):
    async with AssistantRuntime(tmp_path / "r.db", clock=Clock()) as rt:
        for name in ("a", "b"):
            await rt.register_code(name, Versioned())
            await rt.send("app", name, "show", {"text": name})
        await rt.tick()
        await rt._truncate_wal()
        await asyncio.gather(rt.delete_artifact("a", "plan"), rt.delete_artifact("b", "plan"))
        assert not _files_hold(tmp_path, TEXTS["a"])
        assert not _files_hold(tmp_path, TEXTS["b"])


async def test_delete_on_a_retired_assistant_does_not_bring_its_screens_back(tmp_path):
    bus = EventBus()
    events: list[str] = []
    bus.subscribe_all(lambda e: events.append(e.event_type))
    script = Scripted(
        [[("show_artifact", SHOW), ("publish_view", {"name": "page", "root": root()})]]
    )
    async with world(tmp_path, script, bus=bus, default_views=("main",)) as (rt, _keeper):
        await wake(rt)
        await rt.retire("a")
        events.clear()
        await rt.delete_artifact("a", SHOW["artifact_id"])
    assert events == ["ui.artifact.delete"]


async def test_retiring_with_nothing_to_freeze_does_not_call_the_view_context(tmp_path):
    calls = []

    async def builder(record):
        calls.append(record.address)
        return {}

    async with AssistantRuntime(tmp_path / "r.db", clock=Clock(), view_context=builder) as rt:
        await rt.register_code("empty", Shower())
        await rt.retire("empty")
        assert calls == []
        await rt.register_code("frozen", Shower())
        await rt.send("app", "frozen", "show", {"id": "plan"})
        await rt.tick()
        await rt.send("app", "frozen", "dismiss", {"id": "plan"})
        await rt.tick()
        calls.clear()
        await rt.retire("frozen")
        assert calls == []


async def test_a_builder_refreshing_during_a_retire_is_refused_at_once(tmp_path):
    import time

    runtimes: list[AssistantRuntime] = []
    outcomes: list[str] = []

    async def builder(record):
        try:
            await runtimes[0].refresh_views(record.address)
            outcomes.append("refreshed")
        except RuntimeError:
            outcomes.append("refused")
        return {}

    rt = AssistantRuntime(
        tmp_path / "r.db", clock=Clock(), view_context=builder, view_context_timeout_s=3.0
    )
    runtimes.append(rt)
    async with rt:
        await rt.register_code("helper", Shower())
        await rt.send("app", "helper", "show", {"id": "plan"})
        await rt.tick()
        outcomes.clear()
        started = time.monotonic()
        await rt.retire("helper")
        assert time.monotonic() - started < 2
    assert outcomes == ["refused"]


async def test_opening_with_a_busy_reader_sets_no_pending_purge(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=Clock()) as rt:
        await rt.register_code("helper", Shower())
    reader = _held_reader(path)
    try:
        writer = sqlite3.connect(path)
        writer.execute("CREATE TABLE IF NOT EXISTS z(a)")
        writer.execute("INSERT INTO z VALUES (1)")
        writer.commit()
        writer.close()
        calls = []
        async with AssistantRuntime(path, clock=Clock()) as rt:
            assert not rt._purge_pending
            original = rt._truncate_wal

            async def counting():
                calls.append(1)
                return await original()

            rt._truncate_wal = counting  # type: ignore[method-assign]
            await rt.tick()
        assert calls == []  # a poll has nothing to retry
    finally:
        reader.close()


async def test_opening_truncates_a_log_a_previous_run_left(tmp_path):
    import sqlite3

    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=Clock()):
        pass
    other = sqlite3.connect(path)  # keeps the log from being removed at its close
    try:
        other.execute("PRAGMA wal_autocheckpoint=0")
        other.execute("CREATE TABLE z(a)")
        other.execute("INSERT INTO z VALUES ('LEFT-IN-THE-LOG')")
        other.commit()
        assert (tmp_path / "r.db-wal").stat().st_size > 0
        async with AssistantRuntime(path, clock=Clock()):
            assert (tmp_path / "r.db-wal").stat().st_size == 0
    finally:
        other.close()


async def test_show_and_dismiss_in_one_response_end_dismissed(tmp_path):
    dismiss = ("dismiss_artifact", {"artifact_id": SHOW["artifact_id"]})
    script = Scripted([[("show_artifact", SHOW)]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)  # the read grant makes show_artifact wait on the keeper
        await wake(rt)
        script.steps = [[("show_artifact", {**SHOW, "title": "Newer"}), dismiss]]
        await wake(rt)
        [meta] = await rt.list_artifacts()
        assert meta.status == "dismissed"
        assert meta.frozen


async def test_a_live_artifact_broken_by_a_later_wake_is_reported(tmp_path):
    bound = {
        "id": "root",
        "component_type": "layout",
        "children": [
            {"id": "l", "component_type": "checklist", "bindings": {"items": "state.items"}}
        ],
    }
    good = [{"id": "a", "label": "x", "checked": False}]
    script = Scripted(
        [
            [("update_state", {"patch": {"items": good}})],
            [("show_artifact", {**SHOW, "root": bound})],
        ]
    )
    async with world(tmp_path, script) as (rt, _keeper):
        await wake(rt)
        script.steps = [[("update_state", {"patch": {"items": "not a list"}})]]
        await wake(rt)
    assert "view problems: art-plan/l" in script.results("update_state")[-1]


async def test_a_frozen_artifact_is_not_reported_by_a_later_wake(tmp_path):
    bound = {
        "id": "root",
        "component_type": "layout",
        "children": [
            {"id": "l", "component_type": "checklist", "bindings": {"items": "state.items"}}
        ],
    }
    good = [{"id": "a", "label": "x", "checked": False}]
    script = Scripted(
        [
            [("update_state", {"patch": {"items": good}})],
            [("show_artifact", {**SHOW, "root": bound})],
            [("dismiss_artifact", {"artifact_id": SHOW["artifact_id"]})],
        ]
    )
    async with world(tmp_path, script) as (rt, _keeper):
        await wake(rt)
        script.steps = [[("update_state", {"patch": {"items": "not a list"}})]]
        await wake(rt)
    assert "view problems" not in script.results("update_state")[-1]


async def test_is_owner_turn_defaults_to_the_constructors_senders(tmp_path):
    seen: dict[str, bool] = {}
    box: list = []

    async def check() -> None:
        rt, message = box
        seen["default"] = await rt.is_owner_turn(message)
        seen["explicit"] = await rt.is_owner_turn(message, frozenset({"someone"}))

    async with world(tmp_path, Scripted(before={1: check})) as (rt, _keeper):
        box.extend([rt, await rt.send("owner", "a", "nudge", {})])
        await rt.tick()
    assert seen == {"default": True, "explicit": False}
