"""State validation errors name where in the state they occurred."""

import pytest

from orqest.assistants.context import StateValidationError, validate_state

SCHEMA = {
    "type": "object",
    "properties": {
        "plan": {
            "type": "object",
            "properties": {
                "weeks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["label"],
                        "properties": {"label": {"type": "string"}, "km": {"type": "number"}},
                    },
                }
            },
        }
    },
}


def test_error_names_the_path_of_the_failing_value():
    state = {"plan": {"weeks": [{"label": "w1"}, {"km": 2}]}}
    with pytest.raises(StateValidationError) as info:
        validate_state(state, SCHEMA)
    assert str(info.value) == "at state.plan.weeks.1: 'label' is a required property"


def test_root_errors_say_at_state():
    with pytest.raises(StateValidationError) as info:
        validate_state({"x": 1}, {"type": "object", "required": ["goal"]})
    assert str(info.value) == "at state: 'goal' is a required property"


def test_up_to_three_errors_are_reported():
    state = {"plan": {"weeks": [{"km": "a"}, {"km": "b"}, {}, {}]}}
    with pytest.raises(StateValidationError) as info:
        validate_state(state, SCHEMA)
    lines = str(info.value).split("; ")
    assert len(lines) == 3
    assert all(line.startswith("at state.plan.weeks.") for line in lines)
