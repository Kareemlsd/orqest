import pytest
from pydantic import ValidationError

from orqest.ui import default_registry
from orqest.ui.components.layout import LayoutComponent
from orqest.ui.view import (
    BindingError,
    ViewNode,
    ViewSpec,
    fallback_view,
    resolve_path,
    resolve_view,
    validate_view,
)

CTX = {
    "state": {
        "plan": {"today": {"drills": [{"id": "d1", "label": "4×50m", "checked": False}]}},
        "done": 3,
    }
}


def _spec(*children, name="main"):
    return ViewSpec(
        name=name, root=ViewNode(id="root", component_type="layout", children=list(children))
    )


def _drills(path="state.plan.today.drills"):
    return ViewNode(id="drills", component_type="checklist", bindings={"items": path})


def test_binding_resolves_into_data():
    rv = resolve_view(_spec(_drills()), default_registry(), CTX)
    assert rv.blocks["drills"]["data"]["items"][0]["label"] == "4×50m"
    assert rv.problems == []


def test_missing_binding_becomes_placeholder():
    rv = resolve_view(_spec(_drills("state.plan.tomorrow.drills")), default_registry(), CTX)
    assert rv.blocks["drills"]["component_type"] == "text"
    assert "state.plan.tomorrow.drills" in rv.problems[0]


def test_invalid_data_becomes_placeholder():
    node = ViewNode(id="tile", component_type="stat_tile", bindings={"value": "state.plan"})
    rv = resolve_view(_spec(node), default_registry(), CTX)
    assert rv.blocks["tile"]["component_type"] == "text"
    assert len(rv.problems) == 1 and "tile" in rv.problems[0]


def test_unknown_component_type_becomes_placeholder():
    rv = resolve_view(_spec(ViewNode(id="x", component_type="nope")), default_registry(), CTX)
    assert rv.blocks["x"]["component_type"] == "text"
    assert rv.problems == ["unknown component_type 'nope' at node 'x'"]


def test_hints_and_view_name_in_metadata():
    node = ViewNode(
        id="drills",
        component_type="checklist",
        bindings={"items": "state.plan.today.drills"},
        hints={"importance": "primary", "size": "wide", "group": "g"},
    )
    rv = resolve_view(_spec(node, name="home"), default_registry(), CTX)
    meta = rv.blocks["drills"]["metadata"]
    assert meta == {
        "hints": {"importance": "primary", "size": "wide", "group": "g"},
        "view": "home",
    }
    # placeholders keep id, hints and view name
    bad = ViewNode(id="b", component_type="nope", hints={"importance": "glanceable"})
    rv2 = resolve_view(_spec(bad, name="home"), default_registry(), CTX)
    assert rv2.tree["data"]["children"][0]["component_id"] == "b"
    assert rv2.blocks["b"]["metadata"]["hints"]["importance"] == "glanceable"
    assert rv2.blocks["b"]["metadata"]["view"] == "home"


def test_tree_nests_children_like_layout_component():
    rv = resolve_view(_spec(_drills()), default_registry(), CTX)
    layout = LayoutComponent.model_validate(rv.tree)
    assert layout.data.children[0]["component_id"] == "drills"
    assert "children" not in rv.blocks["root"]["data"]


def test_degraded_layout_keeps_no_children():
    inner = ViewNode(
        id="inner",
        component_type="layout",
        bindings={"direction": "state.done"},
        children=[ViewNode(id="leaf", component_type="text", data={"content": "hi"})],
    )
    rv = resolve_view(_spec(inner), default_registry(), CTX)
    assert rv.blocks["inner"]["component_type"] == "text"
    assert "leaf" not in rv.blocks


def test_resolve_path_indexes_lists():
    assert resolve_path(CTX, "state.plan.today.drills.0.id") == "d1"


@pytest.mark.parametrize("path", ["state.nope", "state.plan.today.drills.5", "state.done.x"])
def test_resolve_path_errors(path):
    with pytest.raises(BindingError):
        resolve_path(CTX, path)


def test_duplicate_ids_across_nesting_rejected():
    with pytest.raises(ValidationError):
        _spec(
            ViewNode(
                id="a",
                component_type="layout",
                children=[ViewNode(id="root", component_type="text", data={"content": "x"})],
            )
        )


