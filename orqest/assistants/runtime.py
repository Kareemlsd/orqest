"""The assistants runtime: registration, sending, and transactional ``tick()``."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from jsonschema import Draft202012Validator
from loguru import logger
from pydantic import BaseModel
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.usage import RunUsage, UsageLimits

from orqest._sqlite import truncate_wal
from orqest.assistants._db import _lock_for, open_db, transaction
from orqest.assistants.artifacts import (
    MAX_PROMPT_ARTIFACTS,
    ArtifactChange,
    ArtifactMeta,
    ArtifactStore,
    ArtifactViewCollision,
    UnknownArtifact,
)
from orqest.assistants.budget import BUDGET_EXHAUSTED, BudgetExceeded, UsageLedger, run_limits
from orqest.assistants.context import (
    CodeHandler,
    WakeContext,
    check_persistable_state,
    json_roundtrip,
)
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.inbox import Inbox
from orqest.assistants.live_views import SafeViewContext, ViewService, ViewSnapshot
from orqest.assistants.llm import (
    answering_model_name,
    build_runtime_tools,
    check_spec_contracts,
    has_read_grant,
    llm_blocker,
    recall_memories,
    remember_run,
    render_wake_prompt,
    usage_event_data,
)
from orqest.assistants.messages import Message
from orqest.assistants.schedule import Wake
from orqest.assistants.scheduler import Scheduler
from orqest.assistants.spec import AssistantSpec
from orqest.assistants.spend import SPEND_EXHAUSTED, SpendCap, SpendLedger, SpendSummary
from orqest.assistants.store import AssistantRecord, AssistantStatus, AssistantStore
from orqest.assistants.views import ARTIFACT_VIEW_PREFIX, ViewStore
from orqest.assistants.workers import log_crash, supervise
from orqest.memory.store import MemoryStore
from orqest.observability.events import AgentEvent
from orqest.sandbox._identifiers import check_identifier
from orqest.ui.registry import ComponentRegistry, default_registry
from orqest.ui.view import ViewSpec

if TYPE_CHECKING:
    import aiosqlite
    from pydantic_ai.models import Model

    from orqest.autonomy.factory import AgentFactory
    from orqest.compartments import Grant, Keeper
    from orqest.observability.events import EventBus


class UnknownRecipient(LookupError):
    """The addressed assistant does not exist or is retired."""


_MAX_MESSAGES_PER_TICK = 20
"""Messages one recipient may process per :meth:`AssistantRuntime.tick`."""

_CURRENT_RUN: ContextVar[tuple[AssistantRuntime, str] | None] = ContextVar(
    "orqest_assistant_run", default=None
)
"""``(runtime, address)`` of the run executing in the current task, if any."""


WAKE_CONTEXT_TIMEOUT_S = 5.0
"""Seconds a ``wake_context`` call may take before the wake runs without it."""

_CRASH_LOGGED = "_orqest_crash_logged"
"""Attribute marking an exception :meth:`AssistantRuntime._logged_and_bare` has logged."""


def _bare(exc: Exception) -> Exception:
    """``exc`` with no traceback or chain, ready to re-raise ``from None``.

    ``object.__setattr__``, because a frozen dataclass exception refuses plain assignment.
    """
    object.__setattr__(exc, "__context__", None)
    object.__setattr__(exc, "__cause__", None)
    return exc.with_traceback(None)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class AssistantRuntime:
    """Runs durable assistants over one SQLite database.

    Every processed message is either fully committed (state change, outgoing
    messages, scheduled wakes, published views, artifact changes and the message's
    completion in one transaction) or leaves no trace beyond a retry/failure record.
    The exception is a keeper's compartment tools: they act on the keeper's own file at
    once, so a run that fails afterwards keeps what they did. Use as an async context
    manager.

    Args:
        db_path: SQLite database file (created if missing).
        factory: Agent factory that spawns llm assistants; required by
            :meth:`create` and for llm assistants to run.
        contracts: Message contracts; defaults to an empty registry (accept all).
        memory: Optional episodic memory for llm assistants (best-effort).
        bus: Event bus for runtime events such as dead-lettered messages, and
            for live views, emitted best-effort after each commit (see
            :class:`orqest.assistants.live_views.ViewService`).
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
            :meth:`tick` explains how it bounds a whole tick.
        ui_registry: Components assistants' views may use; defaults to
            :func:`orqest.ui.registry.default_registry`.
        view_context: Async builder of the binding context views are
            validated against (see :class:`~orqest.assistants.live_views.ViewService`);
            defaults to ``{"state": record.state}``. A builder that raises,
            times out or returns a non-dict does not fail the run: a warning
            is logged and the default context is used. One exception: when
            ``run_timeout_s`` is not larger than ``view_context_timeout_s``, a
            hung builder is cut off by the run timeout itself and fails the
            run. A builder that calls a lifecycle method on the address it
            builds for gets ``RuntimeError`` (it would wait for itself).
        view_context_timeout_s: Budget for one ``view_context`` call, capped
            by ``run_timeout_s``; ``None`` leaves only that cap. On expiry the
            default context is used, as for a builder exception.
        default_views: View names every llm assistant shows: each one it has
            not published is a :func:`~orqest.ui.view.fallback_view` of its
            state (emitted, rendered and listed like a stored view; a stored
            view of the same name wins). Code assistants get no fallbacks.
        daily_token_budget: Daily tokens for llm assistants whose spec sets
            none; ``None`` is no limit. See :class:`~orqest.assistants.budget.UsageLedger`.
        budget_tz: IANA zone whose midnight starts a new budget day (also the
            spend cap's day).
        spend_cap: A daily cap on what all assistants spend together (see
            :class:`~orqest.assistants.spend.SpendCap`); ``None`` is no cap.
        keeper: An open compartments keeper (the application opens and closes it).
            Each wake of an llm assistant reads its grants, which decide its
            compartment tools and whether its sends and memories get a leak check.
            If they cannot be read, the wake fails and is retried.
        owner_senders: Senders whose messages count as the owner's when a
            compartment release is prepared. Empty: no wake can prepare one.

    Raises:
        ValueError: If ``run_timeout_s`` or ``view_context_timeout_s`` is
            not positive, ``daily_token_budget`` is below 1, ``budget_tz`` is
            unknown, or a ``default_views`` name is not a valid view name.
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
        default_views: tuple[str, ...] = (),
        model_for: Callable[[AssistantRecord, list[Message]], Model | None] | None = None,
        usage_limits: UsageLimits | None = UsageLimits(request_limit=20, tool_calls_limit=40),
        daily_token_budget: int | None = None,
        budget_tz: str = "UTC",
        spend_cap: SpendCap | None = None,
        keeper: Keeper | None = None,
        owner_senders: frozenset[str] = frozenset(),
        wake_context: Callable[[AssistantRecord, list[Message]], Awaitable[dict[str, Any] | None]]
        | None = None,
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
        self._model_for = model_for
        self._usage_limits = usage_limits
        self._budget = UsageLedger(daily_token_budget, budget_tz)
        self._spend = SpendLedger(spend_cap, budget_tz) if spend_cap is not None else None
        self._wake_context = wake_context
        self._keeper = keeper
        self._owner_senders = owner_senders
        self._max_attempts = max_attempts
        self._backoff_base_s = backoff_base_s
        self._run_timeout_s = run_timeout_s
        self._ui_registry = ui_registry if ui_registry is not None else default_registry()
        budgets = [t for t in (view_context_timeout_s, run_timeout_s) if t is not None]
        self._view_context = SafeViewContext(view_context, min(budgets) if budgets else None)
        self._view_svc = ViewService(
            self._ui_registry, self._view_context, bus, run_timeout_s, default_views
        )
        self._live = self._view_svc.live  # the last-emitted cache (inspected by tests)
        self._db: aiosqlite.Connection | None = None
        self._inbox: Inbox | None = None
        self._store: AssistantStore | None = None
        self._scheduler: Scheduler | None = None
        self._views: ViewStore | None = None
        self._artifacts: ArtifactStore | None = None
        self._purge_pending = False
        self._handlers: dict[str, CodeHandler] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._warned_blockers: set[tuple[str, ...]] = set()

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
        self._artifacts = ArtifactStore(self._db, self._views, self._ui_registry)
        try:
            async with transaction(self._db):
                dead = await self._inbox.fail_exhausted(self._max_attempts)
                await self._budget.load(self._db, self._clock())
                if self._spend is not None:
                    await self._spend.load(self._db, self._clock())
                await self._inbox.recover()
                for retired in await self._store.list(status="retired"):
                    await self._inbox.fail_pending(retired.address, "recipient retired")
        except BaseException:
            await self._close()
            raise
        for msg in dead:
            await self._emit_dead(msg.recipient, msg, msg.last_error or "")
        await truncate_wal(self._db)  # a purge a previous run left pending; one try
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the database. Handlers are unbound (re-register on every start)."""
        await self._close()

    async def _close(self) -> None:
        db, self._db, self._inbox, self._store = self._db, None, None, None
        self._scheduler, self._views, self._artifacts = None, None, None
        self._handlers.clear()
        self._locks.clear()
        self._view_svc.clear()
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

    async def create(self, address: str, spec: AssistantSpec) -> AssistantRecord:
        """Create an llm assistant from a spec.

        Inserts the record (state = ``spec.initial_state``), snapshots the spec
        version and installs the spec's wakes, all in one transaction, then
        emits ``assistant.lifecycle`` with ``action="create"``.

        Returns:
            The created record.

        Raises:
            RuntimeError: If the runtime has no agent factory.
            ValueError: If the address is invalid, taken or in ``owner_senders``, an
                ``allowed_contracts`` ref is not registered, or the allowed
                contracts cannot become distinct tools (name collision, name
                over 64 characters, non-object payload schema).
            StateValidationError: If ``spec.initial_state`` is not strict JSON
                (e.g. holds NaN).
        """
        if self._factory is None:
            raise RuntimeError("create() needs an AgentFactory; pass factory= to AssistantRuntime")
        check_identifier(address, kind="address")
        if address in self._owner_senders:
            raise ValueError(f"{address!r} is an owner sender: its messages would be the owner's")
        check_spec_contracts(spec, self._contracts)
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
        await self._emit_lifecycle(address, "create", spec.version)
        return record

    async def _active_record(self, store: AssistantStore, address: str) -> AssistantRecord:
        record = await store.get(address)
        if record is None or record.status == "retired":
            raise UnknownRecipient(address)
        return record

    async def _emit(self, event_type: str, address: str, data: dict[str, Any]) -> None:
        if self._bus is not None:
            await self._bus.emit(AgentEvent(event_type=event_type, agent_name=address, data=data))

    async def _emit_lifecycle(self, address: str, action: str, version: int) -> None:
        await self._emit("assistant.lifecycle", address, {"action": action, "version": version})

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
        dismissed: list[ArtifactChange] = []
        # The per-address lock makes the change wait for any in-flight run's commit.
        async with self._lock_for(address):
            # Artifacts freeze against the state they are retired with, resolved
            # outside the transaction because the view-context builder may be slow.
            context = await self._retiring_context(address) if status == "retired" else {}
            async with transaction(db):
                record = await self._active_record(store, address)
                if record.status == status:
                    return
                await store.set_status(address, status)
                if status == "retired":
                    await inbox.fail_pending(address, "recipient retired")
                    await self._sched().deactivate(address)
                    dismissed = await self._artifact_store().freeze_all(
                        address, self._clock(), context
                    )
        if status == "retired":
            self._view_svc.forget(address)
            await self._emit_artifacts(dismissed)
        await self._emit_lifecycle(address, action, record.version)

    async def _retiring_context(self, address: str) -> dict[str, Any]:
        """The context ``address``'s live artifacts freeze against; ``{}`` if it has none.

        Called with the address lock held, so the builder runs as the address's own run:
        a lifecycle call on it gets ``RuntimeError`` instead of waiting on that lock.
        """
        db, _, _ = self._conn()
        async with transaction(db):
            rows = await self._artifact_store().list(status={"active", "pinned"}, address=address)
        if all(row.frozen for row in rows):
            return {}
        token = _CURRENT_RUN.set((self, address))
        try:
            return await self._resolution_context(address)
        finally:
            _CURRENT_RUN.reset(token)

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
            check_spec_contracts(spec, self._contracts)
            # Migrate outside any transaction (it may be slow or async); the
            # address lock keeps runs and other lifecycle calls out meanwhile.
            old = json_roundtrip(record.state, "state")
            migrated = old if migrate is None else migrate(old)
            if inspect.isawaitable(migrated):
                migrated = await migrated
            new_state = check_persistable_state(migrated, spec.state_schema)
            async with transaction(db):
                await self._view_store().snapshot(address, record.version)
                await store.replace_spec(address, spec, new_state)
                await store.save_version(address, spec.version, spec, new_state)
                await self._sched().sync_spec_wakes(address, spec.schedule, self._clock())
            await self._emit_views(address, [])  # under the lock, outside the transaction
        await self._emit_lifecycle(address, "redesign", spec.version)
        return record.with_spec(spec, new_state)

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
                check_spec_contracts(spec, self._contracts)
                await self._view_store().snapshot(address, record.version)
                await self._view_store().restore(address, version)
                await store.replace_spec(address, spec, old_state)
                await store.save_version(address, new_version, spec, old_state)
                await self._sched().sync_spec_wakes(address, spec.schedule, self._clock())
            await self._emit_views(address, [])  # under the lock, outside the transaction
        await self._emit_lifecycle(address, "rollback", new_version)
        return record.with_spec(spec, old_state)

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

    async def is_owner_turn(
        self, message_id: str, owner_senders: frozenset[str] | None = None
    ) -> bool:
        """Whether ``message_id`` is the owner's turn in progress.

        What to wire into :class:`~orqest.compartments.Keeper`'s ``is_owner_turn``.
        True only for an existing message whose sender is in ``owner_senders`` (by
        default the constructor's) and that an assistant is processing right now, so
        neither a message already handled nor one still waiting counts.
        """
        if owner_senders is None:
            owner_senders = self._owner_senders
        db, inbox, _ = self._conn()
        async with transaction(db):
            message = await inbox.get(message_id)
        return (
            message is not None
            and message.status == "processing"
            and message.sender in owner_senders
        )

    def _sched(self) -> Scheduler:
        self._conn()
        assert self._scheduler is not None
        return self._scheduler

    def _view_store(self) -> ViewStore:
        self._conn()
        assert self._views is not None
        return self._views

    def _artifact_store(self) -> ArtifactStore:
        self._conn()
        assert self._artifacts is not None
        return self._artifacts

    def _status_lookup(self, address: str) -> Callable[[str], Awaitable[str | None]]:
        """A lookup of ``address``'s artifact statuses, for its runs' contexts."""

        async def status(artifact_id: str) -> str | None:
            db, _, _ = self._conn()
            async with transaction(db):
                meta = await self._artifact_store().get(address, artifact_id)
            if meta is None:
                return None
            return "kept" if meta.status == "pinned" and meta.frozen else meta.status

        return status

    async def list_artifacts(self, *, status: set[str] | None = None) -> list[ArtifactMeta]:
        """Artifacts of every assistant, newest-updated first.

        Args:
            status: Only artifacts with one of these statuses (``active``, ``pinned``,
                ``dismissed``, ``expired``); all when ``None``.
        """
        db, _, _ = self._conn()
        async with transaction(db):
            return await self._artifact_store().list(status=status)

    async def search_artifacts(self, query: str, *, limit: int = 20) -> list[ArtifactMeta]:
        """Artifacts of any status whose title and intent contain every word of ``query``.

        Matching ignores case and compatibility forms (NFKC); at most 20 words and 1000
        characters of the query count, ``limit`` is clamped to 1..100, and a query that
        isn't valid text finds nothing.
        """
        db, _, _ = self._conn()
        async with transaction(db):
            return await self._artifact_store().search(query, limit=limit)

    async def pin_artifact(self, address: str, artifact_id: str, pinned: bool) -> ArtifactMeta:
        """Pin ``address``'s artifact (it then never expires) or unpin it.

        Any artifact can be pinned, a dismissed or expired one keeping what it showed.
        Unpinning one that isn't pinned does nothing. Unpinning a pinned one returns a
        frozen one to ``dismissed`` and a live one to ``active``, with the deadline it
        had, so one whose time passed expires at the next poll.

        Raises:
            UnknownArtifact: If the assistant has no such artifact.
        """
        db, _, _ = self._conn()
        async with transaction(db):
            meta, changed = await self._artifact_store().set_pinned(
                address, artifact_id, pinned, self._clock()
            )
        if changed:
            await self._emit_artifacts([ArtifactChange(event_type="ui.artifact.pin", meta=meta)])
        return meta

    async def delete_artifact(self, address: str, artifact_id: str) -> None:
        """Remove ``address``'s artifact for real: row, search text, snapshot and view.

        For the owner (the application), not a model tool. The freed pages are zeroed
        and the write-ahead log truncated, so the text is gone from the file. Emits
        ``ui.artifact.delete``. Waits for an in-flight run of the assistant.

        The truncation waits only briefly. If another connection keeps the log in use,
        the call still succeeds, because the row is gone, but the text stays in the log:
        a warning names the artifact, and the truncation is retried on every poll
        (``tick()`` / ``run_forever``) until it succeeds, and once at the next open.

        A retired assistant's screens aren't emitted again: only ``ui.artifact.delete``.

        Raises:
            UnknownArtifact: If the assistant has no such artifact.
            RuntimeError: If called from inside this assistant's own run.
        """
        self._check_not_own_run(address, "delete an artifact of")
        db, _, store = self._conn()
        async with self._lock_for(address):
            async with transaction(db):
                meta = await self._artifact_store().get(address, artifact_id)
                if meta is None:
                    raise UnknownArtifact(artifact_id)
                await self._artifact_store().delete(address, artifact_id)
                status = await store.get_status(address)
            if not await self._truncate_wal():
                logger.warning(
                    "artifact {i!r} of {a!r} deleted; purge pending: its text stays in the"
                    " write-ahead log until a truncating checkpoint can run",
                    i=artifact_id,
                    a=address,
                )
            if status != "retired":
                await self._emit_views(address, [])
        await self._emit_artifacts([ArtifactChange(event_type="ui.artifact.delete", meta=meta)])

    async def _truncate_wal(self) -> bool:
        """Truncate the write-ahead log for a delete; whether it emptied.

        Notes whether a purge is still pending, and never runs inside another task's
        transaction on this connection.
        """
        db, _, _ = self._conn()
        async with _lock_for(db):
            done = await truncate_wal(db)
        self._purge_pending = not done
        return done

    async def artifact_action(
        self, address: str, artifact_id: str, action: str, value: dict[str, Any], *, sender: str
    ) -> str:
        """Send a user action on ``address``'s artifact to that assistant.

        Refuses an action the artifact doesn't list in ``allowed_actions`` and any action
        on a frozen artifact (dismissed, expired, or retired with it), so a stale tap
        never reaches the assistant. Otherwise sends it a ``ui.action`` message
        ``{artifact_id, action, value}``, so voice and touch reach the same place. An
        assistant whose address has registered contracts must list ``ui.action`` there.

        ``sender`` is taken as given and is not checked against ``owner_senders``: a
        voice or touch action counts as an owner turn only if the application passes a
        verified owner sender. Pass anything else and the assistant sees an ordinary
        message.

        Returns:
            The new message id.

        Raises:
            UnknownArtifact: If the assistant has no such artifact.
            ValueError: If the action isn't allowed or the artifact is frozen.
            TypeError: If ``value`` is not a dict.
            ContractViolation: If the assistant's contracts reject ``ui.action``.
            UnknownRecipient: If the assistant is retired.
        """
        if not isinstance(value, dict):
            raise TypeError(f"value must be a dict, got {type(value).__name__}")
        db, _, _ = self._conn()
        async with transaction(db):
            meta = await self._artifact_store().get(address, artifact_id)
        if meta is None:
            raise UnknownArtifact(artifact_id)
        if meta.frozen:
            raise ValueError(f"artifact {artifact_id!r} is no longer on screen ({meta.status})")
        if action not in meta.allowed_actions:
            raise ValueError(f"action {action!r} is not allowed on artifact {artifact_id!r}")
        payload = {"artifact_id": artifact_id, "action": action, "value": value}
        return await self.send(sender, address, "ui.action", payload)

    async def _expire_artifacts(self, now: datetime) -> None:
        """Freeze and expire due artifacts and emit each once; emission never raises."""
        db, _, store = self._conn()
        if self._purge_pending:
            await self._truncate_wal()
        # Read without a write transaction; the check is repeated inside the one below.
        due = await self._artifact_store().due(now)
        if not due:
            return
        contexts: dict[str, dict[str, Any]] = {}
        for address in dict.fromkeys(m.address for m in due):
            contexts[address] = await self._resolution_context(address)
        expired: list[ArtifactMeta] = []
        async with transaction(db):
            for m in due:
                done = await self._artifact_store().expire(
                    m.address, m.artifact_id, now, contexts[m.address]
                )
                if done is not None:
                    expired.append(done)
        for address in dict.fromkeys(m.address for m in expired):
            lock = self._lock_for(address)
            if not lock.locked():  # a busy address emits the removal with its own commit
                async with lock:
                    await self._emit_views(address, [])
        await self._emit_artifacts(
            [ArtifactChange(event_type="ui.artifact.expire", meta=m) for m in expired]
        )

    async def _resolution_context(self, address: str) -> dict[str, Any]:
        """The binding context an artifact of ``address`` is frozen against."""
        db, _, store = self._conn()
        async with transaction(db):
            record = await store.get_decodable(address)
        return {} if record is None else await self._view_svc.resolution_context(record)

    async def _emit_artifacts(self, changes: list[ArtifactChange]) -> None:
        """Emit ``ui.artifact.*`` events after a commit (best-effort; never raises).

        The whole batch is bounded by one ``run_timeout_s``; events not sent in time are
        dropped and counted in a warning. A cancellation that is not this task's own
        is a failed emission, not the end of the caller.
        """
        done = 0
        try:
            async with asyncio.timeout(self._run_timeout_s):
                for change in changes:
                    meta = change.meta
                    data = {
                        "artifact_id": meta.artifact_id,
                        "version": meta.version,
                        "status": meta.status,
                    }
                    try:
                        await self._emit(change.event_type, meta.address, data)
                    except asyncio.CancelledError as exc:
                        task = asyncio.current_task()
                        if task is None or task.cancelling():
                            raise
                        logger.warning(
                            "{t} for {a} not emitted: {e}",
                            t=change.event_type,
                            a=meta.address,
                            e=repr(exc),
                        )
                    except Exception as exc:
                        logger.warning(
                            "{t} for {a} not emitted: {e}",
                            t=change.event_type,
                            a=meta.address,
                            e=type(exc).__name__,
                        )
                    done += 1
        except TimeoutError:
            logger.warning(
                "{n} of {m} artifact events dropped: emission exceeded run_timeout_s",
                n=len(changes) - done,
                m=len(changes),
            )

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
        concurrently, and the tick returns when the slowest has finished. A
        code assistant's due messages run in FIFO order, claimed and committed
        one at a time, at most 20 per tick. An llm assistant claims its due
        batch (at most 20) and handles it in one model run committed as one
        unit. Each run is bounded by ``run_timeout_s``; with a bus set, live
        views are emitted after every commit, each emission bounded by
        another ``run_timeout_s``. Handler and model exceptions (including a
        timeout, or a ``CancelledError`` that is not a cancellation of the
        tick) are retried or dead-lettered (for every message of the batch)
        and never escape. A recipient whose record cannot be decoded is
        skipped (logged once); its messages wait.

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
        now = self._clock()
        runnable = await self._due_runnable(now)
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
        """Process messages until cancelled, one worker task per recipient.

        Unlike :meth:`tick`, a slow recipient never delays the others: each
        runnable recipient with due messages gets its own worker (one run, as
        in a tick), never two at once. The loop sleeps up to
        ``poll_interval_s`` only when no worker started or finished, or the
        finished ones completed nothing (see :func:`~orqest.assistants.workers.supervise`),
        so a backlog drains without delay. Cancelling it cancels and awaits
        every worker, then the ``CancelledError`` propagates; cancel it before
        leaving the runtime's ``async with``. It starts by returning every
        ``processing`` message to ``pending``, so restarting it in the same
        open runtime resumes what a cancelled or crashed loop left in flight;
        never run it alongside :meth:`tick` or a second ``run_forever``.

        Raises:
            BaseException: Fatal errors, as for :meth:`tick` (a handler's
                ``BaseException``, the runtime's own transaction errors, a
                worker cancelled while the loop is not), after every other
                worker is cancelled and awaited.
        """
        db, inbox, _ = self._conn()
        async with transaction(db):
            await inbox.recover()
        await supervise(
            self._due_runnable,
            self._run_recipient,
            self._clock,
            poll_interval_s,
            redact=self._keeper is not None,
        )

    async def _due_runnable(self, now: datetime) -> list[str]:
        """Fire due wakes, then list the runnable recipients that have due messages.

        A due llm recipient blocked (see :meth:`_llm_blocker`) is skipped and
        logged once per ``(address, reason)`` (per day for the budget).
        """
        db, inbox, store = self._conn()
        async with transaction(db):
            await self._sched().fire_due(now)  # wakes fired now are processed now
        await self._expire_artifacts(now)
        async with transaction(db):
            recipients = await inbox.pending_recipients(now)
            records = [await store.get_decodable(a) for a in recipients]
        for r in records:
            if r is not None and r.kind == "llm" and r.status == "active" and self._factory:
                if (exhausted := self._budget.exhausted_event(r, now)) is not None:
                    await self._emit("assistant.budget.exhausted", r.address, exhausted)
                reason = self._llm_blocker(r, now)
                # Actual spend only: waiting for a run in flight is not exhaustion.
                if reason == SPEND_EXHAUSTED and not self._spend_exhausted(r.address, now):
                    continue
                if reason == SPEND_EXHAUSTED and self._spend is not None:
                    if (spent := self._spend.exhausted_event(now)) is not None:
                        await self._emit("assistant.spend.exhausted", r.address, spent)
                # Its messages wait until it can run; say so once, not every poll.
                key = self._budget.warn_key(r.address, reason, now)
                if reason == SPEND_EXHAUSTED:
                    key = key + (self._budget.day(now),)
                if reason is not None and key not in self._warned_blockers:
                    self._warned_blockers.add(key)
                    logger.warning("assistant {a} not run: {r}", a=r.address, r=reason)
        return [r.address for r in records if r is not None and self._runnable(r, now)]

    def _lock_for(self, address: str) -> asyncio.Lock:
        lock = self._locks.get(address)
        if lock is None:
            lock = self._locks[address] = asyncio.Lock()
        return lock

    def _runnable(self, record: AssistantRecord | None, now: datetime) -> bool:
        """Whether ``record`` can run now: active, has a driver, llm not blocked or over budget."""
        if record is None or record.status != "active":
            return False
        if record.kind == "code":
            return record.address in self._handlers
        return self._factory is not None and self._llm_blocker(record, now) is None

    def _llm_blocker(self, record: AssistantRecord, now: datetime) -> str | None:
        """Why an llm record cannot run now (contracts, token budget, then spend cap)."""
        return (
            llm_blocker(record, self._contracts)
            or self._budget.blocker(record, now)
            or (self._spend.blocker(record.address, now) if self._spend is not None else None)
        )

    def spend_blocker(self, address: str, now: datetime | None = None) -> str | None:
        """:data:`~orqest.assistants.spend.SPEND_EXHAUSTED` if the day is used up for ``address``.

        The same rule as ``assistant.spend.exhausted``: ``spent + run_reserve``
        passes its limit (the cap, or outside ``priority`` the cap less the
        reserve). Amounts held for runs in flight are ignored, so an application
        can use it to refuse a direct model call or to say the budget is used
        without a passing run making that false; only the start of an llm run
        counts those holds. ``None`` without a ``spend_cap``. Synchronous;
        ``now`` defaults to the runtime's clock.
        """
        if self._spend is None:
            return None
        return SPEND_EXHAUSTED if self._spend_exhausted(address, now or self._clock()) else None

    def _spend_exhausted(self, address: str, now: datetime) -> bool:
        return self._spend is not None and self._spend.exhausted(address, now)

    async def charge(self, address: str, usage: RunUsage, model_name: str | None) -> float:
        """Charge a model call made outside an llm wake to ``address``.

        Adds the tokens to its daily token budget and the priced amount to the
        spend. Safe to call from inside a code handler (it runs outside the
        wake's transaction).

        Returns:
            The amount charged (``0.0`` without a ``spend_cap``).

        Raises:
            Exception: A failed write propagates, but the amount still counts in
                this process (the in-memory mirrors were updated first; a restart
                loses it). A code handler that lets it propagate is retried, and
                so charges again.
        """
        db, now = self._conn()[0], self._clock()
        amount, error = 0.0, None
        if self._spend is not None:
            try:
                amount = await self._spend.record(db, address, now, usage, model_name)
            except Exception as exc:
                error = exc
        try:
            await self._budget.record(db, address, now, usage)
        except Exception as exc:
            error = error or exc
        if error is not None:
            raise error
        return amount

    async def spend_today(self) -> SpendSummary | None:
        """Today's spend by address, or ``None`` without a ``spend_cap``."""
        return None if self._spend is None else self._spend.summary(self._clock())

    async def _claim(
        self, address: str, now: datetime, limit: int
    ) -> tuple[AssistantRecord, list[Message]] | None:
        """Re-check the recipient and claim up to ``limit`` due messages, or ``None``."""
        db, inbox, store = self._conn()
        async with transaction(db):
            record = await store.get_decodable(address)
            if not self._runnable(record, now):
                return None
            claimed = await inbox.claim(address, now, limit=limit)
        return (record, claimed) if claimed else None

    async def _run_recipient(self, address: str, now: datetime) -> int:
        token = _CURRENT_RUN.set((self, address))  # guards self-targeted lifecycle calls
        try:
            async with self._lock_for(address):
                if address in self._handlers:
                    work = self._run_code(address, now)
                else:
                    claim = await self._claim_llm(address, now)
                    if claim is None:
                        return 0
                    work = self._process_llm(*claim)
                try:
                    return await work
                except Exception as exc:
                    if self._keeper is None:
                        raise
                    # The frames between _execute and here name the batch and the record,
                    # which a logger with diagnose=True would print. So they go, after
                    # the log has the location if _execute did not log this.
                    if not getattr(exc, _CRASH_LOGGED, False):
                        log_crash(f"run of {address!r} failed", exc)
                    raise _bare(exc) from None
        finally:
            _CURRENT_RUN.reset(token)

    async def _claim_llm(
        self, address: str, now: datetime
    ) -> tuple[AssistantRecord, list[Message], frozenset[str], list[ViewSpec], float] | None:
        """Claim an llm recipient's batch plus snapshots of reachable addresses and its views.

        Poison isolation: while any due message has failed before, claim only
        the oldest one, so a message that always fails the run dies alone
        instead of burning its siblings' retries.
        """
        db, inbox, store = self._conn()
        held, claimed = 0.0, False
        try:
            async with transaction(db):
                record = await store.get_decodable(address)
                if record is None or record.kind != "llm" or not self._runnable(record, now):
                    return None
                if self._spend is not None:  # no await between the check and the hold
                    held = self._spend.reserve()
                retrying = await inbox.has_due_retry(address, now)
                limit = 1 if retrying else _MAX_MESSAGES_PER_TICK
                batch = await inbox.claim(address, now, limit=limit)
                if not batch:
                    return None
                known = frozenset(r.address for r in await store.list() if r.status != "retired")
                stored = await self._view_store().list(address)
            claimed = True
        finally:
            if not claimed and self._spend is not None:
                self._spend.release(held)  # nothing to run: give the hold back
        return record, batch, known, stored, held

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

    async def _wake_context_for(
        self, record: AssistantRecord, batch: list[Message]
    ) -> dict[str, Any] | None:
        """The app's context for this wake, or ``None`` (also on any failure)."""
        if self._wake_context is None:
            return None
        try:
            async with asyncio.timeout(WAKE_CONTEXT_TIMEOUT_S):
                value = await self._wake_context(record, batch)
            if value is None:
                return None
            if not isinstance(value, dict):
                raise TypeError("wake_context must return a dict or None")
            json.dumps(value)
            return value
        except Exception as exc:  # incl. TimeoutError; never let it stop the wake
            logger.warning(
                "wake_context for {a} failed: {e}", a=record.address, e=type(exc).__name__
            )
            return None

    async def _process_llm(
        self,
        record: AssistantRecord,
        batch: list[Message],
        known: frozenset[str],
        stored: list[ViewSpec],
        held: float = 0.0,
    ) -> int:
        """Run one model call over the whole batch and commit it as one unit.

        ``known`` is the claim-time snapshot of addresses that can receive
        messages; tools reject other targets, and the commit re-checks.
        ``stored`` is the claim-time snapshot of the assistant's views, which
        ``update_state`` checks a patch against. With
        a daily budget, the run's ``total_tokens_limit`` is what remains of
        it today (capped by the configured ``usage_limits``); a run stopped
        by that limit is charged at once and, if the charge was stored, raises
        :class:`~orqest.assistants.budget.BudgetExceeded`, which releases the
        batch instead of failing it (see :meth:`_fail`). An unstored charge
        cannot be relied on to hold the batch, so the attempt then counts.
        """
        factory, spec, address = self._factory, record.spec, record.address
        outputs: list[BaseModel] = []
        usage, names = RunUsage(), []  # usage accumulates in place, even if the run raises
        charged: list[bool] = []  # [stored?] once the run's usage was charged
        fallback_name = [spec.agent.model if spec is not None else None]  # until the agent exists
        grants: list[Grant] = []  # compartment grants as the run began

        async def charge() -> bool:
            """Charge the run's usage once; whether it was stored."""
            if not charged:
                try:
                    await self._record_spend(
                        address, usage, names[0] if names else fallback_name[0]
                    )
                    await self._record_usage(address, usage)
                    charged.append(True)
                except Exception as exc:
                    logger.warning("usage recording for {a} failed: {e!r}", a=address, e=exc)
                    charged.append(False)
            return charged[0]

        async def run(ctx: WakeContext) -> None:
            if factory is None or spec is None:  # excluded by _runnable; fail, never wedge
                raise RuntimeError(f"llm assistant {address!r} needs a factory and a spec")
            if self._keeper is not None:
                grants.extend(await self._keeper.grants_for(address))
            memories = await recall_memories(self._memory, address, batch)
            model = (self._model_for(record, batch) if self._model_for else None) or self._model
            agent = factory.spawn(spec.agent, model=model)
            fallback_name[0] = getattr(agent.model, "model_name", None) or fallback_name[0]
            if agent.tools or agent.toolsets:  # spec §8: no capability beyond contracts
                raise RuntimeError(f"factory gave {address!r} tools outside allowed_contracts")
            remaining = self._budget.remaining(record, ctx.now)
            limits, budget_limit = run_limits(self._usage_limits, remaining)
            tools = build_runtime_tools(
                ctx,
                record,
                self._contracts,
                batch,
                known_addresses=known,
                ui_registry=self._ui_registry,
                # pydantic-ai's own default limits apply when none are given
                request_limit=(limits or UsageLimits()).request_limit,
                keeper=self._keeper,
                grants=grants,
                owner_senders=self._owner_senders,
            )
            for tool in tools:
                agent.add_tool(tool)
            # A model may batch its calls with its output in one response. pydantic-ai's default
            # ("early") would answer those calls "not executed", and the work would be lost.
            agent.agent.end_strategy = "exhaustive"
            async with transaction(self._conn()[0]):
                shown = await self._artifact_store().list(
                    status={"active", "pinned"}, address=address, limit=MAX_PROMPT_ARTIFACTS
                )
            context = await self._wake_context_for(record, batch)
            prompt = render_wake_prompt(
                record,
                batch,
                memories,
                ctx.now,
                known_addresses=known,
                contracts=self._contracts,
                grants=grants,
                artifacts=shown,
                context=context,
            )
            try:
                result = await agent.agent.run(prompt, usage=usage, usage_limits=limits)
            except UsageLimitExceeded as exc:
                # Waiting for tomorrow helps only if today's budget was partly spent;
                # a run that outgrows a whole day's budget fails like any other.
                if (
                    budget_limit is not None
                    and usage.total_tokens > budget_limit
                    and budget_limit < (self._budget.budget_for(record) or 0)
                    and await charge()  # stored: the budget blocker will hold the batch
                ):
                    raise BudgetExceeded(
                        f"run used {usage.total_tokens} tokens; {budget_limit} were left"
                        " in today's budget"
                    ) from exc
                raise  # the configured request / tool-call / token limits
            outputs.append(result.output)
            names.append(answering_model_name(result, agent.model))

        try:
            completed = await self._execute(record, batch, run, stored)
        finally:  # failed and cancelled runs are charged too; a CancelledError propagates
            try:
                await charge()
            finally:
                if self._spend is not None:
                    self._spend.release(held)  # exactly once, after the charge
        if completed:
            leak_keeper = self._keeper if has_read_grant(grants) else None
            await remember_run(self._memory, address, batch, outputs[0], leak_keeper=leak_keeper)
            data = usage_event_data(address, len(batch), names[0], usage)
            await self._emit("assistant.run.completed", address, data)
        return completed

    async def _record_usage(self, address: str, usage: RunUsage) -> None:
        """Charge ``usage`` to ``address``'s budget day (runs inside its own run)."""
        await self._budget.record(self._conn()[0], address, self._clock(), usage)

    async def _record_spend(self, address: str, usage: RunUsage, model_name: str | None) -> None:
        """Charge ``usage`` to the spend cap's day; a failed write is logged, not raised.

        The in-memory mirror still holds the cap, and the run's attempt is
        decided by the token budget's charge alone.
        """
        if self._spend is None:
            return
        try:
            await self._spend.record(self._conn()[0], address, self._clock(), usage, model_name)
        except Exception as exc:
            logger.warning("spend recording for {a} failed: {e!r}", a=address, e=exc)

    async def _execute(
        self,
        record: AssistantRecord,
        batch: list[Message],
        run: Callable[[WakeContext], Awaitable[None]],
        stored_views: list[ViewSpec] | None = None,
    ) -> int:
        """Run ``run`` on a fresh context, then commit or fail the whole batch.

        The single validate → commit → fail path shared by code and llm
        assistants. The view-context builder and ``run`` execute outside any
        transaction (they may be slow), together bounded by ``run_timeout_s``.
        A ``CancelledError`` from ``run`` while this task is not being
        cancelled (e.g. a library's cancelled future) is an ordinary failure;
        a real cancellation propagates.

        A database failure while committing or recording a failure propagates (see
        :meth:`tick`). With a keeper it is logged as text and loses its traceback, because
        a run's frames hold tool arguments and state (see :meth:`_logged_and_bare`).

        Returns:
            ``len(batch)`` if committed, else ``0`` (every message failed).
        """
        address = record.address
        db, inbox, store = self._conn()
        timeout = asyncio.timeout(self._run_timeout_s)
        try:
            try:
                async with timeout:
                    ctx = await self._new_context(record, stored_views)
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
            await self._fail_bare(address, batch, exc)
            return 0
        except Exception as exc:
            await self._fail_bare(address, batch, exc)
            return 0
        outbox, published, shown = ctx.outbox, ctx.views, ctx.artifacts
        changes: list[ArtifactChange] = []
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
                changes = await self._artifact_store().apply(
                    address, shown, self._clock(), ctx._context()
                )
                for msg in batch:
                    await inbox.complete(msg.id)
        except (UnknownRecipient, ArtifactViewCollision) as exc:
            await self._fail_bare(address, batch, exc)
            return 0
        except Exception as exc:
            if self._keeper is None:
                raise
            raise self._logged_and_bare(f"commit for {address!r} failed", exc) from None
        await self._emit_views(address, published + [c.spec for c in changes if c.spec])
        await self._emit_artifacts(changes)
        return len(batch)

    async def _new_context(
        self, record: AssistantRecord, stored_views: list[ViewSpec] | None
    ) -> WakeContext:
        """Build a run's context, awaiting the view-context builder first."""
        base_context = await self._view_svc.base_context(record)
        return WakeContext(
            address=record.address,
            now=self._clock(),
            state=record.state,
            state_schema=record.state_schema,
            contracts=self._contracts,
            clock=self._clock,
            ui_registry=self._ui_registry,
            base_context=base_context,
            stored_views=stored_views,
            artifact_status=self._status_lookup(record.address),
        )

    async def _emit_views(self, address: str, published: list[ViewSpec]) -> None:
        """Emit ``address``'s views after a commit (best-effort; never raises).

        Called with the address lock held. Emission runs as ``address``'s own
        run, so a view-context builder that calls a lifecycle method on it
        gets ``RuntimeError`` instead of waiting on that lock.
        """
        if self._view_svc.live is None:
            return
        token = _CURRENT_RUN.set((self, address))
        try:
            db, _, store = self._conn()
            await self._view_svc.emit(db, store, self._view_store(), address, published)
        except Exception as exc:  # emission never fails a commit
            logger.warning("live view emission for {a} failed: {e!r}", a=address, e=exc)
        finally:
            _CURRENT_RUN.reset(token)

    async def render_view(self, address: str, name: str) -> ViewSnapshot:
        """Snapshot one view for a renderer that is (re)loading.

        The last-emitted resolution and its event ``seq`` (so a renderer that
        subscribed first can apply exactly the events after it), else a fresh
        resolution with ``seq`` 0; see
        :meth:`~orqest.assistants.live_views.ViewService.render`.

        A name with the artifact prefix gets a frozen artifact's snapshot or a live
        artifact's view, and never a fallback view of the raw state.

        Raises:
            UnknownRecipient: If the assistant is missing or retired, and the name is not
                that of a frozen artifact.
            UnknownArtifact: If the name has the artifact prefix and no such artifact can
                be shown (unknown, deleted, or its view or snapshot can't be decoded).
            ValueError: If no view is stored and ``name`` is not a valid view name.
        """
        db, _, store = self._conn()
        prefix = ARTIFACT_VIEW_PREFIX
        artifact_id = name.removeprefix(prefix) if name.startswith(prefix) else None
        async with transaction(db):
            frozen = (
                await self._artifact_store().snapshot(address, artifact_id)
                if artifact_id is not None
                else None
            )
            if frozen is None:
                record = await self._active_record(store, address)
                spec = await self._view_store().get(address, name)
        if frozen is not None:
            return ViewSnapshot(resolved=frozen, seq=0)
        if artifact_id is not None and spec is None:
            raise UnknownArtifact(artifact_id)
        return await self._view_svc.render(record, name, spec)

    async def list_views(self, address: str) -> list[str]:
        """Names of ``address``'s views (stored, plus default fallbacks for llm), sorted.

        Raises:
            UnknownRecipient: If the assistant is missing or retired.
        """
        db, _, store = self._conn()
        async with transaction(db):
            record = await self._active_record(store, address)
            stored = await self._view_store().list(address)
        return [v.name for v in self._view_svc.effective(stored, record.kind)]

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

    def _logged_and_bare(self, what: str, exc: Exception) -> Exception:
        """Log ``exc`` and return it with nothing behind it, ready to re-raise ``from None``.

        Only for a runtime with a keeper; its callers re-raise untouched without one, so
        a battery someone doesn't use changes nothing for them.

        A database failure while recording a run leaves the runtime through the
        application's own error handling, and a logger there with loguru's default
        ``diagnose=True`` would print the values on each traceback line: tool arguments,
        state. So its frames and chain, which hold the run's own failure, stop here. They
        go to the log as redacted text (see :func:`log_crash`).
        """
        log_crash(what, exc)
        object.__setattr__(exc, _CRASH_LOGGED, True)  # as in :func:`_bare`
        return _bare(exc)

    async def _fail_bare(self, address: str, batch: list[Message], exc: BaseException) -> None:
        """:meth:`_fail`, but a failure to record it leaves as in :meth:`_logged_and_bare`."""
        try:
            await self._fail(address, batch, exc)
        except Exception as fail_exc:
            if self._keeper is None:
                raise
            what = f"recording the failure of {address!r} failed"
            raise self._logged_and_bare(what, fail_exc) from None

    async def _fail(self, address: str, batch: list[Message], exc: BaseException) -> None:
        """Record ``exc`` against every message of the batch (retry or dead-letter).

        A :class:`~orqest.assistants.budget.BudgetExceeded` is not the
        messages' fault: the batch returns to ``pending`` without counting
        the attempt, and the budget blocker holds it until the next day.
        """
        db, inbox, _ = self._conn()
        if isinstance(exc, BudgetExceeded):
            logger.warning("assistant {a} run stopped: {e}", a=address, e=exc)
            async with transaction(db):
                for msg in batch:
                    await inbox.release(msg.id, note=f"held: {BUDGET_EXHAUSTED}")
            return
        error = f"{type(exc).__name__}: {exc}"
        now = self._clock()
        retry = {"backoff_base_s": self._backoff_base_s, "max_attempts": self._max_attempts}
        async with transaction(db):
            outcomes = [await inbox.fail(msg.id, error, now, **retry) for msg in batch]
        for msg, outcome in zip(batch, outcomes, strict=True):
            if outcome == "dead":
                await self._emit_dead(address, msg, error)

    async def _emit_dead(self, address: str, msg: Message, error: str) -> None:
        data = {"message_id": msg.id, "type": msg.type, "error": error}
        await self._emit("assistant.message.dead", address, data)
