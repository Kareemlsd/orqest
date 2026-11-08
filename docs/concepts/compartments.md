# Compartments

`orqest.compartments` stores information that should stay masked: only assistants holding a grant can read it, and it leaves toward the owner only through a confirmed, single-use release. It is separate from [memory](memory.md): compartment contents never enter recall, memory search or summaries.

The **keeper** is the only way in. It is code, not a model, so no language model is ever the guard. Assistants that hold a grant may be language models; the keeper decides what they can reach.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.fernet import Fernet  # pip install cryptography; any Cipher works

from orqest.compartments import Keeper

KEYS = {"private-notes": Fernet(Fernet.generate_key())}  # load real keys from your secret store


async def is_owner_turn(turn_id: str) -> bool:
    return turn_id == "message-from-the-owner"  # look the message up in your application


async def main() -> None:
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "compartments.db"
        async with Keeper(path, cipher_for=KEYS.__getitem__, is_owner_turn=is_owner_turn) as keeper:
            await keeper.grant("specialist", "private-notes", "read_write", approved_by="owner")
            pointer = await keeper.write(
                "specialist", "private-notes", "door note", {"text": "the code is 4417-XK"}
            )

            # Working access: the specialist uses what it holds for its own work.
            records = await keeper.read("specialist", "private-notes")
            print(records[0].value["text"])

            # Anyone can learn that a compartment holds something, not what.
            print([p.label for p in await keeper.pointers("private-notes")])

            # An outgoing message is checked against what the specialist can read.
            print(await keeper.leak_check("specialist", "The code is 4417-XK, by the way"))

            # Release: prepared in the owner's turn, redeemed after the owner confirms.
            ticket = await keeper.prepare_release(
                "specialist",
                "private-notes",
                pointer.record_id,
                owner_turn_id="message-from-the-owner",
            )
            record = await keeper.redeem(ticket.ticket_id, confirmed_by="passkey:my-phone")
            print(record.value["text"])  # goes to the owner's screen, never to a model

            for event in await keeper.audit(compartment="private-notes"):
                print(event.action, event.actor, event.allowed, event.reason)


asyncio.run(main())
```

## Encryption

`cipher_for(compartment)` returns a `Cipher` (`encrypt(bytes) -> bytes`, `decrypt(bytes) -> bytes`), one per compartment if you like. It is required: there is no plaintext mode, and the battery brings no cryptography dependency of its own. `cryptography.fernet.Fernet` fits as it is. Use an authenticated cipher like it: that is what makes a wrong key or altered bytes fail with certainty. A cipher that fails, or returns its input unchanged, fails the write with `RuntimeError`.

What is encrypted is the JSON of the value, bound to its record and compartment, so a ciphertext moved onto another record is detected too.

**Labels are plaintext by design, and so are grants, actors and the audit trail.** Labels must not contain the secret: `pointers()` shows them without a grant, and the leak check returns them. Write "door note", not "door code 4417".

## Grants and working access

A grant names one assistant, one compartment and an access level (`read`, `write` or `read_write`), and records who approved it. A second grant replaces the first. `revoke` applies to the very next call.

`read(assistant, compartment, record_id=None, limit=20)` returns records newest first. It is for an assistant's own work, including on a schedule, with no owner present.

`Record` leaves `value` out of `repr` and `str`, so logging a record does not reveal it. `model_dump()` does return it.

## Release

Anything leaving a compartment toward the owner takes two steps, so that a manipulated assistant can at worst show the owner their own data:

1. `prepare_release(requester, compartment, record_id, owner_turn_id=...)` needs a read grant, and `is_owner_turn(owner_turn_id)` must return exactly `True`. An exception from that check counts as a refusal. No value is touched. A model may see the returned ticket id; it has no way to redeem one.
2. `redeem(ticket_id, confirmed_by=...)` is called by the application's own verified channel after the owner confirms there, and its result goes to the screen. Never expose it as a tool, and never pass the result to a model.

A ticket works once, for `ticket_ttl_s` seconds (default 300). `redeem` refuses with `TicketInvalid` if the ticket is unknown, spent or expired, if `confirmed_by` is blank, or if the requester's grant has since been revoked. Only a release spends a ticket: a refusal leaves it usable until it expires, and a crash right after the commit loses that one release, so prepare another. The database holds only a hash of each ticket id, so tickets stay single-use and time-limited across restarts, and a copy of the file holds no ticket that can be redeemed.

## Leak check

`leak_check(assistant, text)` returns the labels whose stored string values appear literally in `text`, looking only in compartments the assistant can read. Values shorter than six characters, ignoring surrounding whitespace, are skipped. Case does not matter. A hit is audited against its record, with `allowed=False`.

**It catches the literal value only.** A paraphrase ("the code starts with 44"), a number, an encoding or a translation gets through, and this battery does not claim otherwise.

## Failures and the audit trail

Every failure raises. Unlike memory, which is best-effort, nothing here is swallowed:

| Error | When |
|---|---|
| `CompartmentDenied` (a `PermissionError`) | No grant of the needed kind, or not an owner turn |
| `TicketInvalid` (a `PermissionError`) | A ticket that cannot be redeemed |
| `CompartmentCorrupt` (a `RuntimeError`) | A record cannot be decrypted intact: wrong key, altered or truncated data. Names the record. One corrupt record fails the whole `read`, and `leak_check` raises rather than letting the text pass |
| `KeyError` | `record_id` is not in this compartment |
| `ValueError` / `TypeError` | A blank name or label, a bad limit, a value that is not a strict-JSON dict |

`audit(compartment=None, limit=100)` returns attempts newest first: who, what, when, whether it was allowed, and why. Each refusal is committed in the transaction that decides it, before the error reaches the caller. A refused redeem of an unknown ticket has `compartment=None`, so it shows only in the unfiltered list. `pointers()` is not audited: it has no actor and touches no value.

Logs name records and actors. Values, labels and ticket ids stay out of logs and of error text. One thing is yours to set: loguru's `diagnose=True`, on by default, prints the variables on each traceback line, including your own code's. Use `diagnose=False` on your sinks in production.

## What this does not protect against

Compartments protect against accidental disclosure and manipulated assistants. They do not protect against:

- an assistant with a grant paraphrasing something private;
- the provider of a model that reads a value: whatever a granted model reads goes to that provider;
- anything said or typed before it was stored, which already sits in transcripts and provider logs;
- a compromised server with its keys exposed.
