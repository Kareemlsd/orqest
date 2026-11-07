from datetime import UTC, datetime, time

import pytest
from pydantic import BaseModel, ValidationError

from orqest.assistants import AssistantSpec, Message, Wake
from orqest.autonomy.spec import AgentSpec, ToolSpec

NOW = datetime(2026, 11, 7, tzinfo=UTC)
STATE = {
    "type": "object",
    "properties": {"sessions_done": {"type": "integer"}},
    "required": ["sessions_done"],
}


def _agent(**kw):
    return AgentSpec(
        name="swimming",
        system_prompt="You coach swimming.",
        output_schema={"type": "object", "properties": {"summary": {"type": "string"}}},
        **kw,
    )


def test_spec_roundtrips_json():
    s = AssistantSpec(
        agent=_agent(),
        state_schema=STATE,
        initial_state={"sessions_done": 0},
        schedule=[Wake(kind="weekly", at_time=time(18), weekday=6)],
    )
    assert AssistantSpec.model_validate_json(s.model_dump_json()) == s


def test_spec_rejects_output_type():
    class Out(BaseModel):
        x: int

    with pytest.raises(ValidationError, match="output_schema"):
        AssistantSpec(
            agent=AgentSpec(name="a", system_prompt="p", output_type=Out),
            state_schema=STATE,
            initial_state={"sessions_done": 0},
        )


def test_spec_rejects_missing_output_schema():
    with pytest.raises(ValidationError, match="output_schema"):
        AssistantSpec(
            agent=AgentSpec(name="a", system_prompt="p"),
            state_schema=STATE,
            initial_state={"sessions_done": 0},
        )


def test_spec_rejects_agent_tools():
    with pytest.raises(ValidationError, match="allowed_contracts"):
        AssistantSpec(
            agent=_agent(tools=[ToolSpec(name="t", description="d")]),
            state_schema=STATE,
            initial_state={"sessions_done": 0},
        )


def test_spec_rejects_invalid_state_schema():
    with pytest.raises(ValidationError):
        AssistantSpec(agent=_agent(), state_schema={"type": "bogus"})


def test_spec_rejects_initial_state_not_matching_schema():
    with pytest.raises(ValidationError):
        AssistantSpec(agent=_agent(), state_schema=STATE, initial_state={})


def test_message_type_grammar():
    m = Message(sender="a", recipient="b", type="ui.action", available_at=NOW, created_at=NOW)
    assert m.status == "pending" and m.attempts == 0 and m.id
    with pytest.raises(ValidationError):
        Message(sender="a", recipient="b", type="Bad Type", available_at=NOW, created_at=NOW)


def test_message_requires_tz_aware():
    naive = datetime(2026, 11, 7)
    with pytest.raises(ValidationError):
        Message(sender="a", recipient="b", type="x", available_at=naive, created_at=NOW)
