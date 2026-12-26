"""Translate confirmed STARS data into conservative planning work items."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from itertools import islice
from typing import Any, Iterable, Mapping

from .offerings import normalize_course_code


_CONCRETE_RE = re.compile(r"^[A-Z]{2,8}\s*\d{2,4}[A-Z]?$", re.I)
_COURSE_NEED_RE = re.compile(r"([\d.]+)\s*(?:COURSE|COURSES)\b", re.I)
_UNIT_NEED_RE = re.compile(r"([\d.]+)\s*(?:UNIT|UNITS)\b", re.I)
_NON_ACTIONABLE_KINDS = {"gpa", "registration", "other_courses", "time"}
_MAX_REQUIREMENTS = 128
_MAX_OPTIONS = 32
_MAX_SECTIONS = 256
_MAX_COURSE_ROWS = 2048


@dataclass(frozen=True)
class RemainingItem:
    """One unmet STARS rule, before it is expanded into course-sized slots."""

    key: str
    requirement: str
    detail: str | None
    kind: str
    needs: str | None
    course_count: int | None
    unit_count: float | None
    concrete_options: tuple[str, ...]
    unresolved_options: tuple[str, ...]
    source: str = "STARS report"

    @property
    def needs_verification(self) -> bool:
        return bool(self.unresolved_options or not self.concrete_options)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "requirement": self.requirement,
            "detail": self.detail,
            "kind": self.kind,
            "needs": self.needs,
            "course_count": self.course_count,
            "unit_count": self.unit_count,
            "concrete_options": list(self.concrete_options),
            "unresolved_options": list(self.unresolved_options),
            "source": self.source,
            "needs_verification": self.needs_verification,
        }


@dataclass(frozen=True)
class StudentCourseState:
    completed: frozenset[str]
    in_progress: frozenset[str]
    observed_units: Mapping[str, float]
    truncated: bool = False


def _safe_units(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 2) if 0 < number <= 30 else None


def student_course_state(stars_data: Mapping[str, Any]) -> StudentCourseState:
    """Collect deduplicated completed/in-progress courses from all STARS rows."""

    completed: set[str] = set()
    in_progress: set[str] = set()
    observed_units: dict[str, float] = {}
    truncated = False
    sections = list(islice(stars_data.get("sections") or (), _MAX_SECTIONS + 1))
    if len(sections) > _MAX_SECTIONS:
        truncated = True
        sections = sections[:_MAX_SECTIONS]
    rows_seen = 0
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        containers: list[Mapping[str, Any]] = [section]
        containers.extend(islice(section.get("subrequirements") or (), _MAX_SECTIONS))
        for container in containers:
            if not isinstance(container, Mapping):
                continue
            remaining = _MAX_COURSE_ROWS - rows_seen
            rows = list(islice(container.get("courses") or (), remaining + 1))
            if len(rows) > remaining:
                truncated = True
                rows = rows[:remaining]
            for course in rows:
                rows_seen += 1
                if not isinstance(course, Mapping):
                    continue
                code = normalize_course_code(course.get("code"))
                if not code:
                    continue
                units = _safe_units(course.get("units"))
                if units is not None:
                    observed_units.setdefault(code, units)
                if course.get("in_progress"):
                    in_progress.add(code)
                elif course.get("completed") or course.get("transfer"):
                    completed.add(code)
            if rows_seen >= _MAX_COURSE_ROWS:
                break
        if rows_seen >= _MAX_COURSE_ROWS:
            break
    # In progress is the more conservative state if malformed input marks both.
    completed.difference_update(in_progress)
    return StudentCourseState(
        frozenset(sorted(completed)),
        frozenset(sorted(in_progress)),
        observed_units,
        truncated,
    )


def _split_options(options: Iterable[Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    concrete: list[str] = []
    unresolved: list[str] = []
    seen: set[str] = set()
    for option in islice(options, _MAX_OPTIONS):
        raw = re.sub(r"\s+", " ", str(option or "")[:160].strip()).upper()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        if _CONCRETE_RE.fullmatch(raw) and "*" not in raw and "CATEGORY" not in raw:
            concrete.append(normalize_course_code(raw))
        else:
            unresolved.append(raw)
    return tuple(concrete), tuple(unresolved)


def _parse_need(value: Any) -> tuple[int | None, float | None]:
    text = str(value or "")[:160]
    course_match = _COURSE_NEED_RE.search(text)
    unit_match = _UNIT_NEED_RE.search(text)
    course_count = None
    unit_count = None
    if course_match:
        course_count = max(1, min(32, int(math.ceil(float(course_match.group(1))))))
    if unit_match:
        unit_count = max(0.0, min(160.0, float(unit_match.group(1))))
    return course_count, unit_count


def derive_remaining_state(
    stars_data: Mapping[str, Any],
) -> tuple[list[RemainingItem], StudentCourseState, list[str]]:
    """Derive only unmet, not-in-progress work from parsed STARS data.

    The function does not reinterpret a met or in-progress status.  It also
    keeps wildcard/category options separate so downstream code cannot present
    them as concrete courses.
    """

    state = student_course_state(stars_data)
    items: list[RemainingItem] = []
    warnings: list[str] = []
    if state.truncated:
        warnings.append(
            "The transcript projection reached its bounded input limit; completed and "
            "in-progress course exclusions need manual verification."
        )
    sections = list(islice(stars_data.get("sections") or (), _MAX_SECTIONS + 1))
    if len(sections) > _MAX_SECTIONS:
        warnings.append(
            f"Only the first {_MAX_SECTIONS} STARS sections were inspected to keep "
            "planning work bounded."
        )
        sections = sections[:_MAX_SECTIONS]
    for section_index, section in enumerate(sections):
        if len(items) >= _MAX_REQUIREMENTS:
            warnings.append(
                f"Only the first {_MAX_REQUIREMENTS} unmet requirements were planned "
                "to keep computation bounded."
            )
            break
        if not isinstance(section, Mapping):
            continue
        kind = str(section.get("kind") or "other")
        if kind in _NON_ACTIONABLE_KINDS:
            continue
        requirement = str(
            section.get("title") or "Untitled STARS requirement"
        )[:500].strip()
        subs = section.get("subrequirements") or []
        if subs:
            candidates: list[tuple[str, Mapping[str, Any]]] = []
            for sub_index, sub in enumerate(islice(subs, _MAX_REQUIREMENTS)):
                if not isinstance(sub, Mapping):
                    continue
                if sub.get("met") or sub.get("in_progress"):
                    continue
                candidates.append((f"section-{section_index}-sub-{sub_index}", sub))
        elif section.get("status") == "NO":
            candidates = [(f"section-{section_index}", section)]
        else:
            candidates = []

        for key, rule in candidates:
            concrete, unresolved = _split_options(rule.get("select_from") or [])
            concrete = tuple(
                option
                for option in concrete
                if option not in state.completed and option not in state.in_progress
            )
            course_count, unit_count = _parse_need(rule.get("needs"))
            items.append(
                RemainingItem(
                    key=key,
                    requirement=requirement,
                    detail=(str(rule.get("title") or "")[:500].strip() or None)
                    if rule is not section
                    else None,
                    kind=kind,
                    needs=str(rule.get("needs") or "")[:160].strip() or None,
                    course_count=course_count,
                    unit_count=unit_count,
                    concrete_options=concrete,
                    unresolved_options=unresolved,
                )
            )
            if len(items) >= _MAX_REQUIREMENTS:
                break
    return items, state, warnings


def derive_remaining_items(stars_data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return JSON-ready unmet STARS items for views and diagnostics."""

    items, _state, _warnings = derive_remaining_state(stars_data)
    return [item.as_dict() for item in items]
