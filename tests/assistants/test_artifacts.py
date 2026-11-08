"""Artifact lifecycle over views: show, update, pin, dismiss, expire, act."""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from orqest.assistants import (
    AssistantRuntime,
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


class Env:
    def __init__(self, rt: AssistantRuntime, clock: Clock, bus: EventBus, shower: Shower):
        self.rt, self.clock, self.bus, self.shower = rt, clock, bus, shower
        self.events: list[tuple[str, dict]] = []
        bus.subscribe_all(lambda e: self.events.append((e.event_type, e.data)))

    async def show(self, id="plan", address="coach", **payload) -> None:
        await self.rt.send("app", address, "show", {"id": id, **payload})
        await self.rt.tick()

    def kinds(self) -> list[str]:
        return [t for t, _ in self.events if t.startswith("ui.artifact")]


@pytest_asyncio.fixture
async def env(tmp_path):
    clock, bus, shower = Clock(), EventBus(), Shower()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus) as rt:
        await rt.register_code("coach", shower)
        await rt.register_code("other", Shower())
        yield Env(rt, clock, bus, shower)


@pytest.fixture
def rt(env):
    return env.rt


async def test_show_creates_active_artifact_and_emits(env):
    await env.show(expires_in_s=60, allowed_actions=["done"], source_refs=["s1"])
    [meta] = await env.rt.list_artifacts()
    assert (meta.artifact_id, meta.address, meta.view_name) == ("plan", "coach", "art-plan")
    assert (meta.status, meta.version, meta.title) == ("active", 1, "Plan")
    assert meta.expires_at == T0 + timedelta(seconds=60) and meta.freshness == T0
    assert meta.allowed_actions == ["done"] and meta.source_refs == ["s1"]
    assert meta.search_text == "Plan show the plan"
    assert env.kinds() == ["ui.artifact.show"]
    assert [d for t, d in env.events if t == "ui.artifact.show"] == [
        {"artifact_id": "plan", "version": 1, "status": "active"}
    ]
    assert await env.rt.list_views("coach") == ["art-plan"]
    assert await env.rt.render_view("coach", "art-plan")


async def test_show_same_id_updates_and_bumps_version(env):
    await env.show()
    await env.show(text="changed", title="Plan v2")
    [meta] = await env.rt.list_artifacts()
    assert (meta.version, meta.title, meta.created_at, meta.updated_at) == (2, "Plan v2", T0, T0)
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.update"]
    view = await env.rt._view_store().get("coach", "art-plan")
    assert view.version == 2


async def test_same_id_twice_in_one_wake_last_wins_one_bump(env):
    await env.show()
    await env.rt.send("app", "coach", "twice", {})
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.version == 2
    view = await env.rt._view_store().get("coach", "art-plan")
    assert view.root.children[0].data["items"][0]["label"] == "second"


async def test_dismiss_keeps_it_searchable_but_not_active(env):
    await env.show(title="Evening swim")
    await env.rt.send("app", "coach", "dismiss", {"id": "plan"})
    await env.rt.tick()
    assert await env.rt.list_artifacts(status={"active", "pinned"}) == []
    [found] = await env.rt.search_artifacts("evening")
    assert found.status == "dismissed" and found.version == 1
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.dismiss"]
    assert await env.rt.render_view("coach", "art-plan")  # still renders from its snapshot


async def test_dismissing_twice_or_unknown_emits_nothing(env):
    await env.show()
    for _ in range(2):
        await env.rt.send("app", "coach", "dismiss", {"id": "plan"})
    await env.rt.send("app", "coach", "dismiss", {"id": "nope"})
    await env.rt.tick()
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.dismiss"]


async def test_dismissed_shown_again_becomes_active_with_a_new_version(env):
    await env.show()
    await env.rt.send("app", "coach", "dismiss", {"id": "plan"})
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
    assert await env.rt.render_view("coach", "art-plan")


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
        await rt.register_code("coach", Shower())
        await rt.send("app", "coach", "show", {"id": "plan", "expires_in_s": 5})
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
    pinned = await env.rt.pin_artifact("plan", True)
    assert pinned.status == "pinned"
    env.clock.advance(days=30)
    await env.rt.tick()
    [meta] = await env.rt.list_artifacts()
    assert meta.status == "pinned"
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.pin"]


async def test_pinned_artifact_updated_stays_pinned(env):
    await env.show()
    await env.rt.pin_artifact("plan", True)
    await env.show(text="newer")
    [meta] = await env.rt.list_artifacts()
    assert (meta.status, meta.version) == ("pinned", 2)
    assert env.kinds()[-1] == "ui.artifact.update"


async def test_pin_is_idempotent_and_unpin_returns_to_active(env):
    await env.show()
    await env.rt.pin_artifact("plan", True)
    await env.rt.pin_artifact("plan", True)
    assert (await env.rt.pin_artifact("plan", False)).status == "active"
    assert env.kinds() == ["ui.artifact.show", "ui.artifact.pin", "ui.artifact.pin"]


async def test_pin_unknown_or_dismissed_is_refused(env):
    with pytest.raises(UnknownArtifact):
        await env.rt.pin_artifact("nope", True)
    await env.show()
    await env.rt.send("app", "coach", "dismiss", {"id": "plan"})
    await env.rt.tick()
    with pytest.raises(ValueError, match="dismissed"):
        await env.rt.pin_artifact("plan", True)


