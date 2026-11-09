"""Wake prompt and tools for LLM-driven assistants.

A spawned assistant acts only through the tools built here: the runtime tools
(state, replies, wakes), one tool per contract in its ``allowed_contracts``
(spec §8 structural gate) and, with a grant, the compartment tools. Every runtime
and contract tool buffers its effect on the
:class:`~orqest.assistants.context.WakeContext`; nothing is persisted until the
runtime commits the batch. Compartment tools act on the keeper at once. Tools
never raise into the model: failures come back as ``"ERROR: ..."`` strings so the
model can correct itself. Once the run is within two model requests of its request
limit, every tool result also ends with :data:`NEARLY_OUT`.
"""

from __future__ import annotations

import functools
import inspect
import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_ai import RunContext, Tool

from orqest.assistants.artifacts import (
    MAX_PROMPT_ARTIFACTS,
    ArtifactMeta,
    check_artifact_id,
    checked_fields,
    leak_text,
    view_name_for,
)
from orqest.assistants.context import WakeContext
from orqest.assistants.contracts import Contract, ContractRegistry
from orqest.assistants.messages import Message
from orqest.assistants.spec import AssistantSpec
from orqest.assistants.store import AssistantRecord
from orqest.assistants.views import ViewValidationError
from orqest.compartments import CompartmentCorrupt, CompartmentDenied, Grant, Keeper, Record
from orqest.memory.store import MemoryEntry, MemoryFilter, MemoryStore
from orqest.ui.registry import ComponentRegistry
from orqest.ui.view import MAX_VIEW_DEPTH, MAX_VIEW_NODES, Hints, ViewNode, ViewSpec, iter_nodes

HOW_TO_ACT = (
    "Use update_state to change your state, the contract tools to send requests, "
    "reply_to_message to answer a message, schedule_wake for reminders. "
    "Replies are optional: reply only when a message asks for an answer and its "
    "reply_with allows it; results, confirmations and notices need no reply. "
    "Use describe_blocks and publish_view to design or update your screen. "
    "Contract tools and reply_to_message only queue messages: they are delivered after "
    "this wake ends, and any reply arrives as a new message in a later wake. Never send "
    "the same request twice or call a tool again to check on it. Batch independent calls "
    "in one response, then return your output to end this wake. Each wake has a limited "
    "number of model requests; aim to finish in two or three."
)

SEND_NOTE = "(delivered after this wake ends; a reply arrives in a later wake — do not resend)"
"""Appended to a contract tool's ``queued: <id>`` result."""

REPLY_NOTE = "(delivered after this wake ends)"
"""Appended to ``reply_to_message``'s ``queued: <id>`` result."""

DUPLICATE_NOTE = "this wake — a reply arrives in a later wake; return your output now"
"""Follows ``already queued: <id>`` when a run repeats an identical send."""

UNCHANGED = (
    "unchanged: your state already has these values — do not repeat it; "
    "return your output when done"
)
"""``update_state``'s result for a patch that changes nothing."""

MAX_VIEW_PROBLEMS = 3
"""View problems an ``update_state`` result lists at most."""

MAX_VIEW_PROBLEM_CHARS = 200
"""Longest single view problem message kept in an ``update_state`` result."""

NEARLY_OUT = (
    " [wake nearly out of model requests ({used} of {limit}): finish now — return your output]"
)
"""Appended to every tool result once ``used >= limit - 2`` (``used`` = requests made)."""

NUDGE_MARGIN = 2
"""Tool results nudge from ``request_limit - NUDGE_MARGIN`` requests on."""


MAX_TOOL_NAME_CHARS = 64
"""Longest tool name model providers accept."""

MAX_WAKES_PER_RUN = 10
"""``schedule_wake`` calls allowed per run; later calls return an error string."""

VIEW_NODE_NOTE = (
    "publish_view's root is a ViewNode tree. The root must be a layout; only layout "
    "nodes have children; node ids are unique within the view (letters, digits, '_' "
    "and '-', starting with a letter or digit). data holds literal fields of the "
    "block's data (see blocks). bindings maps a top-level data field name to a "
    'dot path into your context, e.g. {"items": "state.plan.today.drills"} or '
    '"state.plan.today.drills.0.label" (integer segments index lists); the key must be '
    "a field of that block's data, and a layout may not bind children. A binding that "
    "does not resolve yet renders as a placeholder and is reported as a warning. "
    f"At most {MAX_VIEW_NODES} nodes, nested at most {MAX_VIEW_DEPTH} deep. "
    "Unknown keys are rejected."
)
"""How ``describe_blocks`` explains the view tree to the model."""

COMPARTMENT_NOTE = "These hold private information, kept out of your state and memory."
"""What the wake prompt tells an assistant holding any grant."""

COMPARTMENT_READ_NOTE = (
    "Read them for your own work with compartment_read. Keep what you read out of your "
    "state, views, wake reasons, messages and output: say what changed, not the private "
    "detail. A send, state change, view or label holding a stored value is refused, and "
    "an output holding one is not remembered. If the owner asks to see a record, call "
    "compartment_prepare_release and pass on the ticket id: the value goes to the owner's "
    "screen, never through you."
)
"""What the wake prompt adds for a read grant."""

