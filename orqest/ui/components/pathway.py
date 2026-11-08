"""``PathwayComponent`` — an ordered route of steps with overall progress."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from orqest.ui.spec import UIComponentSpec

StepStatus = Literal["todo", "current", "done"]


class PathwayStep(BaseModel):
    id: str
    title: str
    meta: str | None = None
    status: StepStatus = "todo"


class PathwayComponentData(BaseModel):
    title: str
    summary: str | None = None
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    steps: list[PathwayStep] = Field(
        default_factory=list, description="Step ids must be unique within the block."
    )
    action: str | None = Field(
        default=None, description="ui.action name the renderer sends when the pathway is opened."
    )
    """``ui.action`` name the renderer sends when the pathway is opened."""

    @model_validator(mode="after")
    def _unique_step_ids(self) -> PathwayComponentData:
        ids = [step.id for step in self.steps]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"pathway step ids must be unique; duplicated: {dupes}")
        return self


class PathwayComponent(UIComponentSpec[PathwayComponentData]):
    component_type: Literal["pathway"] = "pathway"
    data: PathwayComponentData
