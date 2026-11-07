# Long-Lived Assistants

`orqest.assistants` runs **durable, named assistants**: each has an address, persistent state, an inbox, and an optional wake schedule. Everything lives in one SQLite file, so assistants survive process restarts.

```python
from orqest.assistants import AssistantRuntime, AssistantSpec, Contract, ContractRegistry
```

## Two kinds

| Kind | Defined by | Runs |
|------|-----------|------|
| `code` | a handler object with `async def handle(message, ctx)`, bound with `register_code()` | one message at a time, FIFO per recipient (at most 20 per tick) |
| `llm` | a serializable `AssistantSpec` passed to `create()` (needs an `AgentFactory`) | a batch of due messages per model run (at most 20); one message at a time while a retry is pending |

Handlers live in memory, so re-register code assistants on every start; their state is persisted. An `AssistantSpec` carries the agent definition (`agent.output_schema` required, `agent.output_type` forbidden), a JSON-Schema `state_schema`, `initial_state`, `schedule` wakes and `allowed_contracts`. Specs are versioned: `redesign()` appends a new version, `rollback()` re-activates an earlier one, and history is append-only.

## Messages and state

Handlers never write to the database directly. They use a `WakeContext`: `ctx.update_state(patch)` (RFC 7386 merge patch), `ctx.send(...)`, `ctx.reply(message, type, payload)` and `ctx.schedule_once(at, reason)`. These are *buffered* and applied by the runtime afterwards.

Messages are delivered FIFO per recipient. Sending to a missing or retired address raises `UnknownRecipient`. Replies must be addressed to a registered assistant: an external sender such as `"user"` can send in via `rt.send`, but cannot receive a reply (the reply fails with `UnknownRecipient`).

## The transactional-outbox guarantee

For each processed message, the new state, all outgoing messages, any scheduled wakes and the message's own completion are committed in **one SQLite transaction**. If the process crashes mid-handler, nothing is persisted; the message is returned to pending by `recover()` when the runtime next starts and is processed again. No state change is ever visible without its messages, and no message is delivered without its state change. This is pinned by the property test `tests/assistants/test_crash_safety.py`.

Buffered handler data is validated before commit (JSON-serialisable, state is a dict, state matches its schema). Invalid data does not wedge the runtime: the message is retried with exponential backoff and, after `max_attempts`, dead-lettered, which emits an `assistant.message.dead` event on the `EventBus`. A `BaseException` from a handler (the crash path) propagates out of `tick()`, as do database errors from the runtime's own transactions (crash-early).

## Scheduler

Wakes (`Wake(kind="daily" | "weekly" | "once", ...)`) turn into ordinary `wake` messages in the inbox.

- A wake that was **missed** while the runtime was down fires **once** on the next tick, not once per missed occurrence.
- A **paused** assistant's wakes are skipped and advanced to their next occurrence.
- A **retired** assistant's wakes are deactivated.

## Contracts are the capability channel

A `Contract` declares one message type an address accepts, with a JSON-Schema payload and a description. Registered contracts are validated on `send()`; violations raise `ContractViolation`.

LLM assistants are structurally limited to:

- the runtime tools `update_state`, `reply_to_message` and `schedule_wake`, and
- one generated tool per contract in the spec's `allowed_contracts`, named `<address>__<message_type>`.

`AssistantSpec` rejects any `agent.tools`, so an LLM assistant cannot gain other capabilities. If a tool targets an address that is missing or retired (or a reply target that is not a registered assistant), the tool returns an `ERROR: ...` string the model can correct; the commit-time check stays authoritative.

Each run recalls episodic memory (when a `MemoryStore` is configured): stored entries are prefixed with the batch's message types and recalled per message type. This is coarse by design.

## Lifecycle

`pause()`, `resume()`, `retire()`, `redesign()` and `rollback()` take the same per-address lock as message runs, so they serialise with an in-flight run: a retire waits for the current run's commit or failure. Retiring fails the assistant's pending messages.

## Running it

Call `tick()` yourself (tests, scripted loops), or let `run_forever(poll_interval_s=0.5)` do it. `run_forever` sleeps only after a tick that completed nothing, ends cleanly when its task is cancelled, and lets any other exception propagate as fatal.

## Example: two code assistants exchanging a message

```python
import asyncio
import tempfile
from pathlib import Path

from orqest.assistants import AssistantRuntime


class Echo:
    """Counts messages and replies to the sender."""

    async def handle(self, message, ctx):
        ctx.update_state({"count": ctx.state["count"] + 1})
        ctx.reply(message, "echoed", {"n": ctx.state["count"]})


class Sink:
    """Records every message it receives."""

    async def handle(self, message, ctx):
        ctx.update_state({"got": ctx.state["got"] + [{"type": message.type, **message.payload}]})


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        async with AssistantRuntime(Path(tmp) / "assistants.db") as rt:
            await rt.register_code("echo", Echo(), initial_state={"count": 0})
            await rt.register_code("sink", Sink(), initial_state={"got": []})

            await rt.send("sink", "echo", "ping", {})
            await rt.tick()  # echo handles "ping" and replies to sink
            await rt.tick()  # sink handles the reply
            print((await rt.get("sink")).state)
            # {'got': [{'type': 'echoed', 'n': 1}]}


asyncio.run(main())
```
