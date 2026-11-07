"""Tests for the stat_tile, checklist, timeline, map and media blocks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from orqest.ui import default_registry
from orqest.ui.components import (
    ChecklistComponent,
    ChecklistComponentData,
    ChecklistItem,
    MapComponent,
    MapComponentData,
    MapMarker,
    MapPoint,
    MediaComponent,
    MediaComponentData,
    StatTileComponent,
    StatTileComponentData,
    TimelineComponent,
    TimelineComponentData,
    TimelineEvent,
)

NOW = datetime(2026, 11, 7, 9, 0, tzinfo=UTC)


def _roundtrip(model):
    assert type(model).model_validate(model.model_dump(mode="json")) == model


def test_stat_tile_roundtrip():
    _roundtrip(
        StatTileComponent(
            component_id="s",
            data=StatTileComponentData(
                label="Distance", value=1.5, unit="km", trend=-0.2, caption="week"
            ),
        )
    )


def test_checklist_roundtrip():
    _roundtrip(
        ChecklistComponent(
            component_id="c",
            data=ChecklistComponentData(
                items=[
                    ChecklistItem(id="a", label="Warm up", checked=True),
                    ChecklistItem(id="b", label="Main set", detail="8x100"),
                ]
            ),
        )
    )


def test_timeline_roundtrip():
    _roundtrip(
        TimelineComponent(
            component_id="t",
            data=TimelineComponentData(
                events=[
                    TimelineEvent(id="e", title="Swim", start=NOW, end=NOW + timedelta(hours=1))
                ]
            ),
        )
    )


def test_map_roundtrip():
    _roundtrip(
        MapComponent(
            component_id="m",
            data=MapComponentData(
                markers=[MapMarker(id="p", lat=51.5, lon=-0.1, label="Pool")],
                center=MapPoint(lat=51.5, lon=-0.1),
            ),
        )
    )


def test_media_roundtrip():
    _roundtrip(
        MediaComponent(
            component_id="v",
            data=MediaComponentData(
                kind="video",
                url="https://x.test/a.mp4",
                poster="https://x.test/p.png",
                caption="c",
            ),
        )
    )


def test_default_registry_has_new_blocks():
    types = set(default_registry().list_types())
    assert {"stat_tile", "checklist", "timeline", "map", "media"} <= types


def test_checklist_rejects_duplicate_ids():
    with pytest.raises(ValidationError):
        ChecklistComponentData(
            items=[ChecklistItem(id="a", label="x"), ChecklistItem(id="a", label="y")]
        )


def test_timeline_rejects_naive_start():
    with pytest.raises(ValidationError):
        TimelineEvent(id="e", title="t", start=datetime(2026, 1, 1))


def test_timeline_rejects_naive_end():
    with pytest.raises(ValidationError):
        TimelineEvent(id="e", title="t", start=NOW, end=datetime(2026, 12, 1))


def test_timeline_rejects_end_before_start():
    with pytest.raises(ValidationError):
        TimelineEvent(id="e", title="t", start=NOW, end=NOW - timedelta(minutes=1))


@pytest.mark.parametrize(
    "kwargs", [{"lat": 91, "lon": 0}, {"lat": 0, "lon": -181}, {"lat": -91, "lon": 181}]
)
def test_map_rejects_out_of_range_coordinates(kwargs):
    with pytest.raises(ValidationError):
        MapMarker(id="p", label="x", **kwargs)
    with pytest.raises(ValidationError):
        MapPoint(**kwargs)


@pytest.mark.parametrize("zoom", [0, 21])
def test_map_rejects_bad_zoom(zoom):
    with pytest.raises(ValidationError):
        MapComponentData(markers=[], zoom=zoom)


@pytest.mark.parametrize("url", ["ftp://x", "javascript:alert(1)"])
def test_media_rejects_bad_url_scheme(url):
    with pytest.raises(ValidationError):
        MediaComponentData(kind="image", url=url)


def test_media_rejects_bad_poster_scheme():
    with pytest.raises(ValidationError):
        MediaComponentData(kind="video", url="https://x.test/a", poster="ftp://p")


def test_media_rejects_poster_on_image():
    with pytest.raises(ValidationError):
        MediaComponentData(kind="image", url="https://x.test/a", poster="https://x.test/p")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "image", "url": "http://x"},
        {"kind": "video", "url": "https://x.test/a.mp4", "poster": "http://x"},
    ],
)
def test_media_rejects_http(kwargs):
    with pytest.raises(ValidationError, match="https://"):
        MediaComponentData(**kwargs)
