"""Wake prompt and tools for LLM-driven assistants.

A spawned assistant acts only through the tools built here: the runtime tools
(state, replies, wakes) and one tool per contract in its ``allowed_contracts``
(spec §8 structural gate). Every tool buffers its effect on the
:class:`~orqest.assistants.context.WakeContext`; nothing is persisted until the
runtime commits the batch. Tools never raise into the model: failures come back
as ``"ERROR: ..."`` strings so the model can correct itself.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic_ai import Tool

from orqest.assistants.context import WakeContext
from orqest.assistants.contracts import Contract, ContractRegistry
from orqest.assistants.messages import Message
from orqest.assistants.store import AssistantRecord
from orqest.memory.store import MemoryEntry

HOW_TO_ACT = (
    "Use update_state to change your state, the contract tools to send requests, "
    "reply_to_message to answer a message, schedule_wake for reminders. "
    "Then return your output."
)

_MEMORY_QUERY_CHARS = 500


def render_wake_prompt(
    record: AssistantRecord,
    messages: list[Message],
    memories: list[MemoryEntry],
    now: datetime,
) -> str:
    """Render the user prompt for one wake of an LLM assistant.

    Args:
        record: The assistant being woken (its state is shown).
        messages: The batch of messages being processed.
        memories: Recalled memories; the section is omitted when empty.
        now: Current time (tz-aware).

    Returns:
        Markdown with ``## Now``, ``## Your state``, ``## New messages``,
        ``## Relevant memories`` (if any) and ``## How to act``, in that order.
    """
    new_messages = [
        {
            "id": m.id,
            "sender": m.sender,
            "type": m.type,
            "payload": m.payload,
            "reply_to": m.reply_to,
        }
        for m in messages
    ]
    sections = [
        f"## Now\n{now.isoformat()}",
        f"## Your state\n{json.dumps(record.state, indent=2)}",
        f"## New messages\n{json.dumps(new_messages, indent=2)}",
    ]
    if memories:
        sections.append("## Relevant memories\n" + "\n".join(f"- {m.content}" for m in memories))
    sections.append(f"## How to act\n{HOW_TO_ACT}")
    return "\n\n".join(sections)


def memory_query(messages: list[Message]) -> str:
    """Build the recall query for a batch: types and payload JSON, max 500 chars."""
    text = " ".join(f"{m.type} {json.dumps(m.payload)}" for m in messages)
    return text[:_MEMORY_QUERY_CHARS]


def contract_tool_name(contract: Contract) -> str:
    """Tool name for a contract: ``<address>__<message_type>`` with dots as underscores."""
    return f"{contract.address}__{contract.message_type}".replace(".", "_")


def _error(exc: Exception) -> str:
    return f"ERROR: {exc}"


def build_runtime_tools(
    ctx: WakeContext,
    record: AssistantRecord,
    contracts: ContractRegistry,
    messages: list[Message],
) -> list[Tool]:
    """Build every tool an LLM assistant may use during one wake.

    Args:
        ctx: Buffer for the wake's effects.
        record: The assistant; its spec's ``allowed_contracts`` select the
            contract tools.
        contracts: Registry holding the allowed contracts.
        messages: The batch being processed; replies may target only these.

    Returns:
        ``update_state``, ``reply_to_message``, ``schedule_wake`` and one tool
        per allowed contract.

    Raises:
        LookupError: If an allowed contract is not in ``contracts``.
    """
    by_id = {m.id: m for m in messages}

    def update_state(patch: dict[str, Any]) -> str:
        """Merge-patch your state (RFC 7386: null deletes a key); returns the new state."""
        try:
            return json.dumps(ctx.update_state(patch))
        except ValueError as exc:  # StateValidationError
            return _error(exc)

    def reply_to_message(message_id: str, message_type: str, payload: dict[str, Any]) -> str:
        """Reply to one of the new messages by its id; returns the queued message id."""
        msg = by_id.get(message_id)
        if msg is None:
            return "ERROR: unknown message id"
        try:
            return f"queued: {ctx.reply(msg, message_type, payload)}"
        except (ValueError, TypeError) as exc:  # ContractViolation, bad address/payload
            return _error(exc)

    def schedule_wake(at_iso: str, reason: str) -> str:
        """Schedule a one-off wake at an ISO-8601 time with a UTC offset."""
        try:
            at = datetime.fromisoformat(at_iso)
        except ValueError as exc:
            return _error(exc)
        if at.tzinfo is None or at.utcoffset() is None:
            return "ERROR: at_iso must include a timezone offset"
        ctx.schedule_once(at, reason)
        return f"scheduled: {at.isoformat()}"

    tools = [Tool(update_state), Tool(reply_to_message), Tool(schedule_wake)]
    spec = record.spec
    for ref in spec.allowed_contracts if spec is not None else []:
        contract = contracts.get(ref.address, ref.message_type)
        if contract is None:
            raise LookupError(
                f"allowed contract {ref.address}/{ref.message_type} is not registered"
            )
        tools.append(_contract_tool(ctx, contract))
    return tools


def _contract_tool(ctx: WakeContext, contract: Contract) -> Tool:
    def send(**payload: Any) -> str:
        try:
            return f"queued: {ctx.send(contract.address, contract.message_type, payload)}"
        except (ValueError, TypeError) as exc:  # ContractViolation, bad address/payload
            return _error(exc)

    return Tool.from_schema(
        send,
        name=contract_tool_name(contract),
        description=contract.description,
        json_schema=contract.payload_schema,
    )
