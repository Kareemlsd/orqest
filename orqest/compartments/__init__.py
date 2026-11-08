"""Compartments: a code-enforced store for masked information.

A :class:`Keeper` is the only way in. It enforces grants, encrypts values with
an injected :class:`Cipher`, audits every attempt, and releases a value toward
the owner only through a single-use :class:`ReleaseTicket`.
"""

from orqest.compartments.keeper import Keeper
from orqest.compartments.models import (
    Access,
    AccessEvent,
    Cipher,
    CompartmentCorrupt,
    CompartmentDenied,
    Grant,
    Pointer,
    Record,
    ReleaseTicket,
    TicketInvalid,
)

__all__ = [
    "Access",
    "AccessEvent",
    "Cipher",
    "CompartmentCorrupt",
    "CompartmentDenied",
    "Grant",
    "Keeper",
    "Pointer",
    "Record",
    "ReleaseTicket",
    "TicketInvalid",
]
