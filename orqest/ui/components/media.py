"""``MediaComponent`` — an image, video or audio clip by URL."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, model_validator

from orqest.ui.spec import UIComponentSpec

MediaKind = Literal["image", "video", "audio"]


def _check_url(value: str, field: str) -> None:
    if not value.startswith(("https://", "http://")):
        raise ValueError(f"{field} must start with https:// or http://")


class MediaComponentData(BaseModel):
    kind: MediaKind
    url: str
    caption: str | None = None
    poster: str | None = None
    """Preview frame; video only."""

    @model_validator(mode="after")
    def _validate_urls(self) -> MediaComponentData:
        _check_url(self.url, "url")
        if self.poster is not None:
            if self.kind != "video":
                raise ValueError("poster is only valid for kind='video'")
            _check_url(self.poster, "poster")
        return self


class MediaComponent(UIComponentSpec[MediaComponentData]):
    component_type: Literal["media"] = "media"
    data: MediaComponentData
