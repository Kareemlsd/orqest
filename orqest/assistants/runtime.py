"""The assistants runtime: registration, sending, and transactional ``tick()``."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from jsonschema import Draft202012Validator
from loguru import logger
from pydantic import BaseModel

from orqest.agents.state import GlobalState
from orqest.assistants._db import open_db, transaction
from orqest.assistants.context import (
    CodeHandler,
    WakeContext,
    check_persistable_state,
    json_roundtrip,
)
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.inbox import Inbox
from orqest.assistants.live_views import LiveViews, SafeViewContext, ViewSnapshot
from orqest.assistants.llm import (
    build_runtime_tools,
    check_contract_tools,
    memory_content,
    message_types,
    render_wake_prompt,
)
from orqest.assistants.messages import Message
from orqest.assistants.schedule import Wake
from orqest.assistants.scheduler import Scheduler
from orqest.assistants.spec import AssistantSpec
from orqest.assistants.store import AssistantRecord, AssistantStatus, AssistantStore
from orqest.assistants.views import ViewStore
from orqest.memory.store import MemoryEntry, MemoryFilter, MemoryStore
from orqest.observability.events import AgentEvent
from orqest.sandbox._identifiers import check_identifier
from orqest.ui.registry import ComponentRegistry, default_registry
from orqest.ui.view import ViewSpec, fallback_view, resolve_view

if TYPE_CHECKING:
    import aiosqlite
    from pydantic_ai.models import Model

    from orqest.autonomy.factory import AgentFactory
    from orqest.observability.events import EventBus


class UnknownRecipient(LookupError):
    """The addressed assistant does not exist or is retired."""


_MAX_MESSAGES_PER_TICK = 20
"""Messages one recipient may process per :meth:`AssistantRuntime.tick`."""

_CURRENT_RUN: ContextVar[tuple[AssistantRuntime, str] | None] = ContextVar(
    "orqest_assistant_run", default=None
)
"""``(runtime, address)`` of the run executing in the current task, if any."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AssistantRuntime:
    """Runs durable assistants over one SQLite database.

    Every processed message is either fully committed (state change, outgoing
    messages, scheduled wakes, published views and the message's completion in
    one transaction) or leaves no trace beyond a retry/failure record. Use as
    an async context manager.

    Args:
        db_path: SQLite database file (created if missing).
        factory: Agent factory that spawns llm assistants; required by
            :meth:`create` and for llm assistants to run.
        contracts: Message contracts; defaults to an empty registry (accept all).
        memory: Optional episodic memory for llm assistants (best-effort).
        bus: Event bus for runtime events such as dead-lettered messages and
            live views: after each successful commit the committing
            assistant's stored views are resolved against the committed state
            and their changes emitted as ``ui.view.init`` / ``ui.view.delta``
            (best-effort; see :class:`orqest.assistants.live_views.LiveViews`).
        clock: Source of tz-aware "now".
        model: Model for llm assistants; ``None`` resolves ``spec.agent.model``.
        max_attempts: Processing attempts before a message is marked failed.
            A message whose attempt crashes the process counts that attempt
            too: at startup, an interrupted message that has used all its
            attempts is dead-lettered instead of being retried.
        backoff_base_s: Base of the exponential retry backoff, in seconds.
        run_timeout_s: Time limit for one handler call or model run; on
            expiry the run fails with ``TimeoutError`` and goes through the
            normal retry / dead-letter path. ``None`` disables the limit.
            :meth:`tick` waits for its slowest recipient: up to this limit
            per message, plus up to another ``run_timeout_s`` for view
            emission when a bus is set, and a code assistant runs up to 20
            messages per tick. Emission (database reads, the view-context
            builder and ``bus.emit``) runs after each commit while the
            address lock is held.
        ui_registry: Components assistants' views may use; defaults to
            :func:`orqest.ui.registry.default_registry`.
        view_context: Async builder of the binding context views are
            validated against, awaited once per run (outside any transaction,
            within ``run_timeout_s``) with a copy of the assistant's record.
            Its ``"state"`` key is replaced by the run's working state when a
            view is published, and by the committed state when views are
            emitted or rendered (it is then awaited again, with the committed
            record). Defaults to ``{"state": record.state}``. A builder that
            raises, times out or returns a non-dict does not fail the run: a
            warning is logged (once per failure streak per address) and the
            default context is used instead. One exception: when
            ``run_timeout_s`` is not larger than ``view_context_timeout_s``,
            a hung builder is cut off by the run timeout itself and fails the
            run.
        view_context_timeout_s: Budget for one ``view_context`` call, capped
            by ``run_timeout_s``; ``None`` leaves only that cap. On expiry the
            default context is used, as for a builder exception.

    Raises:
        ValueError: If ``run_timeout_s`` or ``view_context_timeout_s`` is
            not positive.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        factory: AgentFactory | None = None,
        contracts: ContractRegistry | None = None,
        memory: MemoryStore | None = None,
        bus: EventBus | None = None,
        clock: Callable[[], datetime] = _utc_now,
        model: Model | None = None,
        max_attempts: int = 5,
        backoff_base_s: float = 2.0,
        run_timeout_s: float | None = 300.0,
        ui_registry: ComponentRegistry | None = None,
        view_context: Callable[[AssistantRecord], Awaitable[dict[str, Any]]] | None = None,
        view_context_timeout_s: float | None = 5.0,
    ) -> None:
        if run_timeout_s is not None and run_timeout_s <= 0:
            raise ValueError("run_timeout_s must be positive or None")
        if view_context_timeout_s is not None and view_context_timeout_s <= 0:
            raise ValueError("view_context_timeout_s must be positive or None")
        self._db_path = db_path
        self._factory = factory
        self._contracts = contracts if contracts is not None else ContractRegistry()
        self._memory = memory
        self._bus = bus
        self._clock = clock
        self._model = model
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._run_timeout_s = run_timeout_s
        self._ui_registry = ui_registry if ui_registry is not None else default_registry()
        budgets = [t for t in (view_context_timeout_s, run_timeout_s) if t is not None]
        self._view_context = SafeViewContext(view_context, min(budgets) if budgets else None)
        self._db: aiosqlite.Connection | None = None
        self._inbox: Inbox | None = None
        self._store: AssistantStore | None = None
        self._scheduler: Scheduler | None = None
        self._views: ViewStore | None = None
        self._handlers: dict[str, CodeHandler] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._warned_blockers: set[tuple[str, str]] = set()
        self._live = None if bus is None else LiveViews(bus, self._ui_registry)

    async def __aenter__(self) -> Self:
        """Open the database and recover messages interrupted by a crash.

        An interrupted (``processing``) message that has used all
        ``max_attempts`` crashed the runtime on its last attempt: it is
        dead-lettered (``assistant.message.dead``). Others return to pending.
        """
        self._db = await open_db(self._db_path)
        self._inbox = Inbox(self._db)
        self._store = AssistantStore(self._db)
        self._scheduler = Scheduler(self._db, self._inbox, self._store)
        self._views = ViewStore(self._db)
        try:
            async with transaction(self._db):
                dead = await self._inbox.fail_exhausted(self._max_attempts)
                await self._inbox.recover()
                for retired in await self._store.list(status="retired"):
                    await self._inbox.fail_pending(retired.address, "recipient retired")
        except BaseException:
            await self._close()
            raise
        for msg in dead:
            await self._emit_dead(msg.recipient, msg.id, msg.type, msg.last_error or "")
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the database. Handlers are unbound (re-register on every start)."""
        await self._close()

    async def _close(self) -> None:
        db, self._db, self._inbox, self._store = self._db, None, None, None
        self._scheduler, self._views = None, None
        self._handlers.clear()
        self._locks.clear()
        if self._live is not None:
            self._live.clear()  # renderers re-initialise from the next emission
        if db is not None:
            await db.close()

    def _conn(self) -> tuple[aiosqlite.Connection, Inbox, AssistantStore]:
        if self._db is None or self._inbox is None or self._store is None:
            raise RuntimeError("AssistantRuntime is not open; use 'async with'")
        return self._db, self._inbox, self._store

    @property
    def inbox(self) -> Inbox:
        """The message inbox, for read-only inspection by tests and admin views.

        Calls on it bypass the runtime's transaction lock, so they may observe a
        concurrently running tick's uncommitted writes. Do not write through it.
        """
        return self._conn()[1]

    async def get(self, address: str) -> AssistantRecord:
        """Fetch an assistant record.

        Raises:
            UnknownRecipient: If no assistant has this address.
        """
        db, _, store = self._conn()
        async with transaction(db):
            record = await store.get(address)
        if record is None:
            raise UnknownRecipient(address)
        return record

    async def register_code(
        self,
        address: str,
        handler: CodeHandler,
        *,
        state_schema: dict[str, Any] | None = None,
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        """Bind an in-process handler, creating the ``code`` record if missing.

        An existing record keeps its persisted state and schema; only the
        handler is bound (a warning is logged if a different ``state_schema``
        is passed). Handlers live in memory, so register on every start.

        Raises:
            ValueError: If the address is invalid or belongs to an llm assistant.
            StateValidationError: If a new record's initial state is not strict
                JSON or violates the schema.
        """
        check_identifier(address, kind="address")
        db, _, store = self._conn()
        state = dict(initial_state or {})
        async with transaction(db):
            existing = await store.get(address)
            if existing is None:
                if state_schema is not None:
                    Draft202012Validator.check_schema(state_schema)
                state = check_persistable_state(state, state_schema)
                await store.insert(
                    AssistantRecord(
                        address=address,
                        kind="code",
                        status="active",
                        version=1,
                        state=state,
                        state_schema=state_schema,
                    )
                )
            elif existing.kind != "code":
                raise ValueError(f"assistant {address!r} is a {existing.kind!r} assistant")
            elif state_schema is not None and state_schema != existing.state_schema:
                logger.warning(
                    "code assistant {a!r} keeps its stored state_schema; the different"
                    " state_schema passed to register_code is ignored",
                    a=address,
                )
        self._handlers[address] = handler

    def _check_spec_contracts(self, spec: AssistantSpec) -> None:
        allowed = []
        for ref in spec.allowed_contracts:
            contract = self._contracts.get(ref.address, ref.message_type)
            if contract is None:
                raise ValueError(
                    f"allowed contract {ref.address}/{ref.message_type} is not registered"
                )
            allowed.append(contract)
        check_contract_tools(allowed)

    async def create(self, address: str, spec: AssistantSpec) -> AssistantRecord:
        """Create an llm assistant from a spec.

        Inserts the record (state = ``spec.initial_state``), snapshots the spec
        version and installs the spec's wakes, all in one transaction.

        Returns:
            The created record.

        Raises:
            RuntimeError: If the runtime has no agent factory.
            ValueError: If the address is invalid or taken, an
                ``allowed_contracts`` ref is not registered, or the allowed
                contracts cannot become distinct tools (name collision, name
                over 64 characters, non-object payload schema).
            StateValidationError: If ``spec.initial_state`` is not strict JSON
                (e.g. holds NaN).
        """
        if self._factory is None:
            raise RuntimeError("create() needs an AgentFactory; pass factory= to AssistantRuntime")
        check_identifier(address, kind="address")
        self._check_spec_contracts(spec)
        db, _, store = self._conn()
        state = check_persistable_state(dict(spec.initial_state), spec.state_schema)
        record = AssistantRecord(
            address=address,
            kind="llm",
            status="active",
            version=spec.version,
            spec=spec,
            state=state,
            state_schema=spec.state_schema,
        )
        async with transaction(db):
            await store.insert(record)  # ValueError if the address exists
            await store.save_version(address, spec.version, spec, state)
            await self._sched().sync_spec_wakes(address, spec.schedule, self._clock())
        return record

    async def _active_record(self, store: AssistantStore, address: str) -> AssistantRecord:
        record = await store.get(address)
        if record is None or record.status == "retired":
            raise UnknownRecipient(address)
        return record

    async def _emit_lifecycle(self, address: str, action: str, version: int) -> None:
        if self._bus is not None:
            await self._bus.emit(
                AgentEvent(
                    event_type="assistant.lifecycle",
                    agent_name=address,
                    data={"action": action, "version": version},
                )
            )

    def _check_not_own_run(self, address: str, action: str) -> None:
        """Refuse a lifecycle call on the address whose run is calling it.

        It would wait on the per-address lock its own run holds (deadlock).
        """
        current = _CURRENT_RUN.get()
        if current is not None and current[0] is self and current[1] == address:
            raise RuntimeError(
                f"cannot {action} {address!r} from inside its own run (it would wait for"
                " itself); call it from outside the handler, e.g. after tick() returns"
            )

    async def _set_status(self, address: str, status: AssistantStatus, action: str) -> None:
        self._check_not_own_run(address, action)
        db, inbox, store = self._conn()
        # The per-address lock makes the change wait for any in-flight run's commit.
        async with self._lock_for(address), transaction(db):
            record = await self._active_record(store, address)
            if record.status == status:
                return
            await store.set_status(address, status)
            if status == "retired":
                await inbox.fail_pending(address, "recipient retired")
                await self._sched().deactivate(address)
        if status == "retired" and self._live is not None:
            self._live.forget(address)
        await self._emit_lifecycle(address, action, record.version)

    async def pause(self, address: str) -> None:
        """Stop processing an assistant until :meth:`resume`.

        Its pending messages wait; recurring wakes are skipped, ``once`` wakes
        are enqueued and wait in the inbox. Waits for an in-flight run of the
        assistant to finish.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            RuntimeError: If called from inside this assistant's own run.
        """
        await self._set_status(address, "paused", "pause")

    async def resume(self, address: str) -> None:
        """Resume a paused assistant.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            RuntimeError: If called from inside this assistant's own run.
        """
        await self._set_status(address, "active", "resume")

    async def retire(self, address: str) -> None:
        """Retire an assistant permanently.

        Pending messages become ``failed`` (``last_error="recipient retired"``)
        and its wakes go inactive. Retired is terminal.

        Raises:
            UnknownRecipient: If the assistant is missing or already retired.
            RuntimeError: If called from inside this assistant's own run.
        """
        await self._set_status(address, "retired", "retire")

    async def redesign(
        self,
        address: str,
        spec: AssistantSpec,
        *,
        migrate: Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]
        | None = None,
    ) -> AssistantRecord:
        """Replace an llm assistant's spec with the next version, migrating its state.

        The new state is ``migrate(old_state)`` (default: unchanged; ``migrate``
        may be sync or async) and must satisfy ``spec.state_schema``. The
        current state is read and migrated while the address lock is held, so
        no run of this assistant can commit in between; the new spec, state,
        version snapshot and wakes are then written in one transaction. A
        failure anywhere leaves everything as it was.

        Returns:
            The updated record.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            TypeError: If the assistant is a code assistant.
            ValueError: If ``spec.version`` is not ``current + 1`` or an
                allowed contract is not registered.
            StateValidationError: If the migrated state is invalid.
            RuntimeError: If called from inside this assistant's own run.
        """
        self._check_not_own_run(address, "redesign")
        db, _, store = self._conn()
        async with self._lock_for(address):
            async with transaction(db):
                record = await self._active_record(store, address)
            if record.kind != "llm":
                raise TypeError(f"{address!r} is a code assistant; it has no spec to redesign")
            if spec.version != record.version + 1:
                raise ValueError(f"spec.version must be {record.version + 1}, got {spec.version}")
            self._check_spec_contracts(spec)
            # Migrate outside any transaction (it may be slow or async); the
            # address lock keeps runs and other lifecycle calls out meanwhile.
            old = json_roundtrip(record.state, "state")
            migrated = old if migrate is None else migrate(old)
            if inspect.isawaitable(migrated):
                migrated = await migrated
            new_state = check_persistable_state(migrated, spec.state_schema)
            async with transaction(db):
                await store.replace_spec(address, spec, new_state)
                await store.save_version(address, spec.version, spec, new_state)
                await self._sched().sync_spec_wakes(address, spec.schedule, self._clock())
            await self._emit_views(address, [])  # under the lock, outside the transaction
        await self._emit_lifecycle(address, "redesign", spec.version)
        return record.model_copy(
            update={
                "version": spec.version,
                "spec": spec,
                "state": new_state,
                "state_schema": spec.state_schema,
            }
        )

    async def rollback(self, address: str, version: int) -> AssistantRecord:
        """Restore an old version's spec and state as a new version.

        History stays append-only: the old content is copied to
        ``current + 1``.

        Returns:
            The updated record.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            TypeError: If the assistant is a code assistant.
            ValueError: If ``version`` was never saved.
            RuntimeError: If called from inside this assistant's own run.
        """
        self._check_not_own_run(address, "rollback")
        db, _, store = self._conn()
        async with self._lock_for(address):
            async with transaction(db):
                record = await self._active_record(store, address)
                if record.kind != "llm":
                    raise TypeError(
                        f"{address!r} is a code assistant; it has no versions to roll back"
                    )
                saved = await store.get_version(address, version)
                if saved is None or saved[0] is None:
                    raise ValueError(f"{address!r} has no version {version}")
                old_spec, old_state = saved
                new_version = record.version + 1
                spec = old_spec.model_copy(update={"version": new_version})
                self._check_spec_contracts(spec)
                await store.replace_spec(address, spec, old_state)
                await store.save_version(address, new_version, spec, old_state)
                await self._sched().sync_spec_wakes(address, spec.schedule, self._clock())
            await self._emit_views(address, [])  # under the lock, outside the transaction
        await self._emit_lifecycle(address, "rollback", new_version)
        return record.model_copy(
            update={
                "version": new_version,
                "spec": spec,
                "state": old_state,
                "state_schema": spec.state_schema,
            }
        )

    async def send(
        self,
        sender: str,
        recipient: str,
        message_type: str,
        payload: dict[str, Any],
        *,
        reply_to: str | None = None,
    ) -> str:
        """Enqueue a message to an existing, non-retired assistant.

        Returns:
            The new message id.

        Raises:
            UnknownRecipient: If the recipient is missing or retired.
            ContractViolation: If the recipient's contracts reject the message.
        """
        db, inbox, store = self._conn()
        now = self._clock()
        msg = Message(
            sender=sender,
            recipient=recipient,
            type=message_type,
            payload=payload,
            reply_to=reply_to,
            available_at=now,
            created_at=now,
        )
        async with transaction(db):
            status = await store.get_status(recipient)
            if status is None or status == "retired":
                raise UnknownRecipient(recipient)
            self._contracts.validate(recipient, message_type, payload)
            return await inbox.enqueue(msg)

    def _sched(self) -> Scheduler:
        self._conn()
        assert self._scheduler is not None
        return self._scheduler

    def _view_store(self) -> ViewStore:
        self._conn()
        assert self._views is not None
        return self._views

    async def schedule_once(self, address: str, at: datetime, reason: str) -> str:
        """Persist a one-shot wake for an assistant.

        Returns:
            The wake id.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            ValueError: If ``at`` is not timezone-aware.
        """
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("'at' must be timezone-aware")
        db, _, store = self._conn()
        now = self._clock()
        async with transaction(db):
            status = await store.get_status(address)
            if status is None or status == "retired":
                raise UnknownRecipient(address)
            return await self._sched().add_once(
                address, Wake(kind="once", at=at, reason=reason), now
            )

    async def tick(self) -> int:
        """Process due messages for every runnable recipient once.

        Recipients are chosen at the start of the tick, so a recipient first
        messaged during this tick runs on a later one. Different recipients run
        concurrently, and the tick returns when the slowest has finished, so a
        slow assistant delays it by up to ``run_timeout_s`` per message, plus
        up to another ``run_timeout_s`` for view emission when a bus is set.
        A code assistant's due messages run in FIFO order, claimed one at a time, at most 20 per tick. An llm
        assistant claims its due batch (at most 20) and handles it in one model
        run committed as one unit. Handler and model exceptions (including a
        timeout, or a ``CancelledError`` that is not a cancellation of the
        tick) are retried or dead-lettered (for every message of the batch)
        and never escape. With a bus set, live views are emitted after every
        commit — for a code assistant after each of its up to 20 messages —
        each emission bounded by ``run_timeout_s``. A
        recipient whose record cannot be decoded is skipped (logged once); its
        messages wait.

        Returns:
            The number of messages completed.

        Raises:
            BaseException: A ``BaseException`` from a handler propagates
                unchanged (the crash path; the in-flight message stays
                ``processing`` until :meth:`Inbox.recover` on the next start).
            Exception: Errors from the runtime's own commit or fail
                transactions (database errors) propagate too. This is
                crash-early: the run loop treats them as fatal. Everything is
                rolled back and the in-flight message is recovered on restart.
        """
        db, inbox, store = self._conn()
        now = self._clock()
        async with transaction(db):
            await self._sched().fire_due(now)  # wakes fired now are processed now
        async with transaction(db):
            recipients = await inbox.pending_recipients(now)
            records = [await store.get_decodable(a) for a in recipients]
        for r in records:
            if r is not None and r.kind == "llm" and r.status == "active" and self._factory:
                reason = self._llm_blocker(r)
                # Its messages wait until it can run; say so once, not every tick.
                if reason is not None and (r.address, reason) not in self._warned_blockers:
                    self._warned_blockers.add((r.address, reason))
                    logger.warning("assistant {a} not run: {r}", a=r.address, r=reason)
        runnable = [r.address for r in records if r is not None and self._runnable(r)]
        tasks = [asyncio.create_task(self._run_recipient(a, now)) for a in runnable]
        try:
            counts = await asyncio.gather(*tasks)
        except BaseException:
            # One run crashed: stop the others so nothing touches the
            # connection after tick() returns (their messages stay in
            # ``processing`` until ``recover()`` on the next start).
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return sum(counts)

    async def run_forever(self, poll_interval_s: float = 0.5) -> None:
        """Call :meth:`tick` in a loop until cancelled.

        Sleeps ``poll_interval_s`` only after a tick that completed nothing, so
        a backlog drains without delay. Cancelling the task stops the loop and
        the ``CancelledError`` propagates (standard asyncio: awaiting the
        cancelled task raises it). Cancel it before leaving the runtime's
        ``async with`` block. Any other exception, including database errors
        from the runtime's own transactions, is fatal and propagates
        (crash-early); in-flight messages are recovered on the next start.
        """
        while True:
            if await self.tick() == 0:
                await asyncio.sleep(poll_interval_s)

    def _lock_for(self, address: str) -> asyncio.Lock:
        lock = self._locks.get(address)
        if lock is None:
            lock = self._locks[address] = asyncio.Lock()
        return lock

    def _runnable(self, record: AssistantRecord | None) -> bool:
        """Whether this runtime can run ``record`` now (active and has a driver)."""
        if record is None or record.status != "active":
            return False
        if record.kind == "code":
            return record.address in self._handlers
        return self._factory is not None and self._llm_blocker(record) is None

    def _llm_blocker(self, record: AssistantRecord) -> str | None:
        """Why an llm record cannot run against this runtime's config, or ``None``."""
        if record.spec is None:
            return "llm record has no spec"
        missing = [
            f"{ref.address}/{ref.message_type}"
            for ref in record.spec.allowed_contracts
            if self._contracts.get(ref.address, ref.message_type) is None
        ]
        if missing:
            return f"allowed contracts not registered: {', '.join(missing)}"
        return None

    async def _claim(
        self, address: str, now: datetime, limit: int
    ) -> tuple[AssistantRecord, list[Message]] | None:
        """Re-check the recipient and claim up to ``limit`` due messages, or ``None``."""
        db, inbox, store = self._conn()
        async with transaction(db):
            record = await store.get_decodable(address)
            if not self._runnable(record):
                return None
            claimed = await inbox.claim(address, now, limit=limit)
        return (record, claimed) if claimed else None

    async def _run_recipient(self, address: str, now: datetime) -> int:
        token = _CURRENT_RUN.set((self, address))  # guards self-targeted lifecycle calls
        try:
            async with self._lock_for(address):
                if address in self._handlers:
                    return await self._run_code(address, now)
                claim = await self._claim_llm(address, now)
                return 0 if claim is None else await self._process_llm(*claim)
        finally:
            _CURRENT_RUN.reset(token)

    async def _claim_llm(
        self, address: str, now: datetime
    ) -> tuple[AssistantRecord, list[Message], frozenset[str]] | None:
        """Claim an llm recipient's batch plus a snapshot of reachable addresses.

        Poison isolation: while any due message has failed before, claim only
        the oldest one, so a message that always fails the run dies alone
        instead of burning its siblings' retries.
        """
        db, inbox, store = self._conn()
        async with transaction(db):
            record = await store.get_decodable(address)
            if record is None or record.kind != "llm" or not self._runnable(record):
                return None
            retrying = await inbox.has_due_retry(address, now)
            limit = 1 if retrying else _MAX_MESSAGES_PER_TICK
            batch = await inbox.claim(address, now, limit=limit)
            if not batch:
                return None
            known = frozenset(r.address for r in await store.list() if r.status != "retired")
        return record, batch, known

    async def _run_code(self, address: str, now: datetime) -> int:
        """Run a code assistant's due messages one at a time, FIFO."""
        completed = 0
        for _ in range(_MAX_MESSAGES_PER_TICK):
            # Claim one message at a time, so a crash never burns retry
            # budget on messages that have not run.
            claim = await self._claim(address, now, 1)
            if claim is None:
                break
            record, [msg] = claim
            handler = self._handlers[address]
            completed += await self._execute(record, [msg], partial(handler.handle, msg))
        return completed

    async def _process_llm(
        self, record: AssistantRecord, batch: list[Message], known: frozenset[str]
    ) -> int:
        """Run one model call over the whole batch and commit it as one unit.

        ``known`` is the claim-time snapshot of addresses that can receive
        messages; tools reject other targets, and the commit re-checks.
        """
        factory, spec, address = self._factory, record.spec, record.address
        outputs: list[BaseModel] = []

        async def run(ctx: WakeContext) -> None:
            if factory is None or spec is None:  # excluded by _runnable; fail, never wedge
                raise RuntimeError(f"llm assistant {address!r} needs a factory and a spec")
            memories = await self._recall(address, batch)
            agent = factory.spawn(spec.agent, model=self._model)
            if agent.tools or agent.toolsets:  # spec §8: no capability beyond contracts
                raise RuntimeError(f"factory gave {address!r} tools outside allowed_contracts")
            tools = build_runtime_tools(
                ctx,
                record,
                self._contracts,
                batch,
                known_addresses=known,
                ui_registry=self._ui_registry,
            )
            for tool in tools:
                agent.add_tool(tool)
            prompt = render_wake_prompt(record, batch, memories, ctx.now, known_addresses=known)
            state = GlobalState()
            state.add_message("user", prompt)
            outputs.append(await agent.run(state))

        completed = await self._execute(record, batch, run)
        if completed:
            await self._remember(address, batch, outputs[0])
        return completed

    async def _recall(self, address: str, batch: list[Message]) -> list[MemoryEntry]:
        """Best-effort recall: up to 5 of this assistant's memories, by message type.

        One query per distinct type in the batch (stored memories are prefixed
        with their batch's types), merged and deduplicated by entry id.
        """
        if self._memory is None:
            return []
        found: dict[str, MemoryEntry] = {}
        filters = MemoryFilter(source_agent=address)
        try:
            for message_type in message_types(batch):
                for entry in await self._memory.recall(message_type, k=5, filters=filters):
                    found.setdefault(entry.id, entry)
        except Exception as exc:  # memory never blocks an assistant
            logger.warning("memory recall failed for {a}: {e}", a=address, e=exc)
        return list(found.values())[:5]

    async def _remember(self, address: str, batch: list[Message], output: BaseModel) -> None:
        """Best-effort store of a committed run's output as an episodic memory."""
        if self._memory is None:
            return
        try:
            await self._memory.store(
                MemoryEntry(
                    content=memory_content(batch, output.model_dump_json()),
                    memory_type="episodic",
                    source_agent=address,
                )
            )
        except Exception as exc:  # memory never blocks an assistant
            logger.warning("memory store failed for {a}: {e}", a=address, e=exc)

    async def _execute(
        self,
        record: AssistantRecord,
        batch: list[Message],
        run: Callable[[WakeContext], Awaitable[None]],
    ) -> int:
        """Run ``run`` on a fresh context, then commit or fail the whole batch.

        The single validate → commit → fail path shared by code and llm
        assistants. The view-context builder and ``run`` execute outside any
        transaction (they may be slow), together bounded by ``run_timeout_s``.
        A ``CancelledError`` from ``run`` while this task is not being
        cancelled (e.g. a library's cancelled future) is an ordinary failure;
        a real cancellation propagates.

        Returns:
            ``len(batch)`` if committed, else ``0`` (every message failed).
        """
        address = record.address
        db, inbox, store = self._conn()
        timeout = asyncio.timeout(self._run_timeout_s)
        try:
            try:
                async with timeout:
                    ctx = await self._new_context(record)
                    await run(ctx)
            except TimeoutError as exc:
                if timeout.expired():
                    raise TimeoutError(f"run exceeded run_timeout_s={self._run_timeout_s}") from exc
                raise  # the handler's own TimeoutError
            ctx.validate()  # everything buffered must be persistable
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise  # this run is being cancelled (tick cancelled or a sibling crashed)
            await self._fail(address, batch, exc)
            return 0
        except Exception as exc:
            await self._fail(address, batch, exc)
            return 0
        outbox, published = ctx.outbox, ctx.views
        try:
            async with transaction(db):
                for recipient in sorted({m.recipient for m in outbox}):
                    status = await store.get_status(recipient)
                    if status is None or status == "retired":
                        raise UnknownRecipient(recipient)  # rolls the commit back
                await store.set_state(address, ctx.state)
                for out in outbox:
                    await inbox.enqueue(out)
                for wake in ctx.scheduled:
                    await self._sched().add_once(address, wake, ctx.now)
                for view in published:
                    await self._view_store().put(address, view)
                for msg in batch:
                    await inbox.complete(msg.id)
        except UnknownRecipient as exc:
            await self._fail(address, batch, exc)
            return 0
        await self._emit_views(address, published)
        return len(batch)

    async def _new_context(self, record: AssistantRecord) -> WakeContext:
        """Build a run's context, awaiting the view-context builder first."""
        base_context = await self._view_context(record)
        return WakeContext(
            address=record.address,
            now=self._clock(),
            state=record.state,
            state_schema=record.state_schema,
            contracts=self._contracts,
            clock=self._clock,
            ui_registry=self._ui_registry,
            base_context=base_context,
        )

    async def _resolution_context(self, record: AssistantRecord) -> dict[str, Any]:
        """Binding context for emitting or rendering ``record``'s committed views."""
        return {**await self._view_context(record), "state": record.state}

    async def _emit_views(self, address: str, published: list[ViewSpec]) -> None:
        """Best-effort live emission after ``address``'s commit; never raises.

        Re-reads the committed record and views in a short transaction (so
        emission reflects exactly what was committed), then builds the context
        and emits outside any transaction, bounded by ``run_timeout_s``. Called
        with the address lock held, so one address's emissions never overlap.
        """
        if self._live is None:
            return
        try:
            async with asyncio.timeout(self._run_timeout_s):
                db, _, store = self._conn()
                async with transaction(db):
                    record = await store.get_decodable(address)
                    views = await self._view_store().list(address)
                if record is None or not views:
                    return
                context = await self._resolution_context(record)
                await self._live.emit(address, views, context, published)
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise  # a real cancellation; the commit already happened
            logger.warning("live view emission for {a} failed: {e!r}", a=address, e=exc)
        except Exception as exc:  # emission never fails a commit
            logger.warning(
                "live view emission for {a} failed: {e}",
                a=address,
                e=f"{type(exc).__name__}: {exc}",
            )

    async def render_view(self, address: str, name: str) -> ViewSnapshot:
        """Snapshot one view for a renderer that is (re)loading.

        With a bus, when the view has been emitted, this is the last-emitted
        resolution and its event ``seq``, so a renderer that subscribed
        first can apply exactly the events after it. Otherwise ``address``'s
        stored view ``name`` (or :func:`orqest.ui.view.fallback_view` when it
        has none) is resolved fresh against the committed state and the
        view-context builder, with ``seq`` 0; the next event for that view
        is then an init. Does not change the live-emission cache.

        Returns:
            The snapshot.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            ValueError: If no view is stored and ``name`` is not a valid view name.
        """
        db, _, store = self._conn()
        async with transaction(db):
            record = await self._active_record(store, address)
            spec = await self._view_store().get(address, name)
        cached = None if self._live is None else self._live.snapshot(address, name)
        if cached is not None:
            return cached
        if spec is None:
            spec = fallback_view(name)
        resolved = resolve_view(spec, self._ui_registry, await self._resolution_context(record))
        return ViewSnapshot(resolved=resolved, seq=0)

    async def list_views(self, address: str) -> list[str]:
        """Names of ``address``'s stored views, sorted.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
        """
        db, _, store = self._conn()
        async with transaction(db):
            await self._active_record(store, address)
            return [v.name for v in await self._view_store().list(address)]

    async def refresh_views(self, address: str) -> None:
        """Re-resolve ``address``'s views and emit what changed, as after a commit.

        For bindings fed by ``view_context`` data that changed outside any
        run. Takes the address lock (so it waits for an in-flight run) and
        emits best-effort like a commit does; without a bus it only checks
        the address.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
            RuntimeError: If called from inside this assistant's own run.
        """
        self._check_not_own_run(address, "refresh the views of")
        db, _, store = self._conn()
        async with self._lock_for(address):
            async with transaction(db):
                await self._active_record(store, address)
            await self._emit_views(address, [])

    async def _fail(self, address: str, batch: list[Message], exc: BaseException) -> None:
        """Record ``exc`` against every message of the batch (retry or dead-letter)."""
        db, inbox, _ = self._conn()
        error = f"{type(exc).__name__}: {exc}"
        now = self._clock()
        async with transaction(db):
            outcomes = [
                await inbox.fail(
                    msg.id,
                    error,
                    now,
                    backoff_base_s=self._backoff_base_s,
                    max_attempts=self._max_attempts,
                )
                for msg in batch
            ]
        for msg, outcome in zip(batch, outcomes, strict=True):
            if outcome == "dead":
                await self._emit_dead(address, msg.id, msg.type, error)

    async def _emit_dead(
        self, address: str, message_id: str, message_type: str, error: str
    ) -> None:
        if self._bus is not None:
            await self._bus.emit(
                AgentEvent(
                    event_type="assistant.message.dead",
                    agent_name=address,
                    data={"message_id": message_id, "type": message_type, "error": error},
                )
            )
