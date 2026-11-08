"""Live view emission: ``ui.view.init`` / ``ui.view.delta`` and the escape-hatch signal.

After a commit, the runtime asks :class:`ViewService` to emit the address's
views: it re-reads the committed record and views, builds their binding
context and hands them to :class:`LiveViews`, which resolves each view and
pushes only what changed since the last emission to the event bus.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from loguru import logger
from pydantic import BaseModel

from orqest.assistants._db import transaction
from orqest.observability.events import AgentEvent
from orqest.ui.events import ui_delta_event_type, ui_init_event_type, ui_remove_event_type
from orqest.ui.view import (
    ResolvedView,
    ViewSpec,
    diff_view,
    fallback_view,
    iter_nodes,
    resolve_view,
)

if TYPE_CHECKING:
    import aiosqlite

    from orqest.assistants.store import AssistantRecord, AssistantStore
    from orqest.assistants.views import ViewStore
    from orqest.observability.events import EventBus
    from orqest.ui.registry import ComponentRegistry

ESCAPE_HATCH_EVENT = "ui.view.escape_hatch"
_ESCAPE_HATCH_TYPE = "sandboxed_html"


class ViewSnapshot(BaseModel):
    """A view as a renderer should show it, with the event sequence it reflects.

    Attributes:
        resolved: The resolved view.
        seq: The ``seq`` of the last ``ui.view.init`` / ``ui.view.delta``
            event this resolution includes; ``0`` when it was not emitted
            (the next event for the view is then an init).
    """

    resolved: ResolvedView
    seq: int


class SafeViewContext:
    """A view-context builder that never fails the caller.

    Awaits ``builder`` with a deep copy of the record (so it cannot alter the
    caller's inputs), bounded by :attr:`timeout_s`. An exception, a timeout or
    a non-dict result is logged once per failure streak per address and
    replaced by ``{"state": record.state}``.

    Args:
        builder: The user's async builder; ``None`` means the default context.
        timeout_s: Budget for one builder call, or ``None`` for no limit.
    """

    def __init__(
        self,
        builder: Callable[[AssistantRecord], Awaitable[dict[str, Any]]] | None,
        timeout_s: float | None = None,
    ) -> None:
        self._builder = builder
        self.timeout_s = timeout_s
        self._failing: set[str] = set()

    async def __call__(self, record: AssistantRecord) -> dict[str, Any]:
        """Return ``record``'s binding context (the default one on builder failure)."""
        if self._builder is None:
            return {"state": record.state}
        address = record.address
        budget = asyncio.timeout(self.timeout_s)
        try:
            try:
                async with budget:
                    context = await self._builder(record.model_copy(deep=True))
            except TimeoutError as exc:
                if budget.expired():
                    raise TimeoutError(f"view_context exceeded {self.timeout_s}s") from exc
                raise
            if not isinstance(context, dict):
                raise TypeError(f"view_context must return a dict, got {type(context).__name__}")
        except Exception as exc:
            if address not in self._failing:
                self._failing.add(address)
                logger.warning(
                    "view_context failed for {a}; using the default context: {e}",
                    a=address,
                    e=f"{type(exc).__name__}: {exc}",
                )
            return {"state": record.state}
        self._failing.discard(address)
        return context


class LiveViews:
    """Emits view changes to a bus, remembering what each renderer last saw.

    The last-emitted cache lives in memory, keyed ``(address, view_name)``, so
    the first emission after a restart is always a full ``ui.view.init``.
    Each entry holds the emitted spec, its resolution and the event's ``seq``;
    a stored spec that differs from the cached one (reordered children, new
    hints) re-inits. Emission is best-effort: a failed ``bus.emit`` is logged
    and drops the view's cache entry, so the next emission re-initialises
    that view.

    Every event carries ``seq``: a counter per ``(address, view)`` that grows
    by one per event attempted and never goes back within the process (it
    survives :meth:`forget` and :meth:`clear`). An init starts a new base; a
    renderer applies a delta only when its ``seq`` is the last seen plus one.

    Args:
        bus: Where events go.
        registry: Components views are resolved against.
    """

    def __init__(self, bus: EventBus, registry: ComponentRegistry) -> None:
        self._bus = bus
        self._registry = registry
        self._last: dict[tuple[str, str], tuple[ViewSpec, ResolvedView, int]] = {}
        self._seq: dict[tuple[str, str], int] = {}
        self._escaped: set[tuple[str, str, str]] = set()

    def cached(self, address: str) -> list[str]:
        """Names of ``address``'s views in the last-emitted cache, sorted."""
        return sorted(name for a, name in self._last if a == address)

    def snapshot(self, address: str, name: str) -> ViewSnapshot | None:
        """The last-emitted resolution of a view and its ``seq`` (a copy), or ``None``."""
        entry = self._last.get((address, name))
        if entry is None:
            return None
        return ViewSnapshot(resolved=entry[1].model_copy(deep=True), seq=entry[2])

    def forget(self, address: str) -> None:
        """Drop ``address``'s cache entries (e.g. when it is retired)."""
        for key in [k for k in self._last if k[0] == address]:
            del self._last[key]

    def clear(self) -> None:
        """Drop the whole last-emitted cache (the escape-hatch record is kept)."""
        self._last.clear()

    async def emit(
        self,
        address: str,
        views: list[ViewSpec],
        context: dict[str, Any],
        published: list[ViewSpec],
    ) -> None:
        """Emit what changed in ``views``, then escape-hatch signals for ``published``.

        Per view: no cache entry, a spec different from the cached one, or a
        non-diffable change emits ``ui.view.init`` with the full tree;
        a cached view no longer in ``views`` emits ``ui.view.remove`` and
        leaves the cache; otherwise all deltas go in one ``ui.view.delta``; no change emits
        nothing. Each event carries the view's next ``seq``. Never raises for
        a failed ``bus.emit``.

        Args:
            address: The assistant whose views these are.
            views: Its stored views after the commit.
            context: Binding context to resolve them against.
            published: Views stored by this commit (escape-hatch candidates).
        """
        keep = {v.name for v in views}
        for name in [n for n in self.cached(address) if n not in keep]:
            await self._emit_remove(address, name)
        for spec in views:
            await self._emit_view(address, spec, context)
        for spec in published:
            for node in iter_nodes(spec.root):
                if node.component_type == _ESCAPE_HATCH_TYPE:
                    await self._emit_escape_hatch(address, spec.name, node.id)

    async def _emit_view(self, address: str, spec: ViewSpec, context: dict[str, Any]) -> None:
        key = (address, spec.name)
        resolved = resolve_view(spec, self._registry, context)
        previous = self._last.get(key)
        # diff_view ignores children order and metadata (hints), and versions
        # often stay at 1: a changed spec always re-inits.
        if previous is None or previous[0] != spec:
            deltas = None
        else:
            deltas = diff_view(previous[1], resolved)
            if deltas == []:
                self._last[key] = (spec, resolved, previous[2])
                return
        seq = self._seq[key] = self._seq.get(key, 0) + 1
        data: dict[str, Any] = {
            "address": address,
            "view": spec.name,
            "version": spec.version,
            "seq": seq,
        }
        if deltas is None:
            event_type, data["tree"] = ui_init_event_type("view"), copy.deepcopy(resolved.tree)
        else:  # model_dump builds fresh structures; subscribers cannot reach the cache
            event_type = ui_delta_event_type("view")
            data["deltas"] = [d.model_dump(mode="json") for d in deltas]
        try:
            sent = await self._send(event_type, address, data)
        except BaseException:
            self._last.pop(key, None)  # e.g. cancelled mid-send: re-init next time
            raise
        if sent:
            self._last[key] = (spec, resolved, seq)
        else:
            self._last.pop(key, None)  # the renderer may have missed it: re-init next time

    async def _emit_remove(self, address: str, name: str) -> None:
        key = (address, name)
        self._last.pop(key, None)  # gone either way; a republish must re-init
        seq = self._seq[key] = self._seq.get(key, 0) + 1
        data = {"address": address, "view": name, "seq": seq}
        await self._send(ui_remove_event_type("view"), address, data)

    async def _emit_escape_hatch(self, address: str, view: str, node_id: str) -> None:
        key = (address, view, node_id)
        if key in self._escaped:
            return
        data = {"address": address, "view": view, "node_id": node_id}
        if await self._send(ESCAPE_HATCH_EVENT, address, data):
            self._escaped.add(key)

    async def _send(self, event_type: str, address: str, data: dict[str, Any]) -> bool:
        try:
            await self._bus.emit(AgentEvent(event_type=event_type, agent_name=address, data=data))
        except Exception as exc:  # emission never fails a commit
            logger.warning(
                "emitting {t} for {a}/{v} failed: {e}",
                t=event_type,
                a=address,
                v=data["view"],
                e=exc,
            )
            return False
        return True


class ViewService:
    """The runtime's view plumbing: binding contexts, live emission and snapshots.

    Takes no locks and never writes: the runtime holds the address lock around
    :meth:`emit` (so one address's emissions never overlap) and checks the
    address's status before :meth:`render`. Emission only opens a short read
    transaction.

    Binding contexts come from ``view_context`` (see :class:`SafeViewContext`):
    it is awaited once per run (outside any transaction, within the run's
    ``run_timeout_s``) with a copy of the record, its ``"state"`` key
    replaced by the run's working state when a view is published, and by the
    committed state when views are emitted or rendered (it is then awaited
    again, with the committed record).

    Args:
        registry: Components views are resolved against.
        view_context: The failure-proof view-context builder.
        bus: Where live events go; ``None`` disables emission.
        run_timeout_s: Bound on one emission (database reads, the builder and
            ``bus.emit``), or ``None`` for no limit.
        default_views: View names every llm assistant shows even when it has
            not published them; each gets :func:`orqest.ui.view.fallback_view`
            until a stored view of that name replaces it. Code assistants get
            none (a fallback would expose a service's raw state).

    Raises:
        ValueError: If a ``default_views`` name is not a valid view name.
    """

    def __init__(
        self,
        registry: ComponentRegistry,
        view_context: SafeViewContext,
        bus: EventBus | None,
        run_timeout_s: float | None,
        default_views: tuple[str, ...] = (),
    ) -> None:
        for name in default_views:
            try:
                fallback_view(name)
            except ValueError as exc:
                raise ValueError(f"invalid default_views name {name!r}") from exc
        self._default_views = tuple(dict.fromkeys(default_views))
        self._registry = registry
        self._view_context = view_context
        self._run_timeout_s = run_timeout_s
        self.live = None if bus is None else LiveViews(bus, registry)

    def effective(self, stored: list[ViewSpec], kind: str) -> list[ViewSpec]:
        """Stored views, plus (llm assistants only) a fallback per default name not stored.

        Sorted by name. ``kind`` is the assistant's record kind.
        """
        by_name = {v.name: v for v in stored}
        for name in self._default_views if kind == "llm" else ():
            if name not in by_name:
                by_name[name] = fallback_view(name)
        return [by_name[n] for n in sorted(by_name)]

    async def base_context(self, record: AssistantRecord) -> dict[str, Any]:
        """Binding context for a run of ``record`` (before its state is swapped in)."""
        return await self._view_context(record)

    async def resolution_context(self, record: AssistantRecord) -> dict[str, Any]:
        """Binding context for emitting or rendering ``record``'s committed views."""
        return {**await self._view_context(record), "state": record.state}

    async def emit(
        self,
        db: aiosqlite.Connection,
        store: AssistantStore,
        view_store: ViewStore,
        address: str,
        published: list[ViewSpec],
    ) -> None:
        """Best-effort live emission after ``address``'s commit; never raises.

        Re-reads the committed record and views in a short transaction (so
        emission reflects exactly what was committed), then builds the context
        and emits outside any transaction, bounded by ``run_timeout_s``. Without
        a bus it does nothing. A real cancellation propagates.
        """
        if self.live is None:
            return
        try:
            async with asyncio.timeout(self._run_timeout_s):
                async with transaction(db):
                    record = await store.get_decodable(address)
                    stored = await view_store.list(address)
                if record is None:
                    return
                views = self.effective(stored, record.kind)
                if not views and not self.live.cached(address):
                    return
                context = await self.resolution_context(record) if views else {}
                await self.live.emit(address, views, context, published)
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

    async def render(
        self, record: AssistantRecord, name: str, spec: ViewSpec | None
    ) -> ViewSnapshot:
        """Snapshot view ``name`` of ``record``, whose stored spec is ``spec``.

        The last-emitted resolution and its ``seq`` when the view has been
        emitted; otherwise ``spec`` (or :func:`orqest.ui.view.fallback_view`
        when ``None``) resolved fresh against the committed state, with ``seq``
        0. Does not change the live-emission cache.

        Raises:
            ValueError: If ``spec`` is ``None`` and ``name`` is not a valid view name.
        """
        cached = None if self.live is None else self.live.snapshot(record.address, name)
        if cached is not None:
            return cached
        if spec is None:
            spec = fallback_view(name)
        resolved = resolve_view(spec, self._registry, await self.resolution_context(record))
        return ViewSnapshot(resolved=resolved, seq=0)

    def forget(self, address: str) -> None:
        """Drop ``address``'s last-emitted cache entries (e.g. when it is retired)."""
        if self.live is not None:
            self.live.forget(address)

    def clear(self) -> None:
        """Drop the whole last-emitted cache; renderers re-initialise from the next emission."""
        if self.live is not None:
            self.live.clear()
