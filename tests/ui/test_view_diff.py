from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from orqest.ui import default_registry
from orqest.ui.spec import UIDeltaEvent
from orqest.ui.view import ResolvedView, ViewNode, ViewSpec, apply_deltas, diff_view, resolve_view

REG = default_registry()
EMPTY: dict = {}
CTX = {
    "state": {
        "done": 3,
        "drills": [{"id": "d1", "label": "4x50m", "checked": False}],
        "sessions": [],
    }
}


def _spec(version: int = 1) -> ViewSpec:
    return ViewSpec(
        name="main",
        version=version,
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[
                ViewNode(
                    id="done",
                    component_type="stat_tile",
                    data={"label": "Done"},
                    bindings={"value": "state.done"},
                ),
                ViewNode(
                    id="drills", component_type="checklist", bindings={"items": "state.drills"}
                ),
                ViewNode(
                    id="sessions", component_type="timeline", bindings={"events": "state.sessions"}
                ),
            ],
        ),
    )


SPEC = _spec()


def test_unchanged_view_has_no_deltas():
    rv = resolve_view(SPEC, REG, CTX)
    assert diff_view(rv, rv) == []


def test_changed_field_emits_one_replace():
    old = resolve_view(SPEC, REG, CTX)
    ticked = {
        "state": {**CTX["state"], "drills": [{"id": "d1", "label": "4x50m", "checked": True}]}
    }
    new = resolve_view(SPEC, REG, ticked)
    deltas = diff_view(old, new)
    assert deltas == [
        UIDeltaEvent(
            component_id="drills",
            component_type="checklist",
            op="replace",
            path="items",
            value=new.blocks["drills"]["data"]["items"],
        )
    ]
    assert deltas[0].value[0]["checked"] is True


def test_removed_and_added_keys():
    def rv(data):
        return ResolvedView(
            name="v",
            version=1,
            tree={},
            problems=[],
            blocks={"a": {"component_type": "t", "data": data, "metadata": {}}},
        )

    deltas = diff_view(rv({"x": 1, "y": 2}), rv({"y": 3, "z": 4}))
    assert [(d.op, d.path) for d in deltas] == [
        ("remove", "x"),
        ("replace", "y"),
        ("replace", "z"),
    ]


def test_component_type_change_requires_reinit():
    assert diff_view(resolve_view(SPEC, REG, EMPTY), resolve_view(SPEC, REG, CTX)) is None


def test_version_change_requires_reinit():
    assert diff_view(resolve_view(SPEC, REG, CTX), resolve_view(_spec(2), REG, CTX)) is None


def test_name_change_requires_reinit():
    other = SPEC.model_copy(update={"name": "other"})
    assert diff_view(resolve_view(SPEC, REG, CTX), resolve_view(other, REG, CTX)) is None


def test_apply_does_not_mutate_input():
    old = resolve_view(SPEC, REG, CTX)
    snapshot = {k: dict(v) for k, v in old.blocks.items()}
    new = resolve_view(SPEC, REG, {"state": {**CTX["state"], "done": 4}})
    out = apply_deltas(old.blocks, diff_view(old, new))
    assert out == new.blocks
    assert old.blocks == snapshot


def test_apply_rejects_unknown_op_and_id():
    blocks = resolve_view(SPEC, REG, CTX).blocks
    with pytest.raises(ValueError):
        apply_deltas(
            blocks,
            [
                UIDeltaEvent(
                    component_id="done",
                    component_type="stat_tile",
                    op="append",
                    path="value",
                    value=1,
                )
            ],
        )
    with pytest.raises(ValueError):
        apply_deltas(
            blocks,
            [
                UIDeltaEvent(
                    component_id="nope",
                    component_type="stat_tile",
                    op="replace",
                    path="value",
                    value=1,
                )
            ],
        )


_T0 = datetime(2026, 1, 1, tzinfo=UTC)


@st.composite
def _sessions(draw):
    n = draw(st.integers(0, 3))
    out = []
    for i in range(n):
        start = _T0 + timedelta(minutes=draw(st.integers(0, 10_000)))
        end = draw(st.none() | st.integers(0, 600).map(lambda m, s=start: s + timedelta(minutes=m)))
        out.append(
            {
                "id": f"s{i}",
                "title": draw(st.text(max_size=5)),
                "start": start,
                "end": end,
                "status": draw(st.sampled_from(["planned", "done", "missed", "cancelled"])),
            }
        )
    return out


_drills = st.integers(0, 3).flatmap(
    lambda n: st.tuples(*[st.booleans() for _ in range(n)]).map(
        lambda flags: [
            {"id": f"d{i}", "label": f"drill {i}", "checked": f} for i, f in enumerate(flags)
        ]
    )
)
_value = st.integers(-5, 5) | st.floats(-5, 5, allow_nan=False) | st.text(max_size=4)


@st.composite
def STATES(draw):  # noqa: N802
    state = {}
    for key, strat in (("done", _value), ("drills", _drills), ("sessions", _sessions())):
        if draw(st.integers(0, 4)) > 0:  # mostly present, sometimes omitted
            state[key] = draw(strat)
    return state


@settings(max_examples=200, deadline=None)
@given(old_state=STATES(), new_state=STATES())
def test_apply_diff_reproduces_new_render(old_state, new_state):
    old = resolve_view(SPEC, REG, {"state": old_state})
    new = resolve_view(SPEC, REG, {"state": new_state})
    deltas = diff_view(old, new)
    if deltas is None:
        assert old.blocks.keys() != new.blocks.keys() or any(
            old.blocks[k]["component_type"] != new.blocks[k]["component_type"] for k in new.blocks
        )
    else:
        assert apply_deltas(old.blocks, deltas) == new.blocks


def test_block_id_set_change_requires_reinit():
    def rv(*ids):
        return ResolvedView(
            name="v",
            version=1,
            tree={},
            problems=[],
            blocks={i: {"component_type": "t", "data": {"x": 1}, "metadata": {}} for i in ids},
        )

    assert diff_view(rv("a", "b"), rv("a")) is None
    assert diff_view(rv("a"), rv("a", "b")) is None
    assert diff_view(rv("a"), rv("b")) is None


def test_apply_rejects_component_type_mismatch():
    blocks = resolve_view(SPEC, REG, CTX).blocks
    delta = UIDeltaEvent(
        component_id="done", component_type="checklist", op="replace", path="value", value=1
    )
    with pytest.raises(ValueError, match="component_type"):
        apply_deltas(blocks, [delta])
