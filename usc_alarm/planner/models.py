"""Internal immutable models used by the bounded greedy planner."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PlanningTask:
    key: str
    requirement_key: str
    requirement: str
    detail: str | None
    kind: str
    course_code: str | None
    label: str
    units: float
    units_estimated: bool
    is_placeholder: bool
    user_intended: bool
    placeholder_reason: str | None
    stars_needs: str | None
    source_options: tuple[str, ...]

    def base_dict(self) -> dict[str, Any]:
        return {
            "task_key": self.key,
            "requirement_key": self.requirement_key,
            "requirement": self.requirement,
            "detail": self.detail,
            "kind": self.kind,
            "course_code": self.course_code,
            "label": self.label,
            "units": self.units,
            "units_estimated": self.units_estimated,
            "is_placeholder": self.is_placeholder,
            "user_intended": self.user_intended,
            "stars_needs": self.stars_needs,
            "source_options": list(self.source_options),
        }
