"""Per-message working context handed to assistant handlers."""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from itertools import islice
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from pydantic_core import PydanticSerializationError

from orqest.assistants.artifacts import (
    ARTIFACT_VIEW_PREFIX,
    MAX_EXPIRY_S,
    ArtifactShow,
    check_artifact_id,
    checked_fields,
    view_name_for,
)
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.messages import Message
from orqest.assistants.schedule import Wake
from orqest.assistants.views import ViewValidationError
from orqest.sandbox._identifiers import check_identifier
from orqest.ui.registry import ComponentRegistry, default_registry
from orqest.ui.view import (
    ViewNode,
    ViewSpec,
    iter_nodes,
    node_problems,
    unresolved_bindings,
    validate_view,
)


class StateValidationError(ValueError):
    """Assistant state does not satisfy the assistant's state schema."""


def merge_patch(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Apply an RFC 7386 JSON merge patch and return the result.

    ``None`` deletes a key, nested dicts merge recursively, and any other value
    replaces. Neither argument is mutated.

    Args:
        target: The document to patch.
        patch: The merge patch.

    Returns:
        A new dict with the patch applied.
    """
    result = copy.deepcopy(target)
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict):
            existing = result.get(key)
            result[key] = merge_patch(existing if isinstance(existing, dict) else {}, value)
        else:
            result[key] = copy.deepcopy(value)
    return result


MAX_STATE_ERRORS = 3
"""Schema violations reported per :class:`StateValidationError`."""

MAX_STATE_ERROR_CHARS = 300
"""Longest single violation message kept (instances are embedded by jsonschema)."""


def validate_state(state: dict[str, Any], schema: dict[str, Any] | None) -> None:
    """Validate ``state`` against ``schema`` (no-op when ``schema`` is ``None``).

    Raises:
        StateValidationError: If the state violates the schema.
    """
    if schema is None:
        return
    errors = list(islice(Draft202012Validator(schema).iter_errors(state), MAX_STATE_ERRORS))
    if errors:
        raise StateValidationError("; ".join(_located(e) for e in errors))


def _located(error: Any) -> str:
    """``error``'s message prefixed with its dot path into the state (view-binding syntax)."""
    path = ".".join(["state", *(str(part) for part in error.absolute_path)])
    message = error.message
    if len(message) > MAX_STATE_ERROR_CHARS:
        message = message[: MAX_STATE_ERROR_CHARS - 1] + "…"
    return f"at {path}: {message}"


def json_roundtrip(value: Any, what: str, *, strict: bool = False) -> Any:
    """Return ``value`` as it will read back after JSON persistence (a deep copy).

    Args:
        value: The value to round-trip.
        what: Name used in the error message.
        strict: Also reject NaN and infinities (not valid JSON).

    Raises:
        TypeError: If ``value`` is not JSON-serialisable.
    """
    try:
        return json.loads(json.dumps(value, allow_nan=not strict))
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{what} is not JSON-serialisable: {exc}") from exc


def check_persistable_state(state: Any, schema: dict[str, Any] | None) -> dict[str, Any]:
    """Check that ``state`` can be persisted and reloaded; return its JSON form.

    State must be strict JSON: NaN and infinities are rejected, so views
    bound to it (and the events they emit) stay strict JSON too.

    Raises:
        StateValidationError: If ``state`` is not a dict, is not strict
            JSON (unserialisable values, NaN, infinities), or violates ``schema``.
    """
    if not isinstance(state, dict):
        raise StateValidationError(f"state must be a dict, got {type(state).__name__}")
    try:
        loaded = json_roundtrip(state, "state", strict=True)
    except TypeError as exc:
        raise StateValidationError(str(exc)) from exc
    validate_state(loaded, schema)
    return loaded


class WakeContext:
    """What a handler sees while processing one message.

    Sends, state changes, scheduled wakes and published views are buffered
    here; the runtime commits them together with the message completion in one
    transaction, or discards them all if the handler raises.

    Attributes:
        address: The assistant being run.
        now: The time this context was created (tz-aware).
        state: Working copy of the assistant's state.

    Args:
        address: The assistant being run.
        now: Current time (tz-aware).
        state: Persisted state; the context works on a deep copy.
        state_schema: JSON Schema for the state, or ``None`` to accept any dict.
        contracts: Registry used to validate outgoing messages.
        clock: Timestamp source for outgoing messages; defaults to ``now``.
        ui_registry: Components views may use; defaults to
            :func:`orqest.ui.registry.default_registry`.
        base_context: Binding context views are validated against (with
            ``"state"`` replaced by the working state); defaults to empty.
        stored_views: The assistant's views as stored before this wake. Only
            the LLM ``update_state`` tool reads them (to report views a
            patch breaks); the runtime passes them for llm assistants.
        artifact_status: Async lookup of the status of this assistant's artifact
            ``id`` (or ``None`` if it has none), which the LLM artifact tools use to
            refuse early. The commit checks again.
    """

    def __init__(
        self,
        *,
        address: str,
        now: datetime,
        state: dict[str, Any],
        state_schema: dict[str, Any] | None,
        contracts: ContractRegistry,
        clock: Callable[[], datetime] | None = None,
        ui_registry: ComponentRegistry | None = None,
        base_context: dict[str, Any] | None = None,
        stored_views: list[ViewSpec] | None = None,
        artifact_status: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self.address = address
        self.now = now
        self.state = copy.deepcopy(state)
        self._state_schema = state_schema
        self._contracts = contracts
        self._clock = clock or (lambda: now)
        self._outbox: list[Message] = []
        self._scheduled: list[Wake] = []
        self._ui_registry = ui_registry
        self._base_context = base_context if base_context is not None else {}
        self._views: dict[str, ViewSpec] = {}
        self._stored_views = {v.name: v for v in stored_views or []}
        self._artifacts: dict[str, ArtifactShow | None] = {}
        self._artifact_status = artifact_status

    @property
    def outbox(self) -> list[Message]:
        """Buffered outgoing messages (a copy)."""
        return list(self._outbox)

    @property
    def scheduled(self) -> list[Wake]:
        """Buffered one-shot wakes (a copy)."""
        return list(self._scheduled)

    @property
    def views(self) -> list[ViewSpec]:
        """Buffered views, one per name, in first-publish order (deep copies)."""
        return [v.model_copy(deep=True) for v in self._views.values()]

    @property
    def artifacts(self) -> dict[str, ArtifactShow | None]:
        """Buffered artifact changes by id: a show, or ``None`` for a dismissal (a copy)."""
        return {k: v.model_copy(deep=True) if v else None for k, v in self._artifacts.items()}

    def send(
        self,
        recipient: str,
        message_type: str,
        payload: dict[str, Any],
        *,
        reply_to: str | None = None,
    ) -> str:
        """Buffer a message to ``recipient`` and return its id.

        The payload is JSON round-tripped, so the buffered copy is exactly
        what will be persisted.

        Raises:
            ValueError: If ``recipient`` is not a valid address.
            TypeError: If ``payload`` is not JSON-serialisable.
            ContractViolation: If the recipient's contracts reject the message.
        """
        check_identifier(recipient, kind="address")
        payload = json_roundtrip(payload, "payload")
        self._contracts.validate(recipient, message_type, payload)
        ts = self._clock()
        msg = Message(
            sender=self.address,
            recipient=recipient,
            type=message_type,
            payload=payload,
            reply_to=reply_to,
            available_at=ts,
            created_at=ts,
        )
        self._outbox.append(msg)
        return msg.id

    def reply(self, message: Message, message_type: str, payload: dict[str, Any]) -> str:
        """Buffer a reply to ``message``'s sender; return the new message id."""
        return self.send(message.sender, message_type, payload, reply_to=message.id)

    def update_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Merge-patch the working state and validate it against the schema.

        Returns:
            The new working state.

        Raises:
            StateValidationError: If the patch is not a dict or the patched
                state is not a JSON-serialisable dict satisfying the schema;
                the working copy is left unchanged.
        """
        if not isinstance(patch, dict):
            raise StateValidationError(f"patch must be a dict, got {type(patch).__name__}")
        if not isinstance(self.state, dict):
            raise StateValidationError(f"state must be a dict, got {type(self.state).__name__}")
        self.state = check_persistable_state(merge_patch(self.state, patch), self._state_schema)
        return self.state

    def schedule_once(self, at: datetime, reason: str) -> None:
        """Buffer a one-shot wake at ``at`` (tz-aware)."""
        self._scheduled.append(Wake(kind="once", at=at, reason=reason))

    def publish_view(self, spec: ViewSpec) -> list[str]:
        """Validate ``spec`` and buffer it, replacing any view of the same name.

        The view is JSON round-tripped first, so the buffered copy is exactly
        what will be persisted and later handler mutations cannot change it.
        It is validated against the base context with ``"state"`` set to the
        working state. Bindings that do not resolve are not problems (they
        render as placeholders); they are returned as warnings.

        Returns:
            One warning per binding that does not resolve in that context
            (empty when all resolve).

        Raises:
            TypeError: If ``spec`` is not a ``ViewSpec`` or is not
                JSON-serialisable.
            ViewValidationError: If the view has structural problems.
        """
        if not isinstance(spec, ViewSpec):
            raise TypeError(f"spec must be a ViewSpec, got {type(spec).__name__}")
        try:
            spec = ViewSpec.model_validate_json(spec.model_dump_json())
        except PydanticSerializationError as exc:
            raise TypeError(f"view {spec.name!r} is not JSON-serialisable: {exc}") from exc
        if spec.name.startswith(ARTIFACT_VIEW_PREFIX):
            raise ViewValidationError(
                spec.name,
                [f"names starting with {ARTIFACT_VIEW_PREFIX!r} are reserved for artifacts"],
            )
        warnings = self._check_view(spec)
        self._views[spec.name] = spec
        return warnings

    def _check_view(self, spec: ViewSpec) -> list[str]:
        """Validate ``spec`` against the working state; return its unresolved-binding warnings."""
        if self._ui_registry is None:
            self._ui_registry = default_registry()
        context = self._context()
        problems = validate_view(spec, self._ui_registry, context)
        if problems:
            raise ViewValidationError(spec.name, problems)
        return unresolved_bindings(spec, self._ui_registry, context)

    def show_artifact(
        self,
        artifact_id: str,
        *,
        intent: str,
        title: str,
        a11y_label: str,
        root: ViewNode,
        allowed_actions: list[str] | None = None,
        expires_in_s: float | None = None,
        source_refs: list[str] | None = None,
        approval_requirements: list[str] | None = None,
    ) -> list[str]:
        """Buffer an artifact to show: created, or updated if the id exists (version +1).

        The tree is validated like :meth:`publish_view` and becomes the view
        ``art-<artifact_id>``. Showing an id again in one wake replaces the earlier
        show (one version bump); showing a dismissed or expired artifact makes it
        active again. A pinned artifact stays pinned. An id owned by another
        assistant fails the commit.

        Returns:
            One warning per binding that does not resolve.

        Raises:
            ValueError: For a malformed field or id, a bad ``expires_in_s`` or an
                invalid tree (:class:`ViewValidationError`).
            TypeError: If the tree is not JSON-serialisable.
        """
        fields = checked_fields(
            artifact_id=artifact_id,
            intent=intent,
            title=title,
            a11y_label=a11y_label,
            allowed_actions=allowed_actions,
            source_refs=source_refs,
            approval_requirements=approval_requirements,
        )
        if expires_in_s is not None:
            if (
                isinstance(expires_in_s, bool)
                or not isinstance(expires_in_s, int | float)
                or not 0 < expires_in_s <= MAX_EXPIRY_S
            ):
                raise ValueError(f"expires_in_s must be between 0 and {MAX_EXPIRY_S} seconds")
        spec = ViewSpec(name=view_name_for(artifact_id), root=root)
        try:
            spec = ViewSpec.model_validate_json(spec.model_dump_json())
        except PydanticSerializationError as exc:
            raise TypeError(f"artifact {artifact_id!r} is not JSON-serialisable: {exc}") from exc
        warnings = self._check_view(spec)
        self._artifacts[artifact_id] = ArtifactShow(
            root=spec.root, freshness=self.now, expires_in_s=expires_in_s, **fields
        )
        return warnings

    def dismiss_artifact(self, artifact_id: str) -> None:
        """Buffer the dismissal of an artifact (a no-op at commit if it isn't on screen).

        Dismissing an id shown earlier in the same wake drops that show. A pinned
        artifact can't be dismissed by the assistant: the commit leaves it as it is.
        """
        check_artifact_id(artifact_id)
        self._artifacts[artifact_id] = None

    async def artifact_status(self, artifact_id: str) -> str | None:
        """The status of this assistant's artifact ``artifact_id``, or ``None`` (no such one).

        ``"kept"`` stands for pinned and frozen: the owner kept the screen as they saw it.
        """
        if self._artifact_status is None:
            return None
        return await self._artifact_status(artifact_id)

    def has_stored_view(self, name: str) -> bool:
        """Whether a view named ``name`` was stored before this wake."""
        return name in self._stored_views

    def _view_breaks(self, before: dict[str, Any], changed: Iterable[str]) -> list[str]:
        """Problems a state change from ``before`` to the working state adds to views.

        Checks the stored views and those published or shown as artifacts in this wake (which
        replace stored ones of the same name; stored artifact views are
        not checked, since one may have frozen since the claim), skipping any view with no
        binding into ``state`` or one of the ``changed`` top-level keys. Each
        checked view is resolved against the base context with ``"state"``
        set to ``before`` and then to the working state, as it renders; a
        problem is reported only if it is new after the change.

        Returns:
            ``"<view>/<node id>: <problem>"`` per new problem, by view name.
        """
        changed = set(changed)
        # Stored artifact views are left out: one may have frozen since the claim, and
        # "fixing" a screen that is no longer live would bring it back.
        stored = {n: v for n, v in self._stored_views.items() if not n.startswith("art-")}
        views = {**stored, **self._views}
        for artifact_id, shown in self._artifacts.items():
            name = view_name_for(artifact_id)
            if shown is None:
                views.pop(name, None)
            else:
                views[name] = ViewSpec(name=name, root=shown.root)
        breaks: list[str] = []
        for name in sorted(views):
            spec = views[name]
            if not _binds_into(spec, changed):
                continue
            if self._ui_registry is None:
                self._ui_registry = default_registry()
            old = set(node_problems(spec, self._ui_registry, self._context(before)))
            for node_id, problem in node_problems(spec, self._ui_registry, self._context()):
                if (node_id, problem) not in old:
                    problem = problem.replace(f" at node '{node_id}'", "")
                    breaks.append(f"{name}/{node_id}: {problem}")
        return breaks

    def _context(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        """The base context with ``"state"`` set to ``state`` (default: the working state)."""
        return {**self._base_context, "state": self.state if state is None else state}

    def validate(self) -> None:
        """Check everything buffered can be persisted (handlers may mutate directly).

        Normalises ``state`` to its JSON form. Views need no check here: they
        are validated and JSON round-tripped when published.

        Raises:
            StateValidationError: If the working state is not a JSON-serialisable
                dict satisfying the schema.
            TypeError: If a buffered message payload is not JSON-serialisable.
        """
        self.state = check_persistable_state(self.state, self._state_schema)
        for msg in self._outbox:
            json_roundtrip(msg.payload, "payload")


def _binds_into(spec: ViewSpec, keys: set[str]) -> bool:
    """Whether a binding of ``spec`` reads ``state`` itself or ``state.<key>`` for a key in ``keys``."""
    for node in iter_nodes(spec.root):
        for path in node.bindings.values():
            head, *rest = path.split(".", 2)
            if head == "state" and (not rest or rest[0] in keys):
                return True
    return False


class CodeHandler(Protocol):
    """An in-process handler bound to a ``code`` assistant."""

    async def handle(self, message: Message, ctx: WakeContext) -> None:
        """Process one message, buffering effects on ``ctx``."""
        ...
