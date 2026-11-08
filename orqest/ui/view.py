"""``ViewSpec`` — declarative screens made of registered UI components.

A view is a tree of :class:`ViewNode` s. Leaf nodes name a registered
``component_type``, carry literal ``data`` and optional ``bindings`` that pull
top-level data fields from a runtime context (``state.plan.today.drills``).
Rendering never raises for data problems: a node that cannot be resolved
(including one whose data is not strict JSON, e.g. a NaN) degrades to a
``text`` placeholder and the reason is recorded in
:attr:`ResolvedView.problems`. Resolved trees and blocks are strict JSON.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from orqest.sandbox._identifiers import check_identifier
from orqest.ui.components.layout import LayoutComponentData
from orqest.ui.registry import ComponentRegistry
from orqest.ui.spec import UIDeltaEvent

_BINDING_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.([A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$")

_PLACEHOLDER_TEXT = "Unavailable"
_MAX_INDEX_DIGITS = 9

MAX_VIEW_NODES = 200
"""Most nodes one view may hold (root included)."""

MAX_VIEW_DEPTH = 16
"""Deepest a view tree may nest (the root is depth 1)."""


class Hints(BaseModel):
    """Presentation hints. Assistants never set colours, fonts or spacing."""

    model_config = ConfigDict(extra="forbid")

    importance: Literal["primary", "secondary", "glanceable"] = "secondary"
    size: Literal["compact", "wide"] = "compact"
    group: str | None = None


class ViewNode(BaseModel):
    """One node of a view tree.

    Unknown keys are rejected (a typo such as ``props`` for ``data`` fails
    instead of being dropped).
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    component_type: str
    data: dict[str, Any] = Field(default_factory=dict)
    bindings: dict[str, str] = Field(default_factory=dict)
    """Top-level data field name -> binding path into the context."""
    hints: Hints = Field(default_factory=Hints)
    children: list[ViewNode] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        check_identifier(v, kind="node id")
        return v

    @field_validator("bindings")
    @classmethod
    def _check_bindings(cls, v: dict[str, str]) -> dict[str, str]:
        for field, path in v.items():
            if not _BINDING_RE.fullmatch(path):
                raise ValueError(f"invalid binding path {path!r} for field {field!r}")
        return v

    @model_validator(mode="after")
    def _check_layout_rules(self) -> ViewNode:
        if self.children and self.component_type != "layout":
            raise ValueError(f"node {self.id!r}: only layout nodes may have children")
        if self.component_type == "layout" and "children" in self.data:
            raise ValueError(f"node {self.id!r}: layout data must not contain 'children'")
        if self.component_type == "layout" and "children" in self.bindings:
            raise ValueError(f"node {self.id!r}: a layout must not bind 'children'")
        return self


