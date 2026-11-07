"""``ChecklistComponent`` — tickable list of items."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from orqest.ui.spec import UIComponentSpec


class ChecklistItem(BaseModel):
    id: str
    label: str
    checked: bool = False
    detail: str | None = None


class ChecklistComponentData(BaseModel):
    items: list[ChecklistItem] = Field(default_factory=list)
    action: str = "toggle"
    """``ui.action`` name the renderer sends when an item is ticked."""

    @model_validator(mode="after")
    def _unique_item_ids(self) -> ChecklistComponentData:
        ids = [item.id for item in self.items]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"checklist item ids must be unique; duplicated: {dupes}")
        return self


class ChecklistComponent(UIComponentSpec[ChecklistComponentData]):
    component_type: Literal["checklist"] = "checklist"
    data: ChecklistComponentData