COMPARTMENT_WRITE_NOTE = (
    "Store a record with compartment_write and remove one with compartment_delete. "
    "A label is plaintext, so keep it general."
)
"""What the wake prompt adds for a write grant."""

LEAK_REFUSED = (
    "ERROR: this would reveal stored private information ({labels}); "
    "say what changed, not the private detail. This was not accepted: do not retry it "
    "unchanged. Leave the value out or refer to the record by its label; if the match "
    "may be an ordinary word, rephrase."
)
"""A send, state change, view or label refused by the leak check."""

LEAK_UNCHECKED = (
    "ERROR: this could not be checked against stored private information, so it was not done"
    " — do not retry"
)
"""The same, refused because the leak check could not run (fail closed)."""

NO_OWNER_TURN = "ERROR: a release needs a message from the owner in this wake — do not retry"
"""``compartment_prepare_release`` on a wake with no owner message."""


ARTIFACT_NOTE = (
    "Screens not marked kept are on the owner's display now. show_artifact with the same id"
    " updates one; dismiss_artifact takes one off. A pinned one stays until the owner"
    " unpins it. A kept one is frozen as the owner saw it: you cannot change or dismiss it."
)


def _one_line(text: str, limit: int = 80) -> str:
    """``text`` on one line, cut to ``limit`` characters."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_wake_prompt(
    record: AssistantRecord,
    messages: list[Message],
    memories: list[MemoryEntry],
    now: datetime,
    *,
    known_addresses: frozenset[str],
    contracts: ContractRegistry,
    grants: Sequence[Grant] = (),
    artifacts: Sequence[ArtifactMeta] = (),
    context: dict[str, Any] | None = None,
) -> str:
    """Render the user prompt for one wake of an LLM assistant.

    Args:
        record: The assistant being woken (its state is shown; its spec's
            ``allowed_contracts`` decide each message's ``reply_with``).
        messages: The batch of messages being processed.
        memories: Recalled memories; the section is omitted when empty.
        now: Current time (tz-aware).
        known_addresses: Addresses that can receive messages.
        contracts: Registry deciding which senders accept only contracted types.
        grants: The assistant's compartment grants.
        artifacts: Its active or pinned artifacts, newest first; at most 20 are shown.
        context: Data the application supplied for this wake (JSON-serializable);
            ``None`` leaves the section out. It is not leak-checked.

    Returns:
        Markdown with ``## Now``, ``## Your state``, ``## New messages``,
        ``## Context`` (if any), ``## Relevant memories`` (if any), ``## Your compartments`` (if any grant),
        ``## Your artifacts`` (if any) and ``## How to act``, in that order.
        Each message carries ``reply_with``: ``[]`` if its sender cannot
        receive messages; the sorted message types this assistant may send
        to a sender with registered contracts (possibly ``[]``); otherwise
        ``"any"``.
    """
    spec = record.spec
    allowed = {(r.address, r.message_type) for r in spec.allowed_contracts} if spec else set()

    def reply_with(sender: str) -> list[str] | str:
        if sender not in known_addresses:
            return []
        if not contracts.for_address(sender):
            return "any"
        return sorted(t for a, t in allowed if a == sender)

    new_messages = [
        {
            "id": m.id,
            "sender": m.sender,
            "type": m.type,
            "payload": m.payload,
            "reply_to": m.reply_to,
            "reply_with": reply_with(m.sender),
        }
        for m in messages
    ]
    sections = [
        f"## Now\n{now.isoformat()}",
        f"## Your state\n{json.dumps(record.state, indent=2)}",
        f"## New messages\n{json.dumps(new_messages, indent=2)}",
    ]
    if context is not None:
        sections.append(f"## Context\n{json.dumps(context, indent=2)}")
    if memories:
        sections.append("## Relevant memories\n" + "\n".join(f"- {m.content}" for m in memories))
    if grants:
        lines = "\n".join(f"- {g.compartment}: {g.access}" for g in grants)
        notes = [COMPARTMENT_NOTE]
        if has_read_grant(grants):
            notes.append(COMPARTMENT_READ_NOTE)
        if _has_write_grant(grants):
            notes.append(COMPARTMENT_WRITE_NOTE)
        sections.append(f"## Your compartments\n{lines}\n{' '.join(notes)}")
    if artifacts:
        lines = "\n".join(
            f"- {a.artifact_id}: {_one_line(a.title)}"
            + (" (kept, read-only)" if a.frozen else " (pinned)" if a.status == "pinned" else "")
            for a in artifacts[:MAX_PROMPT_ARTIFACTS]
        )
        sections.append(f"## Your artifacts\n{lines}\n{ARTIFACT_NOTE}")
    sections.append(f"## How to act\n{HOW_TO_ACT}")
    return "\n\n".join(sections)


def message_types(messages: list[Message]) -> list[str]:
    """The batch's distinct message types, in first-seen order (the recall keys)."""
    return list(dict.fromkeys(m.type for m in messages))


def memory_content(messages: list[Message], output_json: str) -> str:
    """Episodic memory text for a run: ``"[type, ...] <output json>"``.

    The type prefix is what a later wake's per-type recall matches on.
    """
    return f"[{', '.join(message_types(messages))}] {output_json}"


async def recall_memories(
    memory: MemoryStore | None, address: str, batch: list[Message]
) -> list[MemoryEntry]:
    """Best-effort recall: up to 5 of ``address``'s memories, by message type.

    One query per distinct type in the batch (stored memories are prefixed
    with their batch's types), merged and deduplicated by entry id. Errors
    are logged, never raised: memory never blocks an assistant.
    """
    if memory is None:
        return []
    found: dict[str, MemoryEntry] = {}
    filters = MemoryFilter(source_agent=address)
    try:
        for message_type in message_types(batch):
            for entry in await memory.recall(message_type, k=5, filters=filters):
                found.setdefault(entry.id, entry)
    except Exception as exc:  # memory never blocks an assistant
        logger.warning("memory recall failed for {a}: {e}", a=address, e=exc)
    return list(found.values())[:5]


def outgoing_text(payload: Any, *, keys: bool = True) -> str:
    """Everything ``payload`` says, as one text for :meth:`Keeper.leak_check`.

    Every decoded string, dict key (unless ``keys`` is off) and ``str()`` of any other
    value but ``None``, one per line, in document order. Not the payload's JSON:
    ``json.dumps`` escapes non-ASCII, quotes and newlines, so a real value would not
    match. A newline normalizes to a space, so a value split on whitespace across
    neighbouring list items still matches.
    """
    pieces: list[str] = []
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            parts = [part for pair in item.items() for part in pair] if keys else item.values()
            stack.extend(reversed(list(parts)))
        elif isinstance(item, list | tuple):
            stack.extend(reversed(item))
        elif item is not None:
            pieces.append(str(item))
    return "\n".join(pieces)


def _held_in_state(state: Any) -> tuple[set[str], set[str]]:
    """Every string value and every dict key in ``state``, nested ones included."""
    strings: set[str] = set()
    keys: set[str] = set()
    stack = [state]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            strings.add(item)
        elif isinstance(item, dict):
            keys.update(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return strings, keys


def _news_in_patch(patch: Any, strings: set[str], keys: set[str], *, merging: bool = True) -> Any:
    """What a merge patch adds, as nested lists: what the state does not already hold.

    Leaves out removals, and any string or key the state holds exactly. A key set to
    ``None`` is a removal only while merging, through nested dicts. A list replaces
    what it patches whole, so a ``None`` inside one is stored like anything else, and
    its key with it.
    """
    if isinstance(patch, dict):
        news: list[Any] = []
        for key, value in patch.items():
            if value is None and merging:
                continue
            if key not in keys:
                news.append(key)
            news.append(_news_in_patch(value, strings, keys, merging=merging))
        return news
    if isinstance(patch, list):
        return [_news_in_patch(item, strings, keys, merging=False) for item in patch]
    return None if isinstance(patch, str) and patch in strings else patch


def _view_text(spec: ViewSpec) -> str:
    """A view's own words: name, version and the values typed into its nodes.

    Not its vocabulary (block types, hint levels) or dict keys, which would make a
    record holding such a word refuse every view, and not its binding paths, which
    name state keys that were checked when written and can't be rephrased here.
    """
    parts: list[Any] = [spec.name, spec.version]
    for node in iter_nodes(spec.root):
        parts += [node.id, node.hints.group]
        parts.append(outgoing_text(node.data, keys=False))
    return outgoing_text(parts)


def has_read_grant(grants: Sequence[Grant]) -> bool:
    """Whether ``grants`` let the assistant read anything (what the leak check looks at)."""
    return any(g.access != "write" for g in grants)


def _has_write_grant(grants: Sequence[Grant]) -> bool:
    return any(g.access != "read" for g in grants)


async def _stays_out_of_memory(keeper: Keeper, address: str, what: Any) -> bool:
    """Whether ``what`` must stay out of memory: it holds a stored value, or that can't be told."""
    try:
        if not await keeper.leak_check(address, outgoing_text(what)):
            return False
    except Exception:  # memory never blocks an assistant, and an unchecked output stays out
        logger.warning("run of {a} not remembered: the leak check failed", a=address)
        return True
    logger.warning("run of {a} not remembered: its output holds a stored value", a=address)
    return True


async def remember_run(
    memory: MemoryStore | None,
    address: str,
    batch: list[Message],
    output: BaseModel,
    *,
    leak_keeper: Keeper | None = None,
) -> None:
    """Best-effort store of a committed run's output as an episodic memory.

    With ``leak_keeper``, an output the leak check does not clear is not stored.
    """
    if memory is None:
        return
    if leak_keeper is not None:
        what = [message_types(batch), output.model_dump(mode="json")]
        if await _stays_out_of_memory(leak_keeper, address, what):
            return
    try:
        await memory.store(
            MemoryEntry(
                content=memory_content(batch, output.model_dump_json()),
                memory_type="episodic",
                source_agent=address,
                provenance="observed",
            )
        )
    except Exception as exc:  # memory never blocks an assistant
        logger.warning("memory store failed for {a}: {e}", a=address, e=exc)


def contract_tool_name(contract: Contract) -> str:
    """Tool name for a contract: ``<address>__<message_type>`` with dots as underscores."""
    return f"{contract.address}__{contract.message_type}".replace(".", "_")


def check_contract_tools(contracts: list[Contract]) -> None:
    """Check that ``contracts`` can become distinct, provider-safe tools.

    Raises:
        ValueError: If two contracts map to the same tool name, a name exceeds
            64 characters, or a payload schema is not an object schema.
    """
    seen: dict[str, Contract] = {}
    for contract in contracts:
        name = contract_tool_name(contract)
        ref = f"{contract.address}/{contract.message_type}"
        if len(name) > MAX_TOOL_NAME_CHARS:
            raise ValueError(f"contract tool name {name!r} for {ref} exceeds 64 characters")
        if name in seen:
            other = seen[name]
            raise ValueError(
                f"contracts {ref} and {other.address}/{other.message_type}"
                f" both map to tool name {name!r}"
            )
        if contract.payload_schema.get("type") != "object":
            raise ValueError(f"contract {ref} payload_schema must have type 'object'")
        seen[name] = contract


def _as_json(state: dict[str, Any], key: str) -> str | None:
    """``state[key]`` as canonical JSON (so ``True`` differs from ``1``); ``None`` if absent."""
    if key not in state:
        return None
    return json.dumps(state[key], sort_keys=True, separators=(",", ":"))


def _error(exc: Exception) -> str:
    return f"ERROR: {exc}"


def _view_problem(line: str) -> str:
    """``<view>/<node>: <problem>`` with the problem cut to :data:`MAX_VIEW_PROBLEM_CHARS`."""
    where, _, problem = line.partition(": ")
    if len(problem) > MAX_VIEW_PROBLEM_CHARS:
        problem = problem[: MAX_VIEW_PROBLEM_CHARS - 1] + "…"
    return f"{where}: {problem}"


def _nudge(result: str, run: RunContext[Any], limit: int | None) -> str:
    """``result`` plus :data:`NEARLY_OUT` once ``run`` is near ``limit`` requests."""
    used = run.usage.requests
    if limit is None or used < limit - NUDGE_MARGIN:
        return result
    return result + NEARLY_OUT.format(used=used, limit=limit)


def _ending_on_last_request(limit: int) -> Any:
    """A tool ``prepare`` hiding the tool on the run's last allowed model request.

    Text output is off, so a model must call some tool on every request, and one with nothing
    left to do can fill a wake with state writes until the limit fails the run and loses its
    work. On the last request the output tool is the only tool, so the wake ends and is kept.
    """

    async def prepare(run: RunContext[Any], tool_def: Any) -> Any:
        return None if run.usage.requests >= limit - 1 else tool_def

    return prepare


def _nudging[F: Callable[..., Any]](limit: int | None) -> Callable[[F], F]:
    """Decorate a tool taking ``run: RunContext`` first so its result is :func:`_nudge`-d.

    The wrapper keeps the tool's signature (via ``__wrapped__``), so its JSON
    schema is unchanged, and stays sync or async like the tool.
    """

    def decorate(fn: F) -> F:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_tool(run: RunContext[Any], *args: Any, **kwargs: Any) -> str:
                return _nudge(await fn(run, *args, **kwargs), run, limit)

            return async_tool  # type: ignore[return-value]

        @functools.wraps(fn)
        def tool(run: RunContext[Any], *args: Any, **kwargs: Any) -> str:
            return _nudge(fn(run, *args, **kwargs), run, limit)

        return tool  # type: ignore[return-value]

    return decorate


def _pydantic_problems(exc: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in e['loc']) or 'view'}: {e['msg']}" for e in exc.errors()]


def _data_schema(cls: Any) -> dict[str, Any] | None:
    """JSON schema of a block's ``data`` annotation, or ``None`` if it has none."""
    try:
        return TypeAdapter(cls.model_fields["data"].annotation).json_schema()
    except Exception:  # third-party blocks: describe what we can, never raise
        return None


def _unreachable(address: str) -> str:
    return f"ERROR: {address!r} cannot receive messages — do not retry"


def check_spec_contracts(spec: AssistantSpec, contracts: ContractRegistry) -> None:
    """Check ``spec``'s allowed contracts are registered and can become distinct tools.

    Raises:
        ValueError: If an allowed contract is not registered, or the allowed
            contracts cannot become distinct tools (see :func:`check_contract_tools`).
    """
    allowed = []
    for ref in spec.allowed_contracts:
        contract = contracts.get(ref.address, ref.message_type)
        if contract is None:
            raise ValueError(f"allowed contract {ref.address}/{ref.message_type} is not registered")
        allowed.append(contract)
    check_contract_tools(allowed)


def llm_blocker(record: AssistantRecord, contracts: ContractRegistry) -> str | None:
    """Why an llm record cannot run against ``contracts``, or ``None``."""
    if record.spec is None:
        return "llm record has no spec"
    missing = [
        f"{ref.address}/{ref.message_type}"
        for ref in record.spec.allowed_contracts
        if contracts.get(ref.address, ref.message_type) is None
    ]
    if missing:
        return f"allowed contracts not registered: {', '.join(missing)}"
    return None


def build_runtime_tools(
    ctx: WakeContext,
    record: AssistantRecord,
    contracts: ContractRegistry,
    messages: list[Message],
    *,
    known_addresses: frozenset[str],
    ui_registry: ComponentRegistry,
    request_limit: int | None = None,
    keeper: Keeper | None = None,
    grants: Sequence[Grant] = (),
    owner_senders: frozenset[str] = frozenset(),
) -> list[Tool]:
    """Build every tool an LLM assistant may use during one wake.

    Args:
        ctx: Buffer for the wake's effects.
        record: The assistant; its spec's ``allowed_contracts`` select the
            contract tools.
        contracts: Registry holding the allowed contracts.
        messages: The batch being processed; replies may target only these.
        known_addresses: Snapshot of addresses that can receive messages.
            Sends to any other address return an error at tool time; the
            commit still re-checks recipients authoritatively.
        ui_registry: Block types ``describe_blocks`` documents.
        request_limit: The run's model-request limit, or ``None`` for none.
            Every tool result produced once ``request_limit - 2`` requests
            were made ends with :data:`NEARLY_OUT` (read from the tool's
            ``RunContext``, which is not a model-visible argument).
            On the last allowed request no tool here is offered, so only the
            output tool remains and the wake ends with its work kept.
        keeper: The compartments keeper, if there is one.
        grants: ``record``'s grants as this wake began; they select the
            compartment tools. The keeper still decides each call.
        owner_senders: Senders whose messages count as the owner's.

    Returns:
        ``update_state``, ``reply_to_message``, ``schedule_wake``,
        ``publish_view``, ``show_artifact``, ``dismiss_artifact``, ``describe_blocks``,
        one tool per allowed contract and the compartment tools ``grants`` allow (see
        :func:`_compartment_tools`).

    Raises:
        LookupError: If an allowed contract is not in ``contracts``.

    ``reply_to_message`` is not a side channel around ``allowed_contracts``:
    a reply to a sender that has registered contracts must use a
    ``(sender, message_type)`` pair the assistant is allowed. A sender with no
    registered contracts accepts any message type, so any reply is allowed.
    ``schedule_wake`` accepts at most :data:`MAX_WAKES_PER_RUN` calls per run.

    Sends are asynchronous: a contract tool or ``reply_to_message`` returns
    ``queued: <id> (...)`` and the message is delivered after the run
    commits, so a reply can only arrive in a later wake. A repeat of an
    identical send in the same run (same target, message type and canonical
    JSON payload; for a reply, same message id) is not queued again and
    returns ``already queued: <id> ...``. ``update_state`` returns the
    top-level keys it changed (``updated: a, b``), or :data:`UNCHANGED`. When
    the change makes one of the assistant's views (stored, or published this
    wake) newly degrade a node to a placeholder, the patch still applies and
    the result adds ``(view problems: <view>/<node>: <problem>; ...)``: at
    most :data:`MAX_VIEW_PROBLEMS`, each problem at most
    :data:`MAX_VIEW_PROBLEM_CHARS` characters. Problems are compared by
    message, so the check is approximate (see ``docs/concepts/assistants.md``).

    ``show_artifact`` and ``dismiss_artifact`` are sequential tools, so a response holding
    either runs its calls in order, and a show followed by a dismissal ends dismissed.

    With a read grant, ``update_state``, ``publish_view``, ``show_artifact``,
    ``reply_to_message``, a contract tool or a ``compartment_write`` label holding a
    stored value is refused with :data:`LEAK_REFUSED` and nothing changes, or with
    :data:`LEAK_UNCHECKED` if
    the keeper refuses the check or a stored record cannot be read. Any other keeper
    failure there fails the run, so nothing is kept. See
    ``docs/concepts/compartments.md`` for what the check does not cover.
    """
    by_id = {m.id: m for m in messages}
    spec = record.spec
    allowed = {(r.address, r.message_type) for r in spec.allowed_contracts} if spec else set()
    wake_calls = 0
    sent = _SentThisRun()
    nudging = _nudging(request_limit)
    leaks = _LeakGuard(keeper if has_read_grant(grants) else None, record.address)

    # update_state, publish_view and the sending tools are async so they run on the
    # event loop (sync tools run in worker threads) and change the buffer without
    # yielding: no check-then-act races, and an update_state always sees a view
    # published before it. The leak check does yield, so it comes before the buffer
    # is touched. It holds that order: the keeper's lock is first come, first served,
    # and without a read grant the check never yields.
    @nudging
    async def update_state(run: RunContext[Any], patch: dict[str, Any]) -> str:
        """Merge-patch your state (RFC 7386: null deletes a key); returns the changed keys."""
        if (refused := await leaks.state_refusal(patch, ctx.state)) is not None:
            return refused
        before = ctx.state
        try:
            after = ctx.update_state(patch)
        except ValueError as exc:  # StateValidationError
            return _error(exc)
        keys = dict.fromkeys([*patch, *before, *after])
        changed = [k for k in keys if _as_json(before, k) != _as_json(after, k)]
        if not changed:
            return UNCHANGED
        result = f"updated: {', '.join(changed)}"
        breaks = ctx._view_breaks(before, changed)[:MAX_VIEW_PROBLEMS]
        if breaks:
            result += f" (view problems: {'; '.join(_view_problem(b) for b in breaks)})"
        return result

    @nudging
    async def reply_to_message(
        run: RunContext[Any], message_id: str, message_type: str, payload: dict[str, Any]
    ) -> str:
        """Reply to one of the new messages by its id; delivered after this wake ends."""
        msg = by_id.get(message_id)
        if msg is None:
            return "ERROR: unknown message id"
        if msg.sender not in known_addresses:
            return _unreachable(msg.sender)
        if contracts.for_address(msg.sender) and (msg.sender, message_type) not in allowed:
            return (
                f"ERROR: replying {message_type!r} to {msg.sender!r} is not in your"
                " allowed_contracts — this message needs no reply; do not retry"
            )
        if (refused := await leaks.refusal([message_type, payload])) is not None:
            return refused
        return sent.queue(
            ("reply", message_id, message_type),
            payload,
            lambda: ctx.reply(msg, message_type, payload),
            REPLY_NOTE,
        )

    @nudging
    async def schedule_wake(run: RunContext[Any], at_iso: str, reason: str) -> str:
        """Schedule a one-off wake at a future ISO-8601 time with a UTC offset."""
        # async: runs on the event loop (sync tools run in worker threads), so
        # the call counter cannot race between parallel tool calls.
        nonlocal wake_calls
        wake_calls += 1
        if wake_calls > MAX_WAKES_PER_RUN:
            return f"ERROR: at most {MAX_WAKES_PER_RUN} schedule_wake calls per run"
        try:
            at = datetime.fromisoformat(at_iso)
        except ValueError as exc:
            return _error(exc)
        if at.tzinfo is None or at.utcoffset() is None:
            return "ERROR: at_iso must include a timezone offset"
        if at <= ctx.now:
            return f"ERROR: at_iso must be after now ({ctx.now.isoformat()})"
        ctx.schedule_once(at, reason)
        return f"scheduled: {at.isoformat()}"

    @nudging
    async def publish_view(
        run: RunContext[Any], name: str, root: dict[str, Any], version: int = 1
    ) -> str:
        """Publish (replace) your screen named ``name``; root is a view tree. See describe_blocks."""
        try:
            # Validated first: the check reads the view's fields, and a view that
            # fails here is kept nowhere.
            spec = ViewSpec(name=name, root=ViewNode.model_validate(root), version=version)
            if (refused := await leaks.view_refusal(spec)) is not None:
                return refused
            warnings = ctx.publish_view(spec)
        except ViewValidationError as exc:
            return "ERROR: " + "; ".join(exc.problems)
        except ValidationError as exc:
            return "ERROR: " + "; ".join(_pydantic_problems(exc))
        except (ValueError, TypeError) as exc:
            return _error(exc)
        if warnings:
            return f"published: {name} (warnings: {'; '.join(warnings)})"
        return f"published: {name}"

    @nudging
    async def show_artifact(
        run: RunContext[Any],
        artifact_id: str,
        intent: str,
        title: str,
        a11y_label: str,
        root: dict[str, Any],
        allowed_actions: list[str] | None = None,
        expires_in_s: float | None = None,
        source_refs: list[str] | None = None,
    ) -> str:
        """Show (or update, same id) a generated screen on the owner's display; root is a view tree."""
        try:
            check_artifact_id(artifact_id)
            status = await ctx.artifact_status(artifact_id)
            if status == "kept":
                return (
                    "ERROR: the owner kept that artifact as they saw it;"
                    " only the owner can unpin it. Use another artifact_id"
                )
            if status is None and ctx.has_stored_view(view_name_for(artifact_id)):
                return "ERROR: that id names one of your views; choose another artifact_id"
            tree = ViewNode.model_validate(root)
            fields = checked_fields(
                artifact_id=artifact_id,
                intent=intent,
                title=title,
                a11y_label=a11y_label,
                allowed_actions=allowed_actions,
                source_refs=source_refs,
                approval_requirements=None,
            )
            spec = ViewSpec(name=view_name_for(artifact_id), root=tree)
            if (refused := await leaks.artifact_refusal(spec, leak_text(fields))) is not None:
                return refused
            warnings = ctx.show_artifact(
                artifact_id,
                intent=intent,
                title=title,
                a11y_label=a11y_label,
                root=tree,
                allowed_actions=allowed_actions,
                expires_in_s=expires_in_s,
                source_refs=source_refs,
            )
        except ViewValidationError as exc:
            return "ERROR: " + "; ".join(exc.problems)
        except ValidationError as exc:
            return "ERROR: " + "; ".join(_pydantic_problems(exc))
        except (ValueError, TypeError) as exc:
            return _error(exc)
        if warnings:
            return f"shown: {artifact_id} (warnings: {'; '.join(warnings)})"
        return f"shown: {artifact_id}"

    @nudging
    async def dismiss_artifact(run: RunContext[Any], artifact_id: str) -> str:
        """Take one of your artifacts off the owner's display; it stays searchable."""
        try:
            check_artifact_id(artifact_id)
            status = await ctx.artifact_status(artifact_id)
            if status is None and artifact_id not in ctx.artifacts:
                return "ERROR: you have no such artifact"
            if status in ("pinned", "kept"):
                return (
                    "ERROR: that artifact is pinned; only the owner can unpin it,"
                    " so it stays on the display"
                )
            ctx.dismiss_artifact(artifact_id)
        except ValueError as exc:
            return _error(exc)
        return f"dismissed: {artifact_id}"

    @nudging
    def describe_blocks(run: RunContext[Any], types: list[str] | None = None) -> str:
        """How to build a view: block data schemas (all, or only ``types``), hints, node shape."""
        wanted = ui_registry.list_types() if types is None else types
        blocks: dict[str, Any] = {}
        unknown: list[str] = []
        for t in dict.fromkeys(wanted):
            cls = ui_registry.get(t)
            if cls is None:
                unknown.append(t)
            else:
                blocks[t] = _data_schema(cls)
        out = {
            "blocks": blocks,
            "hints": Hints.model_json_schema(),
            "view_node": {"schema": ViewNode.model_json_schema(), "note": VIEW_NODE_NOTE},
            "unknown": unknown,
        }
        return json.dumps(out, separators=(",", ":"))

    tools = [
        Tool(update_state),
        Tool(reply_to_message),
        Tool(schedule_wake),
        Tool(publish_view),
        Tool(show_artifact, sequential=True),
        Tool(dismiss_artifact, sequential=True),
        Tool(describe_blocks),
    ]
    for ref in spec.allowed_contracts if spec is not None else []:
        contract = contracts.get(ref.address, ref.message_type)
        if contract is None:
            raise LookupError(
                f"allowed contract {ref.address}/{ref.message_type} is not registered"
            )
        tools.append(_contract_tool(ctx, contract, known_addresses, sent, leaks, request_limit))
    if keeper is not None:
        tools.extend(
            _compartment_tools(
                keeper, record.address, grants, messages, owner_senders, leaks, request_limit
            )
        )
    if request_limit is not None:
        prepare = _ending_on_last_request(request_limit)
        for tool in tools:
            tool.prepare = prepare
    return tools


class _SentThisRun:
    """The run's queued messages by (kind, target, type, canonical payload): sends once each.

    A model that does not wait for a reply tends to resend; an identical
    second send returns the first id instead of queueing a duplicate.
    """

    def __init__(self) -> None:
        self._ids: dict[tuple[str, ...], str] = {}

    def queue(
        self,
        target: tuple[str, str, str],
        payload: Any,
        enqueue: Callable[[], str],
        note: str,
    ) -> str:
        try:
            key = (*target, json.dumps(payload, sort_keys=True, separators=(",", ":")))
        except (ValueError, TypeError) as exc:  # not JSON: enqueue would reject it too
            return _error(exc)
        if (queued := self._ids.get(key)) is not None:
            return f"already queued: {queued} {DUPLICATE_NOTE}"
        try:
            message_id = enqueue()
        except (ValueError, TypeError) as exc:  # ContractViolation, bad address/payload
            return _error(exc)
        self._ids[key] = message_id
        return f"queued: {message_id} {note}"


class _LeakGuard:
    """Refuses what would carry a value the assistant can read out of its compartment.

    Args:
        keeper: The keeper, or ``None`` if this assistant has nothing to check.
        address: The assistant; never a name a model gave.
    """

    def __init__(self, keeper: Keeper | None, address: str) -> None:
        self._keeper = keeper
        self._address = address

    async def refusal(self, outgoing: Any) -> str | None:
        """The tool result refusing a send or label, or ``None`` if it may go.

        Crosses to someone else, so a record's keys count as well as its values.
        """
        if self._keeper is None:
            return None
        return await self._check(self._keeper, outgoing_text(outgoing), match_keys=True)

    async def state_refusal(self, patch: dict[str, Any], state: dict[str, Any]) -> str | None:
        """The tool result refusing a state patch, or ``None`` if it may apply.

        Stays with this assistant unless a view binds it, so a record's keys don't count,
        and neither does a removal or a string or key ``state`` holds exactly: that says
        nothing new, and refusing it would block every later change to it.
        """
        if self._keeper is None:
            return None
        news = _news_in_patch(patch, *_held_in_state(state))
        return await self._check(self._keeper, outgoing_text(news), match_keys=False)

    async def view_refusal(self, spec: ViewSpec) -> str | None:
        """The tool result refusing a view, or ``None`` if it may be published."""
        if self._keeper is None:
            return None
        return await self._check(self._keeper, _view_text(spec), match_keys=False)

    async def artifact_refusal(self, spec: ViewSpec, words: list[Any]) -> str | None:
        """The tool result refusing an artifact, or ``None`` if it may be shown.

        Its tree as for a view, plus the words the artifact puts beside it.
        """
        if self._keeper is None:
            return None
        text = _view_text(spec) + "\n" + outgoing_text(words, keys=False)
        return await self._check(self._keeper, text, match_keys=False)

    async def _check(self, keeper: Keeper, text: str, *, match_keys: bool) -> str | None:
        try:
            labels = await keeper.leak_check(self._address, text, match_keys=match_keys)
        except (CompartmentCorrupt, CompartmentDenied):
            logger.warning("{a}: refused, the leak check failed", a=self._address)
            return LEAK_UNCHECKED
        return LEAK_REFUSED.format(labels=", ".join(labels)) if labels else None


def _contract_tool(
    ctx: WakeContext,
    contract: Contract,
    known: frozenset[str],
    sent: _SentThisRun,
    leaks: _LeakGuard,
    request_limit: int | None,
) -> Tool:
    @_nudging(request_limit)
    async def send(run: RunContext[Any], **payload: Any) -> str:
        if contract.address not in known:
            return _unreachable(contract.address)
        if (refused := await leaks.refusal(payload)) is not None:
            return refused
        return sent.queue(
            ("send", contract.address, contract.message_type),
            payload,
            lambda: ctx.send(contract.address, contract.message_type, payload),
            SEND_NOTE,
        )

    return Tool.from_schema(
        send,
        name=contract_tool_name(contract),
        description=contract.description,
        json_schema=contract.payload_schema,
        takes_ctx=True,
    )


_KEEPER_REFUSALS = (CompartmentDenied, KeyError, ValueError, TypeError, RuntimeError)
"""What the keeper raises over a call a model made (``CompartmentCorrupt`` is a
``RuntimeError``). A database failure is not here: it fails the run, which retries."""


def _keeper_error(exc: Exception) -> str:
    """``exc`` as a tool result. The keeper's errors never carry a value."""
    return "ERROR: no such record" if isinstance(exc, KeyError) else _error(exc)


def _record_view(record: Record) -> dict[str, Any]:
    pointer = record.pointer
    return {
        "record_id": pointer.record_id,
        "label": pointer.label,
        "created_at": pointer.created_at.isoformat(),
        "created_by": pointer.created_by,
        "value": record.value,
    }


def _compartment_tools(
    keeper: Keeper,
    address: str,
    grants: Sequence[Grant],
    messages: list[Message],
    owner_senders: frozenset[str],
    leaks: _LeakGuard,
    request_limit: int | None,
) -> list[Tool]:
    """The tools ``grants`` allow; none at all without a grant.

    A read grant gives ``compartment_read`` and ``compartment_prepare_release``, a
    write grant ``compartment_write`` and ``compartment_delete``. The actor is always
    ``address`` and the owner's turn always the batch's most recent owner message,
    so a model can name neither. Granting, revoking, redeeming and the audit trail
    are never tools.
    """
    nudging = _nudging(request_limit)
    owner_turn = next((m.id for m in reversed(messages) if m.sender in owner_senders), None)

    @nudging
    async def compartment_read(
        run: RunContext[Any], compartment: str, record_id: str | None = None, limit: int = 20
    ) -> str:
        """Read private records for your own work, newest first: one by id, or up to ``limit``."""
        try:
            records = await keeper.read(address, compartment, record_id=record_id, limit=limit)
        except _KEEPER_REFUSALS as exc:
            return _keeper_error(exc)
        return json.dumps([_record_view(r) for r in records], ensure_ascii=False)

    @nudging
    async def compartment_prepare_release(
        run: RunContext[Any], compartment: str, record_id: str
    ) -> str:
        """Prepare one record for the owner's screen; returns a ticket id, never the value.

        Works only while answering a message from the owner.
        """
        if owner_turn is None:
            await keeper.refuse_release(address, compartment, record_id)
            return NO_OWNER_TURN
        try:
            ticket = await keeper.prepare_release(
                address, compartment, record_id, owner_turn_id=owner_turn
            )
        except _KEEPER_REFUSALS as exc:
            return _keeper_error(exc)
        return ticket.ticket_id

    @nudging
    async def compartment_write(
        run: RunContext[Any], compartment: str, label: str, value: dict[str, Any]
    ) -> str:
        """Store a new private record at once; ``label`` is plaintext, so keep it general."""
        # A label shows without any grant, so it must not hold what another record holds.
        if (refused := await leaks.refusal(label)) is not None:
            return refused
        try:
            pointer = await keeper.write(address, compartment, label, value)
        except _KEEPER_REFUSALS as exc:
            return _keeper_error(exc)
        return f"stored: {pointer.record_id}"

    @nudging
    async def compartment_delete(run: RunContext[Any], record_id: str) -> str:
        """Remove a private record for good, at once."""
        try:
            await keeper.delete(address, record_id)
        except _KEEPER_REFUSALS as exc:
            return _keeper_error(exc)
        return f"deleted: {record_id}"

    tools: list[Tool] = []
    if has_read_grant(grants):
        tools += [Tool(compartment_read), Tool(compartment_prepare_release)]
    if _has_write_grant(grants):
        tools += [Tool(compartment_write), Tool(compartment_delete)]
    return tools


def answering_model_name(result: Any, model: Any) -> str:
    """The model that produced ``result``'s final response, else ``model``'s name.

    A wrapper such as :class:`~orqest.healing.FallbackModel`, or a provider
    that answers with a dated snapshot, reports the real model on the response.
    """
    try:
        name = result.response.model_name
    except ValueError:  # no response in the run's history
        name = None
    return name or getattr(model, "model_name", str(model))


def usage_event_data(address: str, messages: int, model: str, usage: Any) -> dict[str, Any]:
    """Data for the ``assistant.run.completed`` event."""
    return {
        "address": address,
        "messages": messages,
        "model": model,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "requests": usage.requests,
        "tool_calls": usage.tool_calls,
    }
