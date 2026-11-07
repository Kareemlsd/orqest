"""Public exports for views, plus the runnable snippet from docs/concepts/generative_ui.md."""

import importlib

import pytest

UI_NAMES = [
    "ViewSpec",
    "ViewNode",
    "Hints",
    "ResolvedView",
    "BindingError",
    "resolve_view",
    "resolve_path",
    "validate_view",
    "diff_view",
    "apply_deltas",
    "fallback_view",
    "iter_nodes",
    "StatTileComponent",
    "ChecklistComponent",
    "TimelineComponent",
    "MapComponent",
    "MediaComponent",
]


@pytest.mark.parametrize("name", UI_NAMES)
def test_ui_exports(name):
    ui = importlib.import_module("orqest.ui")
    assert hasattr(ui, name)
    assert name in ui.__all__


def test_assistants_exports_view_validation_error():
    assistants = importlib.import_module("orqest.assistants")
    assert "ViewValidationError" in assistants.__all__
    assert assistants.ViewValidationError is not None


def test_docs_snippet():
    # Mirrors the "View specs and bindings" snippet in docs/concepts/generative_ui.md.
    from orqest.ui import (
        ViewNode,
        ViewSpec,
        apply_deltas,
        default_registry,
        diff_view,
        resolve_view,
    )

    registry = default_registry()
    view = ViewSpec(
        name="today",
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[
                ViewNode(
                    id="done",
                    component_type="stat_tile",
                    data={"label": "Drills done"},
                    bindings={"value": "state.done"},
                ),
                ViewNode(
                    id="missing",
                    component_type="stat_tile",
                    data={"label": "Streak"},
                    bindings={"value": "state.streak"},
                ),
            ],
        ),
    )

    before = resolve_view(view, registry, {"state": {"done": 2}})
    after = resolve_view(view, registry, {"state": {"done": 3}})

    assert before.blocks["done"]["data"]["value"] == 2
    assert before.blocks["missing"]["data"]["content"] == "Unavailable"
    assert before.problems == ["binding 'state.streak' did not resolve at node 'missing'"]

    deltas = diff_view(before, after)
    assert [(d.component_id, d.op, d.path, d.value) for d in deltas] == [
        ("done", "replace", "value", 3)
    ]
    assert apply_deltas(before.blocks, deltas) == after.blocks