def test_children_only_on_layout():
    with pytest.raises(ValidationError):
        ViewNode(
            id="t",
            component_type="text",
            children=[ViewNode(id="c", component_type="text")],
        )
    with pytest.raises(ValidationError):
        ViewNode(id="l", component_type="layout", data={"children": []})


def test_root_must_be_layout():
    with pytest.raises(ValidationError):
        ViewSpec(name="main", root=ViewNode(id="root", component_type="text"))


@pytest.mark.parametrize("path", ["state..x", "1state", "state.-1"])
def test_bad_binding_path_rejected(path):
    with pytest.raises(ValidationError):
        ViewNode(id="n", component_type="text", bindings={"content": path})


def test_bad_ids_and_names_rejected():
    with pytest.raises(ValidationError):
        ViewNode(id="../x", component_type="text")
    with pytest.raises(ValidationError):
        _spec(name="bad name")


def test_fallback_view_renders_state():
    rv = resolve_view(fallback_view("main"), default_registry(), CTX)
    assert rv.problems == []
    assert rv.blocks["state"]["component_type"] == "json_viewer"
    assert rv.blocks["state"]["data"]["data"] == CTX["state"]


def test_spec_roundtrips_json():
    spec = _spec(_drills())
    assert ViewSpec.model_validate_json(spec.model_dump_json()) == spec


def test_validate_view_ignores_unresolved_bindings():
    spec = _spec(_drills("state.plan.tomorrow.drills"))
    assert validate_view(spec, default_registry(), CTX) == []
    assert resolve_view(spec, default_registry(), CTX).problems


def test_validate_view_reports_unknown_type_and_bad_literal_data():
    spec = _spec(
        ViewNode(id="x", component_type="nope"),
        ViewNode(id="t", component_type="text", data={"content": 5, "variant": "zzz"}),
    )
    problems = validate_view(spec, default_registry(), CTX)
    assert len(problems) == 2
    assert any("unknown component_type 'nope' at node 'x'" in p for p in problems)
    assert any("'t'" in p for p in problems)


def _one(node, ctx=CTX):
    rv = resolve_view(_spec(node), default_registry(), ctx)
    return rv


def test_non_serialisable_bound_object_degrades():
    node = ViewNode(id="j", component_type="json_viewer", bindings={"data": "state.obj"})
    rv = _one(node, {"state": {"obj": object()}})
    assert rv.blocks["j"]["component_type"] == "text" and len(rv.problems) == 1


def test_huge_index_and_unicode_digit_are_misses():
    huge = ViewNode(id="h", component_type="text", bindings={"content": "state.l." + "9" * 5000})
    rv = _one(huge, {"state": {"l": [1]}})
    assert rv.blocks["h"]["component_type"] == "text" and rv.problems
    with pytest.raises(BindingError):
        resolve_path({"l": ["a", "b", "c"]}, "l.²")
    with pytest.raises(BindingError):
        resolve_path({"l": [1]}, "l." + "9" * 5000)


def test_deep_nesting_degrades():
    deep: list = []
    cur = deep
    for _ in range(3000):
        nxt: list = []
        cur.append(nxt)
        cur = nxt
    node = ViewNode(id="d", component_type="json_viewer", bindings={"data": "state.deep"})
    rv = _one(node, {"state": {"deep": deep}})
    assert rv.blocks["d"]["component_type"] == "text" and rv.problems


def test_degraded_root_stays_layout():
    spec = ViewSpec(
        name="main",
        root=ViewNode(id="root", component_type="layout", bindings={"gap": "state.plan"}),
    )
    rv = resolve_view(spec, default_registry(), CTX)
    layout = LayoutComponent.model_validate(rv.tree)
    assert layout.component_id == "root"
    assert [c["component_id"] for c in layout.data.children] == ["root_unavailable"]
    assert rv.problems and "root_unavailable" in rv.blocks


def test_validate_view_sees_through_unresolved_bindings():
    bad_literal = ViewNode(
        id="t",
        component_type="text",
        data={"variant": "zz"},
        bindings={"content": "state.missing"},
    )
    nested = ViewNode(
        id="lay",
        component_type="layout",
        bindings={"gap": "state.missing"},
        children=[ViewNode(id="u", component_type="nope")],
    )
    problems = validate_view(_spec(bad_literal, nested), default_registry(), CTX)
    assert any("'t'" in p for p in problems)
    assert any("unknown component_type 'nope' at node 'u'" in p for p in problems)
    # a bound-field-only gap is not reported
    ok = ViewNode(id="ok", component_type="text", bindings={"content": "state.missing"})
    assert validate_view(_spec(ok), default_registry(), CTX) == []


