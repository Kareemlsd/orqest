"""``TimelineComponent`` — ordered events with a status each."""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from orqest.ui.spec import UIComponentSpec

TimelineStatus = Literal["planned", "done", "missed", "cancelled"]


class TimelineEvent(BaseModel):
    id: str
    title: str
    start: AwareDatetime
    end: AwareDatetime | None = None
    status: TimelineStatus = "planned"
    detail: str | None = None

    @model_validator(mode="after")
    def _end_not_before_start(self) -> TimelineEvent:
        if self.end is not None and self.end < self.start:
            raise ValueError("timeline event end must not be before start")
        return self


class TimelineComponentData(BaseModel):
    events: list[TimelineEvent] = Field(default_factory=list)


class TimelineComponent(UIComponentSpec[TimelineComponentData]):
    component_type: Literal["timeline"] = "timeline"
    data: TimelineComponentData
