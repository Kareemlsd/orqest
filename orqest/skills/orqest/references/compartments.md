# Compartments — reference

Compressed judgment layer over `orqest/compartments/` and the compartment tools in `orqest/assistants/`. For full reference + edge cases, read `docs/concepts/compartments.md`.

## When to use it

Information that should stay masked: only assistants holding a grant can read it, and it leaves toward the owner only through a confirmed, single-use release. Compartment contents never enter recall, memory search or summaries. For facts an assistant may use and repeat freely, use memory instead.

The **keeper** is code, not a model, and is the only way in. Unlike memory, every failure raises.

## Minimal wire-up

```python
from pathlib import Path

from orqest.assistants import AssistantRuntime
from orqest.autonomy.factory import AgentFactory
from orqest.compartments import Keeper

OWNERS = frozenset({"owner"})  # senders whose messages count as the owner's
runtimes: list[AssistantRuntime] = []


async def is_owner_turn(turn_id: str) -> bool:
    return await runtimes[0].is_owner_turn(turn_id)  # keeper needs runtime needs keeper: bind late


async with Keeper(
    Path("compartments.db"),
    cipher_for=cipher_for,  # compartment -> authenticated Cipher; no plaintext mode, one key each
    is_owner_turn=is_owner_turn,
) as keeper:
    runtime = AssistantRuntime(
        "assistants.db", factory=AgentFactory(), keeper=keeper, owner_senders=OWNERS
    )
    runtimes.append(runtime)
    async with runtime:
        await keeper.grant("specialist", "private-notes", "read_write", approved_by="owner")
```

`cryptography.fernet.Fernet` fits `Cipher` as it is. The battery brings no cryptography dependency of its own.

## Grants

`grant(assistant, compartment, access, approved_by=...)` with `read`, `write` or `read_write`. A second grant replaces the first, and `revoke` applies to the very next call. Names are taken on trust: the keeper can't tell who is really calling, so verify the owner before `grant`, `revoke` and `redeem`.

## Tools an LLM assistant gets

Each wake reads `keeper.grants_for(address)`. No grant means no tool, and an unchanged prompt.

| Tool | Needs |
|---|---|
| `compartment_read(compartment, record_id=None, limit=20)` | read grant |
| `compartment_prepare_release(compartment, record_id)` | read grant and a message from an owner sender in this wake; returns only the ticket id |
| `compartment_write(compartment, label, value)` | write grant |
| `compartment_delete(record_id)` | write grant |

The runtime supplies every actor name. **`redeem` is never a tool**, and neither are `grant`, `revoke` or `audit`. These tools act on the keeper at once, unlike the runtime's other tools, so a wake that fails afterwards keeps what they did.

Code assistants get no tools and no check: a handler is your code, and it calls the keeper directly.

## The release rule

1. `prepare_release` happens in the owner's turn. The runtime takes the turn from the wake's batch, never from a model.
2. The application verifies the owner in its own channel, then calls `redeem(ticket_id, confirmed_by=...)`.
3. **The application's own authenticated endpoint returns the value in its response, and nowhere else.** A redeemed value never goes into a view, artifact, state or message, because all of them persist: `render_view` would serve it with no ticket and no passkey. It never goes to a model. Orqest has no release event.

## The leak check

For an assistant with a read grant, sends, a `compartment_write` label, `update_state`, `publish_view` and `show_artifact` are checked, and a hit changes nothing. What it guarantees is the literal stored value, as a string of six characters or more.

## Pitfalls

- **It stops accidents, not a manipulated model.** A paraphrase, a fragment of a longer value, a number, an encoding or a translation gets through.
- **The guarantee starts at storage.** One response can send a value and store it, and the send isn't caught.
- **Long keys and common words cost you.** A record's keys and values of six or more characters refuse any send holding that word and skip memory for any output holding it. Use short keys, and values that aren't ordinary words.
- **What state already holds is not rechecked.** It can be bound into a view, shown by a `default_views` fallback and copied into a frozen artifact's snapshot, all without a passkey.
- **Not covered:** wake reasons, a value written from one compartment to another, a write-only assistant, one revoked after reading, and a value deleted after being read.
- **The runtime's `messages` table keeps inbound text in plaintext.** `retire` neither revokes grants nor spends open tickets.
- **Set `diagnose=False` on your loguru sinks,** turn off local-variable capture in error reporters, and don't enable instrumentation on a keeper's assistants.

## Where to read more

- `docs/concepts/compartments.md` — encryption, audit trail, deleting, release, what the leak check covers and every failure
- `docs/concepts/assistants.md` — the runtime the tools run in
