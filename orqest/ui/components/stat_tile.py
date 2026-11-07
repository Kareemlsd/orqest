"""``StatTileComponent`` — one headline number with optional trend."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from orqest.ui.spec import UIComponentSpec


class StatTileComponentData(BaseModel):
    label: str
    value: str | int | float
    unit: str | None = None
    trend: float | None = None
    """Signed change versus the previous period."""
    caption: str | None = None


class StatTileComponent(UIComponentSpec[StatTileComponentData]):
    component_type: Literal["stat_tile"] = "stat_tile"
    data: StatTileComponentData
