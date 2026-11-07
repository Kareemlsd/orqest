"""Live view emission: ``ui.view.init`` / ``ui.view.delta`` and the escape-hatch signal.

After a commit, the runtime hands an address's stored views and their binding
context to :class:`LiveViews`, which resolves each view and pushes only what
changed since the last emission to the event bus.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import TYPE_CHECKING, Any

from loguru import logger

from orqest.observability.events import AgentEvent
from orqest.ui.events import ui_delta_event_type, ui_init_event_type
from orqest.ui.view import ResolvedView, ViewNode, ViewSpec, diff_view, resolve_view

if TYPE_CHECKING:
    from orqest.assistants.store import AssistantRecord
    from orqest.observability.events import EventBus
    from orqest.ui.registry import ComponentRegistry

ESCAPE_HATCH_EVENT = "ui.view.escape_hatch"
_ESCAPE_HATCH_TYPE = "sandboxed_html"


class SafeViewContext:
    """A view-context builder that never fails the caller.

    Awaits ``builder`` with a deep copy of the record (so it cannot alter the
    caller's inputs). An exception or a non-dict result is logged once per
    failure streak per address and replaced by ``{"state": record.state}``.

    Args:
        builder: The user's async builder; ``None`` means the default context.
    """

    def __init__(
        self, builder: Callable[[AssistantRecord], Awaitable[dict[str, Any]]] | None
    ) -> None:
        self._builder = builder
        self._failing: set[str] = set()

    async def __call__(self, record: AssistantRecord) -> dict[str, Any]:
        """Return ``record``'s binding context (the default one on builder failure)."""
        if self._builder is None:
            return {"state": record.state}
        address = record.address
        try:
            context = await self._builder(record.model_copy(deep=True))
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


def _walk(node: ViewNode) -> Iterator[ViewNode]:
    yield node
    for child in node.children:
        yield from _walk(child)


class LiveViews:
    """Emits view changes to a bus, remembering what each renderer last saw.

    The last-emitted cache lives in memory, keyed ``(address, view_name)``, so
    the first emission after a restart is always a full ``ui.view.init``.
    Emission is best-effort: a failed ``bus.emit`` is logged and drops the
    view's cache entry, so the next emission re-initialises that view.

    Args:
        bus: Where events go.
        registry: Components views are resolved against.
    """

    def __init__(self, bus: EventBus, registry: ComponentRegistry) -> None:
        self._bus = bus
        self._registry = registry
        self._last: dict[tuple[str, str], ResolvedView] = {}
        self._escaped: set[tuple[str, str, str]] = set()

    def cached(self, address: str) -> list[str]:
        """Names of ``address``'s views in the last-emitted cache, sorted."""
        return sorted(name for a, name in self._last if a == address)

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

        Per view: no cache entry or a non-diffable change emits ``ui.view.init``
        with the full tree; otherwise all deltas go in one ``ui.view.delta``;
        no change emits nothing. Never raises for a failed ``bus.emit``.

        Args:
            address: The assistant whose views these are.
            views: Its stored views after the commit.
            context: Binding context to resolve them against.
            published: Views stored by this commit (escape-hatch candidates).
        """
        for spec in views:
            await self._emit_view(address, spec, context)
        for spec in published:
            for node in _walk(spec.root):
                if node.component_type == _ESCAPE_HATCH_TYPE:
                    await self._emit_escape_hatch(address, spec.name, node.id)

    async def _emit_view(self, address: str, spec: ViewSpec, context: dict[str, Any]) -> None:
        key = (address, spec.name)
        resolved = resolve_view(spec, self._registry, context)
        previous = self._last.get(key)
        deltas = None if previous is None else diff_view(previous, resolved)
        if deltas == []:
            self._last[key] = resolved
            return
        data: dict[str, Any] = {"address": address, "view": spec.name, "version": spec.version}
        if deltas is None:
            event_type, data["tree"] = ui_init_event_type("view"), resolved.tree
        else:
            event_type = ui_delta_event_type("view")
            data["deltas"] = [d.model_dump(mode="json") for d in deltas]
        if await self._send(event_type, address, data):
            self._last[key] = resolved
        else:
            self._last.pop(key, None)  # the renderer may have missed it: re-init next time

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