class ViewSpec(BaseModel):
    """A named, versioned screen definition.

    Unknown keys are rejected. The root must be a layout, node ids must be
    unique, and a view holds at most :data:`MAX_VIEW_NODES` nodes nested at
    most :data:`MAX_VIEW_DEPTH` deep.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    root: ViewNode
    version: int = 1

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        check_identifier(v, kind="view name")
        return v

    @model_validator(mode="after")
    def _check_tree(self) -> ViewSpec:
        if self.root.component_type != "layout":
            raise ValueError("root node must be a layout")
        seen: set[str] = set()
        stack = [(self.root, 1)]  # iterative: the depth cap is checked before any recursion
        while stack:
            node, depth = stack.pop()
            if depth > MAX_VIEW_DEPTH:
                raise ValueError(f"view nests deeper than {MAX_VIEW_DEPTH} levels")
            if node.id in seen:
                raise ValueError(f"duplicate node id {node.id!r}")
            seen.add(node.id)
            if len(seen) > MAX_VIEW_NODES:
                raise ValueError(f"view has more than {MAX_VIEW_NODES} nodes")
            stack.extend((child, depth + 1) for child in node.children)
        return self


ViewNode.model_rebuild()


def iter_nodes(node: ViewNode) -> Iterator[ViewNode]:
    """Yield ``node`` and every descendant, depth-first in child order."""
    yield node
    for child in node.children:
        yield from iter_nodes(child)


class BindingError(LookupError):
    """A binding path does not resolve in the given context."""


def resolve_path(context: dict[str, Any], path: str) -> Any:
    """Walk dict keys and integer list indices; raise :class:`BindingError` on a miss."""
    current: Any = context
    for segment in path.split("."):
        if isinstance(current, dict):
            if segment not in current:
                raise BindingError(path)
            current = current[segment]
        elif (
            isinstance(current, list)
            and segment.isascii()
            and segment.isdigit()
            and len(segment) <= _MAX_INDEX_DIGITS
        ):
            idx = int(segment)
            if idx >= len(current):
                raise BindingError(path)
            current = current[idx]
        else:
            raise BindingError(path)
    return current


class ResolvedView(BaseModel):
    """A view rendered against a context."""

    name: str
    version: int
    tree: dict[str, Any]
    blocks: dict[str, dict[str, Any]]
    problems: list[str]


def _metadata(node: ViewNode, spec: ViewSpec) -> dict[str, Any]:
    return {"hints": node.hints.model_dump(), "view": spec.name}


def _placeholder(
    node: ViewNode, spec: ViewSpec, *, component_id: str | None = None
) -> dict[str, Any]:
    return {
        "component_type": "text",
        "component_id": component_id or node.id,
        "data": {"content": _PLACEHOLDER_TEXT, "variant": "caption", "tone": "muted"},
        "metadata": _metadata(node, spec),
    }


# (cause, node id, message, rendered). cause: "structure" | "binding" | "runtime".
# rendered=False marks problems found only by validation-only recursion into
# subtrees that are not rendered (children of a degraded layout).
type _Problems = list[tuple[str, str, str, bool]]


def _block(comp: dict[str, Any]) -> dict[str, Any]:
    return {
        "component_type": comp["component_type"],
        "data": {k: v for k, v in comp["data"].items() if k != "children"},
        "metadata": comp["metadata"],
    }


def _degrade(
    node: ViewNode,
    spec: ViewSpec,
    registry: ComponentRegistry,
    context: dict[str, Any],
    problems: _Problems,
    blocks: dict[str, dict[str, Any]],
    rendered: bool,
) -> dict[str, Any]:
    comp = _placeholder(node, spec)
    if rendered:
        blocks[node.id] = _block(comp)
    # Validation-only pass over children so structural problems stay visible.
    for child in node.children:
        _resolve_node(child, spec, registry, context, problems, {}, False)
    return comp


def _literal_problems(cls: Any, node: ViewNode, meta: dict[str, Any]) -> list[str]:
    """Validate literal data, ignoring errors on fields supplied by bindings."""
    try:
        cls.model_validate(
            {
                "component_type": node.component_type,
                "component_id": node.id,
                "data": copy.deepcopy(node.data),
                "metadata": meta,
            }
        )
    except ValidationError as exc:
        return [
            f"invalid data at node '{node.id}': {_fmt(err)}"
            for err in exc.errors()
            if not (
                len(err["loc"]) > 1 and err["loc"][0] == "data" and err["loc"][1] in node.bindings
            )
        ]
    except Exception:
        return []
    return []


def _fmt(err: Any) -> str:
    return f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"


def _resolve_node(
    node: ViewNode,
    spec: ViewSpec,
    registry: ComponentRegistry,
    context: dict[str, Any],
    problems: _Problems,
    blocks: dict[str, dict[str, Any]],
    rendered: bool = True,
) -> dict[str, Any]:
    """Resolve one node; append problems on degrade. Never raises."""

    def degrade() -> dict[str, Any]:
        return _degrade(node, spec, registry, context, problems, blocks, rendered)

    cls = registry.get(node.component_type)
    if cls is None:
        problems.append(
            (
                "structure",
                node.id,
                f"unknown component_type '{node.component_type}' at node '{node.id}'",
                rendered,
            )
        )
        return degrade()

    meta = _metadata(node, spec)
    fields = _data_fields(cls)
    unknown = [] if fields is None else sorted(set(node.bindings) - fields)
    if unknown:
        for field in unknown:
            problems.append(
                (
                    "structure",
                    node.id,
                    f"unknown binding field '{field}' at node '{node.id}'"
                    f" ({node.component_type} data has no such field)",
                    rendered,
                )
            )
        return degrade()
    try:
        data = copy.deepcopy(node.data)
        for field, path in node.bindings.items():
            data[field] = copy.deepcopy(resolve_path(context, path))
        validated = cls.model_validate(
            {
                "component_type": node.component_type,
                "component_id": node.id,
                "data": data,
                "metadata": meta,
            }
        )
        out_data = validated.data.model_dump(mode="json")
    except BindingError as exc:
        problems.append(
            (
                "binding",
                node.id,
                f"binding '{exc.args[0]}' did not resolve at node '{node.id}'",
                rendered,
            )
        )
        for msg in _literal_problems(cls, node, meta):
            problems.append(("structure", node.id, msg, rendered))
        return degrade()
    except ValidationError as exc:
        problems.append(
            (
                "structure",
                node.id,
                f"invalid data at node '{node.id}': {_first_error(exc)}",
                rendered,
            )
        )
        return degrade()
    except Exception as exc:
        problems.append(
            ("runtime", node.id, f"cannot render node '{node.id}': {type(exc).__name__}", rendered)
        )
        return degrade()
    if not _is_strict_json(out_data):
        # Not structural (P2-R1): a non-finite value comes from the context, not the spec.
        problems.append(
            (
                "runtime",
                node.id,
                f"data at node '{node.id}' is not strict JSON (NaN or infinity)",
                rendered,
            )
        )
        return degrade()

    comp = {
        "component_type": node.component_type,
        "component_id": node.id,
        "data": out_data,
        "metadata": meta,
    }
    if rendered:
        blocks[node.id] = _block(comp)
    if node.component_type == "layout":
        comp["data"]["children"] = [
            _resolve_node(c, spec, registry, context, problems, blocks, rendered)
            for c in node.children
        ]
    return comp


def _data_fields(cls: Any) -> set[str] | None:
    """Top-level field names of a component's ``data`` model; ``None`` if not a model."""
    field = getattr(cls, "model_fields", {}).get("data")
    model = getattr(field, "annotation", None)
    if isinstance(model, type) and issubclass(model, BaseModel):
        return set(model.model_fields)
    return None


