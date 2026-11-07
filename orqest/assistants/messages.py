"""Inbox message model for assistants."""

from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator

type MessageStatus = Literal["pending", "processing", "done", "failed"]


class Message(BaseModel):
    """A message addressed to an assistant (or runtime endpoint).

    Attributes:
        id: Unique message id (uuid4 by default).
        sender: Address of the sender.
        recipient: Address of the recipient.
        type: Message type, matching ``^[a-z][a-z0-9_.]{0,63}$``.
        payload: JSON payload.
        reply_to: Id of the message this replies to, if any.
        status: Delivery lifecycle state.
        attempts: Number of processing attempts so far.
        available_at: Earliest time the message may be processed (tz-aware).
        created_at: Creation time (tz-aware).
        last_error: Error from the most recent failed attempt.
    """

    id: str = Field(default_factory=lambda: str(uuid4()))
    sender: str
    recipient: str
    type: str = Field(pattern=r"^[a-z][a-z0-9_.]{0,63}$")
    payload: dict[str, Any] = Field(default_factory=dict)
    reply_to: str | None = None
    status: MessageStatus = "pending"
    attempts: int = 0
    available_at: datetime
    created_at: datetime
    last_error: str | None = None

    @field_validator("available_at", "created_at")
    @classmethod
    def _require_tz(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("datetime must be timezone-aware")
        return v
