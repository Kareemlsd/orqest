"""Models, errors and the cipher seam of the compartments battery."""

from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

type Access = Literal["read", "write", "read_write"]


class Cipher(Protocol):
    """Encrypts one compartment's values, and must be authenticated.

    ``decrypt`` must raise on a wrong key or altered bytes
    (``cryptography.fernet.Fernet`` fits as it is). Without that, only the JSON
    envelope stands between damaged data and a garbage value, and it can be forged.
    Give each compartment its own key.
    """

    def encrypt(self, data: bytes) -> bytes:
        """Encrypt ``data``."""
        ...

    def decrypt(self, data: bytes) -> bytes:
        """Decrypt ``data``, raising if it cannot be done."""
        ...


class CompartmentDenied(PermissionError):
    """The actor may not do this. The attempt has been audited."""


class CompartmentCorrupt(RuntimeError):
    """A stored record cannot be decrypted (wrong key or altered data).

    Names the record and never carries any of its content.
    """


class TicketInvalid(PermissionError):
    """A release ticket cannot be redeemed. The attempt has been audited."""


class _Model(BaseModel):
    # Keeps an input, which may be a stored value, out of a validation error's text.
    # Only there: the error's errors() and json() still contain it, so never log those.
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)


class Grant(_Model):
    """Permission for one assistant to use one compartment.

    Attributes:
        assistant: The assistant holding the grant.
        compartment: The compartment it covers.
        access: ``"read"``, ``"write"`` or ``"read_write"``.
        approved_by: Who approved it.
        at: When it was granted.
    """

    assistant: str
    compartment: str
    access: Access
    approved_by: str
    at: datetime


class Pointer(_Model):
    """What may be known about a record without any access to it.

    Attributes:
        record_id: The record's id.
        compartment: Its compartment.
        label: A plaintext name. Labels must not contain the secret.
        created_at: When it was written.
        created_by: The assistant that wrote it.
    """

    record_id: str
    compartment: str
    label: str
    created_at: datetime
    created_by: str


class Record(_Model):
    """A decrypted record.

    ``value`` is left out of ``repr`` and ``str``, so logging a record or
    showing one in a traceback does not reveal it. Dumping the model does.

    Attributes:
        pointer: The record's pointer.
        value: The decrypted value.
    """

    pointer: Pointer
    value: dict[str, Any] = Field(repr=False)


class ReleaseTicket(_Model):
    """A single-use, time-limited permission to release one record to the owner.

    ``ticket_id`` is left out of ``repr`` and ``str``: it is a bearer credential.

    Attributes:
        ticket_id: The credential to pass to ``Keeper.redeem``.
        compartment: The record's compartment.
        record_id: The record to release.
        requester: The assistant that prepared the release.
        owner_turn_id: The owner turn it was prepared in.
        expires_at: The moment the ticket stops working.
    """

    ticket_id: str = Field(repr=False)
    compartment: str
    record_id: str
    requester: str
    owner_turn_id: str
    expires_at: datetime


class AccessEvent(_Model):
    """One audited attempt, allowed or denied.

    Attributes:
        at: When it happened.
        actor: Who attempted it, as the caller named them. For ``revoke``, the
            assistant losing the grant. ``None`` if the name was malformed, or for a
            ``revoke`` that removed nothing.
        action: ``grant``, ``revoke``, ``read``, ``write``, ``delete``,
            ``prepare_release``, ``redeem`` or ``leak_check``, or ``grants_for`` or
            ``pointers`` for a lookup refused over a malformed name.
        compartment: The compartment. ``None`` if the name was malformed or unknown,
            or for an unknown ticket.
        record_id: The record, when the attempt concerned one that exists or one
            named on the keeper's own ticket.
        allowed: Whether it went ahead. A ``leak_check`` event is a hit, so it
            reads as not allowed.
        reason: Why, in the keeper's own words. Never contains a value.
    """

    at: datetime
    actor: str | None
    action: str
    compartment: str | None
    record_id: str | None
    allowed: bool
    reason: str
