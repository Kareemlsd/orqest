"""LLM assistants are told sends are asynchronous, and duplicate sends in one run are dropped."""

import pytest

from orqest.assistants import Contract, ContractRef
from orqest.assistants.llm import HOW_TO_ACT
from tests.assistants.test_runtime_llm import (
    LIST,
    Script,
    Sink,
    _contracts,
    _runtime,
    _spec,
    _with_planner,
)

ALREADY = "this wake — a reply arrives in a later wake; return your output now"
UNCHANGED = "unchanged: your state already has these values — do not repeat it; return your output when done"

SLOTS = Contract(
    address="planner",
    message_type="slots",
    payload_schema={
        "type": "object",
        "properties": {"day": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["day", "count"],
    },
    description="Ask for slots on a day.",
)


def test_how_to_act_explains_asynchronous_sends():
    text = HOW_TO_ACT.lower()
    for phrase in (
        "only queue messages",
        "delivered after this wake ends",
        "later wake",
        "never send the same request twice",
        "call a tool again to check on it",
        "batch independent calls",
        "return your output",
    ):
        assert phrase in text, phrase


async def _contents_after_one_tick(tmp_path, calls, *, contracts=None, spec=None):
    script = Script(calls)
    async with _runtime(tmp_path, script, contracts=contracts) as rt:
        await _with_planner(rt)
        await rt.create("swimming", spec or _spec())
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        sent = await rt.inbox.list(recipient="planner")
    return [r.content for r in script.returns], sent


@pytest.mark.asyncio
async def test_contract_tool_result_says_reply_comes_in_a_later_wake(tmp_path):
    [content], [req] = await _contents_after_one_tick(
        tmp_path, [("planner__time_request", {"count": 3})]
    )
    assert content == (
        f"queued: {req.id} (delivered after this wake ends; a reply arrives in a later wake"
        " — do not resend)"
    )


@pytest.mark.asyncio
async def test_identical_contract_send_in_one_run_is_queued_once(tmp_path):
    contents, sent = await _contents_after_one_tick(
        tmp_path,
        [("planner__time_request", {"count": 3})] * 3 + [("planner__time_request", {"count": 4})],
    )
    assert sorted(m.payload["count"] for m in sent) == [3, 4]
    [three] = [m for m in sent if m.payload == {"count": 3}]
    assert sum(c.startswith("queued: ") for c in contents) == 2
    assert sum(c.startswith(f"queued: {three.id} ") for c in contents) == 1
    assert contents.count(f"already queued: {three.id} {ALREADY}") == 2


@pytest.mark.asyncio
async def test_duplicate_detection_ignores_payload_key_order(tmp_path):
    contracts = _contracts()
    contracts.register(SLOTS)
    spec = _spec(
        allowed_contracts=[
            ContractRef(address="planner", message_type="time_request"),
            ContractRef(address="planner", message_type="slots"),
        ]
    )
    contents, sent = await _contents_after_one_tick(
        tmp_path,
        [
            ("planner__slots", {"day": "mon", "count": 2}),
            ("planner__slots", {"count": 2, "day": "mon"}),
            ("planner__time_request", {"count": 2}),  # same payload value, other type
        ],
        contracts=contracts,
        spec=spec,
    )
    assert sorted(m.type for m in sent) == ["slots", "time_request"]
    [slots] = [m for m in sent if m.type == "slots"]
    assert f"already queued: {slots.id} {ALREADY}" in contents


@pytest.mark.asyncio
async def test_failed_send_is_not_remembered_as_queued(tmp_path):
    contents, sent = await _contents_after_one_tick(
        tmp_path, [("planner__time_request", {"count": 0})] * 2
    )
    assert sent == []
    assert all(c.startswith("ERROR:") for c in contents)


@pytest.mark.asyncio
async def test_identical_reply_in_one_run_is_queued_once(tmp_path):
    script = Script()
    async with _runtime(tmp_path, script) as rt:
        await rt.register_code("asker", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.create("swimming", _spec(allowed_contracts=[]))
        mid = await rt.send("asker", "swimming", "question", {"q": "when?"})
        same = {"message_id": mid, "message_type": "answer", "payload": {"a": 1}}
        other = {"message_id": mid, "message_type": "answer", "payload": {"a": 2}}
        script.calls = [("reply_to_message", same)] * 2 + [("reply_to_message", other)]
        assert await rt.tick() == 1
        replies = await rt.inbox.list(recipient="asker")
    assert sorted(r.payload["a"] for r in replies) == [1, 2]
    [first] = [r for r in replies if r.payload == {"a": 1}]
    contents = [r.content for r in script.returns]
    assert contents.count(f"queued: {first.id} (delivered after this wake ends)") == 1
    assert contents.count(f"already queued: {first.id} {ALREADY}") == 1


async def _update_state_result(tmp_path, patch, initial=None):
    script = Script([("update_state", {"patch": patch})])
    spec = _spec(allowed_contracts=[], initial_state=initial or {"sessions_done": 0})
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", spec)
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        state = (await rt.get("swimming")).state
    [ret] = script.returns
    return ret.content, state


@pytest.mark.asyncio
async def test_update_state_names_changed_keys_instead_of_echoing_state(tmp_path):
    content, state = await _update_state_result(
        tmp_path, {"sessions_done": 0, "note": "x", "streak": 2}
    )
    assert content == "updated: note, streak"
    assert state == {"sessions_done": 0, "note": "x", "streak": 2}


@pytest.mark.asyncio
async def test_update_state_reports_nested_change_by_top_level_key(tmp_path):
    initial = {"sessions_done": 0, "plan": {"a": 0, "b": 1}}
    content, state = await _update_state_result(tmp_path, {"plan": {"a": 1}}, initial=initial)
    assert content == "updated: plan"
    assert state["plan"] == {"a": 1, "b": 1}


@pytest.mark.asyncio
async def test_update_state_reports_deleted_key(tmp_path):
    content, state = await _update_state_result(
        tmp_path, {"note": None}, initial={"sessions_done": 0, "note": "x"}
    )
    assert content == "updated: note"
    assert state == {"sessions_done": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("patch", [{}, {"sessions_done": 0}, {"gone": None}])
async def test_update_state_that_changes_nothing_says_so(tmp_path, patch):
    content, state = await _update_state_result(tmp_path, patch)
    assert content == UNCHANGED
    assert state == {"sessions_done": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), [(1, True), (0, False), (1, 1.0)])
async def test_update_state_compares_values_as_json(tmp_path, old, new):
    content, state = await _update_state_result(
        tmp_path, {"flag": new}, initial={"sessions_done": 0, "flag": old}
    )
    assert content == "updated: flag"
    assert state["flag"] == new and type(state["flag"]) is type(new)
