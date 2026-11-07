import pytest

from orqest.assistants import Contract, ContractRegistry, ContractViolation

TIME_REQ = Contract(
    address="planner",
    message_type="time_request",
    description="Ask for slots",
    payload_schema={
        "type": "object",
        "properties": {"count": {"type": "integer", "minimum": 1}},
        "required": ["count"],
    },
)


def _reg():
    reg = ContractRegistry()
    reg.register(TIME_REQ)
    return reg


def test_valid_payload_passes():
    _reg().validate("planner", "time_request", {"count": 3})


def test_invalid_payload_raises():
    with pytest.raises(ContractViolation, match="minimum"):
        _reg().validate("planner", "time_request", {"count": 0})


def test_unknown_type_for_contracted_recipient_raises():
    with pytest.raises(ContractViolation):
        _reg().validate("planner", "delete_everything", {})


def test_uncontracted_recipient_accepts_anything():
    ContractRegistry().validate("swimming", "wake", {"reason": "x"})


def test_duplicate_contract_rejected():
    with pytest.raises(ValueError):
        _reg().register(TIME_REQ)


def test_get_and_for_address():
    reg = _reg()
    assert reg.get("planner", "time_request") == TIME_REQ
    assert reg.get("planner", "nope") is None
    assert reg.for_address("planner") == [TIME_REQ]
    assert reg.for_address("other") == []
