"""``MapComponent`` — markers on a map."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from orqest.ui.spec import UIComponentSpec


class MapPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class MapMarker(BaseModel):
    id: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    label: str
    detail: str | None = None


class MapComponentData(BaseModel):
    markers: list[MapMarker] = Field(default_factory=list)
    center: MapPoint | None = None
    zoom: int = Field(default=13, ge=1, le=20)


class MapComponent(UIComponentSpec[MapComponentData]):
    component_type: Literal["map"] = "map"
    data: MapComponentData