async def test_expired_stays_expired_after_a_restart(tmp_path):
    clock, bus = Clock(), EventBus()
    events = []
    bus.subscribe_all(lambda e: events.append(e.event_type))
    path = tmp_path / "r.db"
    async with AssistantRuntime(path, clock=clock, bus=bus) as rt:
        await rt.register_code("coach", Shower())
        await rt.send("app", "coach", "show", {"id": "plan", "expires_in_s": 60})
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
        await env.rt.artifact_action("plan", "delete", {}, sender="app")
    assert await env.rt.inbox.list(recipient="coach", status="pending") == []


async def test_action_unknown_or_off_screen_is_refused(env):
    with pytest.raises(UnknownArtifact):
        await env.rt.artifact_action("nope", "done", {}, sender="app")
    await env.show(allowed_actions=["done"], expires_in_s=1)
    env.clock.advance(seconds=2)
    await env.rt.tick()
    with pytest.raises(ValueError, match="expired"):
        await env.rt.artifact_action("plan", "done", {}, sender="app")


async def test_allowed_action_reaches_the_assistant(env):
    await env.show(allowed_actions=["done"])
    mid = await env.rt.artifact_action("plan", "done", {"n": 1}, sender="app")
    message = await env.rt.inbox.get(mid)
    assert (message.sender, message.recipient, message.type) == ("app", "coach", "ui.action")
    await env.rt.tick()
    assert env.shower.actions == [{"artifact_id": "plan", "action": "done", "value": {"n": 1}}]


async def test_failed_run_shows_no_artifact(env):
    await env.rt.send("app", "coach", "boom", {})
    await env.rt.tick()
    assert await env.rt.list_artifacts() == []
    assert await env.rt.list_views("coach") == []
    assert env.kinds() == []


async def test_invalid_tree_is_refused_like_publish_view(env):
    bad = ViewNode(
        id="root", component_type="layout", children=[ViewNode(id="x", component_type="hologram")]
    )
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry

    ctx = WakeContext(
        address="coach", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ViewValidationError, match="hologram"):
        ctx.show_artifact("plan", intent="i", title="t", a11y_label="a", root=bad)
    assert ctx.artifacts == {}


@pytest.mark.parametrize("bad", ["../x", "a b", "", "x" * 61, "-x"])
async def test_bad_ids_are_refused(env, bad):
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry

    ctx = WakeContext(
        address="coach", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ValueError):
        ctx.show_artifact(bad, intent="i", title="t", a11y_label="a", root=tree())


async def test_search_matches_title_and_intent(env):
    await env.show("a", title="Evening swim", intent="plan the drills")
    await env.show("b", title="Groceries", intent="weekly list")
    assert [m.artifact_id for m in await env.rt.search_artifacts("swim")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("DRILLS plan")] == ["a"]
    assert [m.artifact_id for m in await env.rt.search_artifacts("weekly")] == ["b"]
    assert await env.rt.search_artifacts("100%") == []
    assert await env.rt.search_artifacts("") == []
    assert len(await env.rt.search_artifacts("e", limit=1)) == 1


async def test_second_address_cannot_take_an_artifact_id(env):
    await env.show("plan", address="coach")
    await env.show("plan", address="other")  # that wake's commit is refused
    [meta] = await env.rt.list_artifacts()
    assert (meta.address, meta.version) == ("coach", 1)
    assert await env.rt.list_views("other") == []
    [msg] = await env.rt.inbox.list(recipient="other")
    assert msg.status != "done"


async def test_publish_view_cannot_write_artifact_views(env):
    from orqest.assistants.context import WakeContext
    from orqest.assistants.contracts import ContractRegistry
    from orqest.ui.view import ViewSpec

    ctx = WakeContext(
        address="coach", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ViewValidationError, match="reserved"):
        ctx.publish_view(ViewSpec(name="art-plan", root=tree()))


async def test_artifact_id_cannot_take_over_an_existing_view(env):
    from orqest.assistants._db import transaction
    from orqest.ui.view import ViewSpec

    async with transaction(env.rt._db):
        await env.rt._view_store().put("coach", ViewSpec(name="art-plan", root=tree()))
    await env.show("plan")
    assert await env.rt.list_artifacts() == []
    view = await env.rt._view_store().get("coach", "art-plan")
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
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("t", "swimming", "nudge", {})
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
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("t", "swimming", "nudge", {})
        await rt.tick()
        assert [m.artifact_id for m in await rt.list_artifacts()] == ["plan"]
    results = [r.content for r in script.returns]
    assert results[0] == "shown: plan"
    assert all(r.startswith("ERROR:") for r in results[1:])
    assert "no such artifact" in results[4]


async def test_llm_cannot_use_another_assistants_artifact_id(tmp_path):
    script = Script([("show_artifact", SHOW)])
    async with _runtime(tmp_path, script) as rt:
        await rt.register_code("coach", Shower())
        await rt.send("app", "coach", "show", {"id": "plan"})
        await rt.tick()
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("t", "swimming", "nudge", {})
        await rt.tick()
        [meta] = await rt.list_artifacts()
        assert meta.address == "coach"
    assert [r.content for r in script.returns] == [
        "ERROR: that artifact id is taken; choose another"
    ]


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
