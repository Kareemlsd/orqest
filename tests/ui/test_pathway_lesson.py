import pytest
from pydantic import ValidationError

from orqest.ui import default_registry
from orqest.ui.components import LessonStepComponentData, PathwayComponentData
from orqest.ui.view import ViewNode, ViewSpec, diff_view, resolve_view

REG = default_registry()


def _steps(status="todo"):
    return [{"id": "s1", "title": "One", "status": status}]


def _lesson(**over):
    base = {"title": "T", "progress": 0.5, "objective": "o"}
    return LessonStepComponentData(**{**base, **over})


def test_both_are_in_the_default_registry():
    assert {"pathway", "lesson_step"} <= set(REG.list_types())


@pytest.mark.parametrize("bad", [-0.1, 1.1])
def test_progress_outside_0_to_1_is_refused(bad):
    with pytest.raises(ValidationError):
        PathwayComponentData(title="P", progress=bad)
    with pytest.raises(ValidationError):
        _lesson(progress=bad)


def test_more_than_three_cues_is_refused():
    _lesson(cues=["a", "b", "c"])
    with pytest.raises(ValidationError):
        _lesson(cues=["a", "b", "c", "d"])


@pytest.mark.parametrize("url", ["http://x.test/a.png", "ftp://x", "x.test/a.png"])
def test_non_https_media_is_refused(url):
    with pytest.raises(ValidationError):
        _lesson(media_url=url)


def test_https_and_absent_media_are_accepted():
    assert _lesson(media_url="https://x.test/a.png").media_url
    assert _lesson().media_url is None


def test_status_values_are_checked():
    with pytest.raises(ValidationError):
        PathwayComponentData(title="P", progress=0, steps=_steps("started"))
    with pytest.raises(ValidationError):
        _lesson(steps=[{"id": "s", "title": "x", "status": "nope"}])


def test_duplicate_step_ids_are_refused():
    with pytest.raises(ValidationError):
        PathwayComponentData(title="P", progress=0, steps=_steps() + _steps())


def test_bindings_resolve_in_a_view():
    spec = ViewSpec(
        name="main",
        version=1,
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[
                ViewNode(
                    id="p",
                    component_type="pathway",
                    data={"title": "P", "progress": 0.2},
                    bindings={"steps": "state.steps"},
                )
            ],
        ),
    )

    def ctx(status):
        return {"state": {"steps": _steps(status)}}

    old = resolve_view(spec, REG, ctx("todo"))
    new = resolve_view(spec, REG, ctx("done"))
    assert old.problems == [] and new.problems == []
    assert new.blocks["p"]["data"]["steps"][0]["status"] == "done"
    deltas = diff_view(old, new)
    assert [(d.op, d.path) for d in deltas] == [("replace", "steps")]
