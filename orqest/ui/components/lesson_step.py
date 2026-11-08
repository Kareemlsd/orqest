"""``LessonStepComponent`` — one guided step: objective, cues and sub-steps."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from orqest.ui.components.media import _check_url
from orqest.ui.components.pathway import StepStatus
from orqest.ui.spec import UIComponentSpec

MAX_CUES = 3


class LessonSubStep(BaseModel):
    id: str
    title: str
    detail: str | None = None
    status: StepStatus = "todo"


class LessonStepComponentData(BaseModel):
    kicker: str | None = None
    title: str
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    objective: str
    cues: list[str] = Field(default_factory=list, max_length=MAX_CUES)
    steps: list[LessonSubStep] = Field(
        default_factory=list, description="Step ids must be unique within the block."
    )
    safety_note: str | None = None
    media_url: str | None = Field(default=None, description="https:// only.")
    """Optional picture or clip; ``https://`` only, like ``media``."""
    voice_hint: str | None = Field(
        default=None, description="Text a renderer may speak for this step."
    )
    """Text a renderer may speak for this step."""

    @model_validator(mode="after")
    def _validate(self) -> LessonStepComponentData:
        if self.media_url is not None:
            _check_url(self.media_url, "media_url")
        ids = [step.id for step in self.steps]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"lesson step ids must be unique; duplicated: {dupes}")
        return self


class LessonStepComponent(UIComponentSpec[LessonStepComponentData]):
    component_type: Literal["lesson_step"] = "lesson_step"
    data: LessonStepComponentData
