"""Serializable assistant specification."""

from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, Field, model_validator

from orqest.assistants.schedule import Wake
from orqest.autonomy.spec import AgentSpec


class ContractRef(BaseModel):
    """Reference to a contract an assistant may send to."""

    address: str
    message_type: str


class AssistantSpec(BaseModel):
    """Serializable definition of a durable assistant.

    Attributes:
        agent: LLM agent definition; must use ``output_schema`` (not
            ``output_type``) and carry no tools.
        state_schema: JSON Schema for the assistant's persistent state.
        initial_state: Starting state; must validate against ``state_schema``.
        schedule: Recurring/one-off wakes.
        allowed_contracts: Contracts the assistant may invoke; its only
            capability channel besides runtime tools.
        version: Spec version.
        daily_token_budget: Tokens (input + output) the assistant may use per
            day before its messages wait for the next day; ``None`` uses the
            runtime's default.
    """

    agent: AgentSpec
    state_schema: dict[str, Any]
    initial_state: dict[str, Any] = Field(default_factory=dict)
    schedule: list[Wake] = Field(default_factory=list)
    allowed_contracts: list[ContractRef] = Field(default_factory=list)
    version: int = 1
    daily_token_budget: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate(self) -> "AssistantSpec":
        if self.agent.output_type is not None or self.agent.output_schema is None:
            raise ValueError(
                "AssistantSpec requires agent.output_schema and forbids agent.output_type"
            )
        if self.agent.tools:
            raise ValueError(
                "agent.tools must be empty; capabilities are granted via allowed_contracts"
            )
        try:
            Draft202012Validator.check_schema(self.state_schema)
        except SchemaError as e:
            raise ValueError(f"invalid state_schema: {e.message}") from e
        error = next(
            iter(Draft202012Validator(self.state_schema).iter_errors(self.initial_state)), None
        )
        if error is not None:
            raise ValueError(f"initial_state does not match state_schema: {error.message}")
        return self
