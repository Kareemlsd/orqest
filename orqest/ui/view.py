"""``ViewSpec`` — declarative screens made of registered UI components.

A view is a tree of :class:`ViewNode` s. Leaf nodes name a registered
``component_type``, carry literal ``data`` and optional ``bindings`` that pull
top-level data fields from a runtime context (``state.plan.today.drills``).
Rendering never raises for data problems: a node that cannot be resolved
degrades to a ``text`` placeholder and the reason is recorded in
:attr:`ResolvedView.problems`.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from orqest.sandbox._identifiers import check_identifier
from orqest.ui.registry import ComponentRegistry

_BINDING_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.([A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$")

_PLACEHOLDER_TEXT = "Unavailable"


class Hints(BaseModel):
    """Presentation hints. Assistants never set colours, fonts or spacing."""

    importance: Literal["primary", "secondary", "glanceable"] = "secondary"
    size: Literal["compact", "wide"] = "compact"
    group: str | None = None


class ViewNode(BaseModel):
    """One node of a view tree."""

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
            if not _BINDING_RE.match(path):
                raise ValueError(f"invalid binding path {path!r} for field {field!r}")
        return v

    @model_validator(mode="after")
    def _check_layout_rules(self) -> ViewNode:
        if self.children and self.component_type != "layout":
            raise ValueError(f"node {self.id!r}: only layout nodes may have children")
        if self.component_type == "layout" and "children" in self.data:
            raise ValueError(f"node {self.id!r}: layout data must not contain 'children'")
        return self


class ViewSpec(BaseModel):
    """A named, versioned screen definition."""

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
        for node in _walk(self.root):
            if node.id in seen:
                raise ValueError(f"duplicate node id {node.id!r}")
            seen.add(node.id)
        return self


ViewNode.model_rebuild()


def _walk(node: ViewNode):
    yield node
    for child in node.children:
        yield from _walk(child)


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
        elif isinstance(current, list) and segment.isdigit():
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


def _placeholder(node: ViewNode, spec: ViewSpec) -> dict[str, Any]:
    return {
        "component_type": "text",
        "component_id": node.id,
        "data": {"content": _PLACEHOLDER_TEXT, "variant": "caption", "tone": "muted"},
        "metadata": _metadata(node, spec),
    }


def _resolve_node(
    node: ViewNode,
    spec: ViewSpec,
    registry: ComponentRegistry,
    context: dict[str, Any],
    problems: list[tuple[str, str]],
    blocks: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Resolve one node; append ``(cause, message)`` to *problems* on degrade."""
    cls = registry.get(node.component_type)
    if cls is None:
        problems.append(
            ("structure", f"unknown component_type '{node.component_type}' at node '{node.id}'")
        )
        comp = _placeholder(node, spec)
        blocks[node.id] = _block(comp)
        return comp

    data = copy.deepcopy(node.data)
    try:
        for field, path in node.bindings.items():
            data[field] = copy.deepcopy(resolve_path(context, path))
    except BindingError as exc:
        problems.append(("binding", f"binding '{exc.args[0]}' did not resolve at node '{node.id}'"))
        comp = _placeholder(node, spec)
        blocks[node.id] = _block(comp)
        return comp

    meta = _metadata(node, spec)
    try:
        validated = cls.model_validate(
            {
                "component_type": node.component_type,
                "component_id": node.id,
                "data": data,
                "metadata": meta,
            }
        )
    except ValidationError as exc:
        problems.append(("structure", f"invalid data at node '{node.id}': {_first_error(exc)}"))
        comp = _placeholder(node, spec)
        blocks[node.id] = _block(comp)
        return comp

    comp = {
        "component_type": node.component_type,
        "component_id": node.id,
        "data": validated.data.model_dump(mode="json"),
        "metadata": meta,
    }
    blocks[node.id] = _block(comp)
    if node.component_type == "layout":
        comp = {
            **comp,
            "data": {
                **comp["data"],
                "children": [
                    _resolve_node(c, spec, registry, context, problems, blocks)
                    for c in node.children
                ],
            },
        }
    return comp


def _block(comp: dict[str, Any]) -> dict[str, Any]:
    return {
        "component_type": comp["component_type"],
        "data": {k: v for k, v in comp["data"].items() if k != "children"},
        "metadata": comp["metadata"],
    }


def _first_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    loc = ".".join(str(p) for p in err["loc"])
    return f"{loc}: {err['msg']}"


def _resolve(
    spec: ViewSpec, registry: ComponentRegistry, context: dict[str, Any]
) -> tuple[ResolvedView, list[tuple[str, str]]]:
    problems: list[tuple[str, str]] = []
    blocks: dict[str, dict[str, Any]] = {}
    tree = _resolve_node(spec.root, spec, registry, context, problems, blocks)
    view = ResolvedView(
        name=spec.name,
        version=spec.version,
        tree=tree,
        blocks=blocks,
        problems=[msg for _, msg in problems],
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
    """Return structural problems only (unknown types, invalid data).

    Bindings that do not resolve in *context* are not reported: they degrade
    to placeholders at render time and may resolve later.
    """
    _, problems = _resolve(spec, registry, context)
    return [msg for cause, msg in problems if cause == "structure"]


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