def test_binding_trailing_newline_rejected():
    with pytest.raises(ValidationError):
        ViewNode(id="n", component_type="text", bindings={"content": "state.x\n"})


def test_resolve_view_does_not_mutate_inputs():
    import copy

    spec = _spec(_drills(), ViewNode(id="t", component_type="text", data={"content": "hi"}))
    ctx = copy.deepcopy(CTX)
    before = spec.model_dump()
    rv = resolve_view(spec, default_registry(), ctx)
    rv.blocks["drills"]["data"]["items"][0]["label"] = "changed"
    assert ctx == CTX and spec.model_dump() == before


def test_resolve_path_dict_key_zero():
    assert resolve_path({"a": {"0": "x"}}, "a.0") == "x"


# --- final fix wave (P2-R7) -------------------------------------------------


def _stat(binding: str = "state.x") -> ViewNode:
    return ViewNode(
        id="t", component_type="stat_tile", data={"label": "L"}, bindings={"value": binding}
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_bound_value_degrades_to_placeholder(bad):
    import json

    from orqest.ui.view import diff_view

    spec = _spec(_stat())
    ctx = {"state": {"x": bad}}
    rv = resolve_view(spec, default_registry(), ctx)
    assert rv.blocks["t"]["component_type"] == "text"
    assert rv.problems == ["data at node 't' is not strict JSON (NaN or infinity)"]
    json.dumps(rv.tree, allow_nan=False)  # the tree is strict JSON
    json.dumps(rv.blocks, allow_nan=False)
    assert diff_view(rv, resolve_view(spec, default_registry(), ctx)) == []  # no spurious deltas
    assert validate_view(spec, default_registry(), ctx) == []  # not a structural problem


def test_unknown_keys_rejected():
    from orqest.ui.view import Hints

    with pytest.raises(ValidationError, match="props"):
        ViewNode.model_validate({"id": "a", "component_type": "stat_tile", "props": {"label": "x"}})
    with pytest.raises(ValidationError, match="colour"):
        Hints.model_validate({"colour": "red"})
    with pytest.raises(ValidationError, match="title"):
        ViewSpec.model_validate(
            {"name": "v", "title": "x", "root": {"id": "r", "component_type": "layout"}}
        )


def test_binding_key_must_be_a_data_field():
    typo = ViewNode(
        id="t", component_type="stat_tile", data={"label": "L"}, bindings={"valeu": "state.x"}
    )
    spec = _spec(typo)
    expected = ["unknown binding field 'valeu' at node 't' (stat_tile data has no such field)"]
    # Structural: reported even when the path does not resolve, and the node degrades.
    assert validate_view(spec, default_registry(), {"state": {}}) == expected
    rv = resolve_view(spec, default_registry(), {"state": {"x": 1}})
    assert rv.blocks["t"]["component_type"] == "text" and rv.problems == expected


def test_layout_may_not_bind_children():
    with pytest.raises(ValidationError, match="must not bind 'children'"):
        ViewNode(id="c", component_type="layout", bindings={"children": "state.when"})


def _chain(depth: int) -> ViewNode:
    node = ViewNode(id=f"n{depth - 1}", component_type="text", data={"content": "x"})
    for i in range(depth - 2, -1, -1):
        node = ViewNode(id=f"n{i}", component_type="layout", children=[node])
    return node


def test_view_depth_cap():
    ViewSpec(name="v", root=_chain(16))
    with pytest.raises(ValidationError, match="deeper than 16"):
        ViewSpec(name="v", root=_chain(17))


def test_view_node_count_cap():
    def leaves(n):
        return [
            ViewNode(id=f"l{i}", component_type="text", data={"content": "x"}) for i in range(n)
        ]

    ViewSpec(name="v", root=ViewNode(id="root", component_type="layout", children=leaves(199)))
    with pytest.raises(ValidationError, match="more than 200 nodes"):
        ViewSpec(name="v", root=ViewNode(id="root", component_type="layout", children=leaves(200)))