def _is_strict_json(value: Any) -> bool:
    """Whether ``value`` serialises as strict JSON (no NaN or infinity)."""
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def _first_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    loc = ".".join(str(p) for p in err["loc"])
    return f"{loc}: {err['msg']}"


def _resolve(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> tuple[ResolvedView, _Problems]:
    problems: _Problems = []
    blocks: dict[str, dict[str, Any]] = {}
    tree = _resolve_node(spec.root, spec, registry, context, problems, blocks)
    if tree["component_type"] != "layout":
        # Root must stay a layout: empty layout holding one placeholder.
        child = _placeholder(spec.root, spec, component_id="root_unavailable")
        tree = {
            "component_type": "layout",
            "component_id": spec.root.id,
            "data": {**LayoutComponentData().model_dump(), "children": [child]},
            "metadata": _metadata(spec.root, spec),
        }
        blocks[spec.root.id] = _block(tree)
        blocks["root_unavailable"] = _block(child)
    view = ResolvedView(
        name=spec.name,
        version=spec.version,
        tree=tree,
        blocks=blocks,
        problems=[msg for _, _, msg, rendered in problems if rendered],
    )
    return view, problems


def resolve_view(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> ResolvedView:
    """Render *spec* against *context*. Degraded nodes become placeholders; never raises."""
    return _resolve(spec, registry, context)[0]


def validate_view(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> list[str]:
    """Return structural problems only (unknown types, binding keys that are not
    fields of the block's data model, invalid data).

    Bindings that do not resolve in *context* are not reported: they degrade
    to placeholders at render time and may resolve later. For such nodes the
    literal data is still checked (errors on bound fields are ignored), the
    type is still checked, and children are still visited.
    """
    _, problems = _resolve(spec, registry, context)
    return [msg for cause, _, msg, _ in problems if cause == "structure"]


def unresolved_bindings(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> list[str]:
    """Return one line per binding that does not resolve in *context*.

    These are warnings, not problems: such nodes render as placeholders until
    the data exists. Bindings inside a subtree that is not rendered (under a
    degraded layout) are included.
    """
    _, problems = _resolve(spec, registry, context)
    return [msg for cause, _, msg, _ in problems if cause == "binding"]


def node_problems(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> list[tuple[str, str]]:
    """Return ``(node id, problem)`` for each problem :func:`resolve_view` reports.

    The same problems as :attr:`ResolvedView.problems` (rendered nodes only,
    every cause), each paired with the id of the node it degraded.
    """
    _, problems = _resolve(spec, registry, context)
    return [(node_id, msg) for _, node_id, msg, rendered in problems if rendered]


def fallback_view(name: str) -> ViewSpec:
    """A minimal view that shows the raw ``state`` in a JSON viewer."""
    return ViewSpec(
        name=name,
        root=ViewNode(
            id="root",
            component_type="layout",
            children=[
                ViewNode(
                    id="state",
                    component_type="json_viewer",
                    data={"title": "State"},
                    bindings={"data": "state"},
                )
            ],
        ),
    )


def diff_view(old: ResolvedView, new: ResolvedView) -> list[UIDeltaEvent] | None:
    """Compute top-level-field deltas turning *old* into *new*.

    Both resolutions must come from the same spec: ``diff_view`` ignores
    child order and hints, so a caller must re-init when the spec changes (as
    :class:`orqest.assistants.live_views.LiveViews` does). Returns ``None``
    when a full re-init is required: the view name or version differs, the
    block id sets differ, or any block changed ``component_type`` (for
    example a placeholder that became a real block). Otherwise returns one
    ``replace`` per changed or added top-level data key and one ``remove`` per
    dropped key, ordered by block id then key. Metadata is not diffed (hints
    only change with the spec version).
    """
    if old.name != new.name or old.version != new.version:
        return None
    if old.blocks.keys() != new.blocks.keys():
        return None
    if any(old.blocks[k]["component_type"] != new.blocks[k]["component_type"] for k in new.blocks):
        return None
    deltas: list[UIDeltaEvent] = []
    for block_id in sorted(new.blocks):
        component_type = new.blocks[block_id]["component_type"]
        old_data = old.blocks[block_id]["data"]
        new_data = new.blocks[block_id]["data"]
        for key in sorted(old_data.keys() | new_data.keys()):
            if key not in new_data:
                deltas.append(
                    UIDeltaEvent(
                        component_id=block_id, component_type=component_type, op="remove", path=key
                    )
                )
            elif key not in old_data or old_data[key] != new_data[key]:
                deltas.append(
                    UIDeltaEvent(
                        component_id=block_id,
                        component_type=component_type,
                        op="replace",
                        path=key,
                        value=copy.deepcopy(new_data[key]),
                    )
                )
    return deltas


def apply_deltas(
    blocks: dict[str, dict[str, Any]], deltas: list[UIDeltaEvent]
) -> dict[str, dict[str, Any]]:
    """Reference applier for :func:`diff_view` output; returns a new block map.

    Supports exactly the ops ``diff_view`` emits (top-level ``replace`` and
    ``remove``). An unknown op, an unknown component id or a
    ``component_type`` that differs from the block's raises
    :class:`ValueError`: the reference form of the renderer's "refetch the
    snapshot" signal (see :class:`orqest.ui.spec.UIDeltaEvent`).
    """
    out = copy.deepcopy(blocks)
    for delta in deltas:
        block = out.get(delta.component_id)
        if block is None:
            raise ValueError(f"unknown component_id {delta.component_id!r}")
        if block["component_type"] != delta.component_type:
            raise ValueError(
                f"component_type mismatch at {delta.component_id!r}:"
                f" block is {block['component_type']!r}, delta says {delta.component_type!r}"
            )
        if delta.op == "replace":
            block["data"][delta.path] = copy.deepcopy(delta.value)
        elif delta.op == "remove":
            block["data"].pop(delta.path, None)
        else:
            raise ValueError(f"unsupported delta op {delta.op!r}")
    return out
