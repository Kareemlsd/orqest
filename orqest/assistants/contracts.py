"""Typed message contracts between assistants."""

from typing import Any

from jsonschema import Draft202012Validator
from pydantic import BaseModel


class ContractViolation(ValueError):
    """A message does not satisfy the recipient's contracts."""


class Contract(BaseModel):
    """Declares one message type an address accepts, with its payload schema."""

    address: str
    message_type: str
    payload_schema: dict[str, Any]
    description: str


class ContractRegistry:
    """Registry of contracts keyed by ``(address, message_type)``."""

    def __init__(self) -> None:
        self._contracts: dict[tuple[str, str], Contract] = {}

    def register(self, contract: Contract) -> None:
        """Register a contract.

        Raises:
            ValueError: If ``(address, message_type)`` is already registered.
        """
        key = (contract.address, contract.message_type)
        if key in self._contracts:
            raise ValueError(f"contract already registered for {key}")
        Draft202012Validator.check_schema(contract.payload_schema)
        self._contracts[key] = contract

    def get(self, address: str, message_type: str) -> Contract | None:
        """Return the contract for ``(address, message_type)`` or ``None``."""
        return self._contracts.get((address, message_type))

    def for_address(self, address: str) -> list[Contract]:
        """Return all contracts registered for ``address``."""
        return [c for (a, _), c in self._contracts.items() if a == address]

    def validate(self, recipient: str, message_type: str, payload: dict[str, Any]) -> None:
        """Validate a message against the recipient's contracts.

        A recipient with no contracts accepts anything.

        Raises:
            ContractViolation: If the type is not contracted or the payload
                fails schema validation.
        """
        contracts = self.for_address(recipient)
        if not contracts:
            return
        contract = self.get(recipient, message_type)
        if contract is None:
            allowed = sorted(c.message_type for c in contracts)
            raise ContractViolation(
                f"{recipient!r} does not accept message type {message_type!r}; allowed: {allowed}"
            )
        error = next(iter(Draft202012Validator(contract.payload_schema).iter_errors(payload)), None)
        if error is not None:
            raise ContractViolation(error.message)
