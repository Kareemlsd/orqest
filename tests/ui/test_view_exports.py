"""Public exports for views, plus the runnable snippet from docs/concepts/generative_ui.md."""

import importlib
import re
from pathlib import Path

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
    "unresolved_bindings",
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
    for name in ("ViewValidationError", "ViewSnapshot"):
        assert name in assistants.__all__
        assert getattr(assistants, name) is not None


def test_docs_snippet():
    # Executes the fenced Python block under "View specs and bindings" in
    # docs/concepts/generative_ui.md, so the doc cannot drift from the code.
    doc = (Path(__file__).parents[2] / "docs/concepts/generative_ui.md").read_text()
    section = doc.split("## View specs and bindings", 1)[1]
    code = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    exec(compile(code, "generative_ui.md", "exec"), {})
