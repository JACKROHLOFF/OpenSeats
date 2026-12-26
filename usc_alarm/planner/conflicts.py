"""Conservative conflict checks for sections already published by USC.

The helpers in this module only compare structured :class:`MeetingInfo`
records.  They never infer a day or time from ``schedule_text``.  An unknown
day code therefore cannot create a false conflict; callers can surface that
uncertainty with :func:`selection_coverage`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from ..usc_api import MeetingInfo, SectionInfo


MAX_SELECTED_SECTIONS = 32

_DAY_ORDER = ("M", "T", "W", "Th", "F", "Sa", "Su")
_DAY_INDEX = {day: index for index, day in enumerate(_DAY_ORDER)}
_DAY_NAMES = {
    "M": "Monday",
    "T": "Tuesday",
    "W": "Wednesday",
    "Th": "Thursday",
    "F": "Friday",
    "Sa": "Saturday",
    "Su": "Sunday",
}
_NAMED_DAY_TOKENS = {
    "m": "M",
    "mon": "M",
    "monday": "M",
    "t": "T",
    "tu": "T",
    "tue": "T",
    "tues": "T",
    "tuesday": "T",
    "w": "W",
    "wed": "W",
    "weds": "W",
    "wednesday": "W",
    "th": "Th",
    "thu": "Th",
    "thur": "Th",
    "thurs": "Th",
    "thursday": "Th",
    "f": "F",
    "fri": "F",
    "friday": "F",
    "sa": "Sa",
    "sat": "Sa",
    "saturday": "Sa",
    "su": "Su",
    "sun": "Su",
    "sunday": "Su",
}
_COMPACT_TOKENS = (
    ("th", "Th"),
    ("sa", "Sa"),
    ("su", "Su"),
    ("m", "M"),
    ("t", "T"),
    ("w", "W"),
    ("f", "F"),
)
_DAY_SEPARATOR_RE = re.compile(r"[\s/,;&+-]+")


@dataclass(frozen=True)
class MeetingConflict:
    """The exact overlap between one meeting from each selected section."""

    first_meeting_index: int
    second_meeting_index: int
    first_meeting: MeetingInfo
    second_meeting: MeetingInfo
    days: tuple[str, ...]
    overlap_start_minutes: int
    overlap_end_minutes: int

    @property
    def overlap_minutes(self) -> int:
        return self.overlap_end_minutes - self.overlap_start_minutes

    @property
    def reason(self) -> str:
        return (
            f"Overlaps on {_human_days(self.days)} from "
            f"{_format_minutes(self.overlap_start_minutes)} to "
            f"{_format_minutes(self.overlap_end_minutes)}."
        )


@dataclass(frozen=True)
class SectionConflict:
    """An explainable conflict between two distinct selected sections."""

    first_index: int
    second_index: int
    first_section: SectionInfo
    second_section: SectionInfo
    meeting_conflicts: tuple[MeetingConflict, ...]

    @property
    def first_section_id(self) -> str:
        return self.first_section.section_id

    @property
    def second_section_id(self) -> str:
        return self.second_section.section_id

    @property
    def first_course_code(self) -> str:
        return self.first_section.course_code

    @property
    def second_course_code(self) -> str:
        return self.second_section.course_code

    @property
    def overlaps(self) -> tuple[MeetingConflict, ...]:
        """A concise alias useful to web and JSON adapters."""
        return self.meeting_conflicts

    @property
    def reason(self) -> str:
        details = "; ".join(conflict.reason for conflict in self.meeting_conflicts)
        return (
            f"{self.first_course_code} section {self.first_section_id} conflicts "
            f"with {self.second_course_code} section {self.second_section_id}: "
            f"{details}"
        )


# Descriptive aliases for callers that prefer to name the returned pair type.
SectionConflictPair = SectionConflict
SectionConflictRecord = SectionConflict


@dataclass(frozen=True)
class SelectionCoverage:
    """How much of a selected schedule had structured, recognized meetings."""

    section_count: int
    meeting_count: int
    known_meeting_count: int
    unknown_meeting_count: int
    sections_without_meetings: tuple[str, ...]

    @property
    def sections_without_meeting_count(self) -> int:
        return len(self.sections_without_meetings)

    @property
    def has_unknown_meetings(self) -> bool:
        return self.unknown_meeting_count > 0

    @property
    def is_complete(self) -> bool:
        return (
            self.unknown_meeting_count == 0
            and not self.sections_without_meetings
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        if self.unknown_meeting_count:
            noun = "meeting" if self.unknown_meeting_count == 1 else "meetings"
            warnings.append(
                f"{self.unknown_meeting_count} {noun} had an unknown day code."
            )
        if self.sections_without_meetings:
            noun = "section has" if len(self.sections_without_meetings) == 1 else "sections have"
            warnings.append(
                f"{len(self.sections_without_meetings)} {noun} no structured meetings."
            )
        return tuple(warnings)


def normalize_day_set(day_code: str) -> frozenset[str]:
    """Normalize a known USC day expression to canonical day tokens.

    Recognized values include canonical codes (``M``, ``T``, ``W``, ``Th``,
    ``F``, ``Sa``, ``Su``), common English day names/abbreviations, separated
    combinations, and compact codes such as ``MWF`` and ``TTh``.  Blank,
    ``TBA``, mixed-known-and-unknown, and otherwise unknown strings return an
    empty set rather than a partial guess.
    """
    if not isinstance(day_code, str):
        raise TypeError("day_code must be text")
    value = day_code.strip()
    if not value:
        return frozenset()

    parts = [part for part in _DAY_SEPARATOR_RE.split(value) if part]
    if not parts:
        return frozenset()

    normalized: set[str] = set()
    for part in parts:
        named = _NAMED_DAY_TOKENS.get(part.casefold())
        if named is not None:
            normalized.add(named)
            continue
        compact = _parse_compact_day_token(part)
        if compact is None:
            # Do not retain a known prefix when any part is unknown.
            return frozenset()
        normalized.update(compact)
    return frozenset(normalized)


def meetings_conflict(first: MeetingInfo, second: MeetingInfo) -> bool:
    """Return whether two valid meetings overlap on a recognized day."""
    _validate_meeting(first, context="first meeting")
    _validate_meeting(second, context="second meeting")
    return _meeting_conflict(first, second, 0, 0) is not None


def sections_conflict(first: SectionInfo, second: SectionInfo) -> bool:
    """Return whether two distinct published sections have a known overlap."""
    _validate_section(first, context="first section")
    _validate_section(second, context="second section")
    if _section_key(first) == _section_key(second):
        raise ValueError("Cannot compare a selected section with itself.")
    return bool(_section_meeting_conflicts(first, second))


def selected_section_conflicts(
    sections: Iterable[SectionInfo],
) -> tuple[SectionConflict, ...]:
    """Return all conflicting section pairs in stable selection order.

    At most :data:`MAX_SELECTED_SECTIONS` distinct sections may be compared.
    Duplicate SIS section identifiers and malformed section/meeting objects are
    rejected before any result is returned.
    """
    selected = _validated_selection(sections)
    conflicts: list[SectionConflict] = []
    for first_index, first in enumerate(selected):
        for second_index in range(first_index + 1, len(selected)):
            second = selected[second_index]
            meeting_pairs = _section_meeting_conflicts(first, second)
            if meeting_pairs:
                conflicts.append(
                    SectionConflict(
                        first_index=first_index,
                        second_index=second_index,
                        first_section=first,
                        second_section=second,
                        meeting_conflicts=meeting_pairs,
                    )
                )
    return tuple(conflicts)


def selection_coverage(sections: Iterable[SectionInfo]) -> SelectionCoverage:
    """Describe known and unknown meeting coverage for a bounded selection."""
    selected = _validated_selection(sections)
    meeting_count = 0
    known_meeting_count = 0
    unknown_meeting_count = 0
    sections_without_meetings: list[str] = []
    for section in selected:
        if not section.meetings:
            sections_without_meetings.append(section.section_id)
            continue
        for meeting in section.meetings:
            meeting_count += 1
            if normalize_day_set(meeting.day_code):
                known_meeting_count += 1
            else:
                unknown_meeting_count += 1
    return SelectionCoverage(
        section_count=len(selected),
        meeting_count=meeting_count,
        known_meeting_count=known_meeting_count,
        unknown_meeting_count=unknown_meeting_count,
        sections_without_meetings=tuple(sections_without_meetings),
    )


def _parse_compact_day_token(raw: str) -> tuple[str, ...] | None:
    remaining = raw.casefold()
    if not remaining:
        return None
    parsed: list[str] = []
    while remaining:
        for token, canonical in _COMPACT_TOKENS:
            if remaining.startswith(token):
                parsed.append(canonical)
                remaining = remaining[len(token) :]
                break
        else:
            return None
    return tuple(parsed)


def _meeting_conflict(
    first: MeetingInfo,
    second: MeetingInfo,
    first_index: int,
    second_index: int,
) -> MeetingConflict | None:
    shared_days = normalize_day_set(first.day_code).intersection(
        normalize_day_set(second.day_code)
    )
    if not shared_days:
        return None
    overlap_start = max(first.start_minutes, second.start_minutes)
    overlap_end = min(first.end_minutes, second.end_minutes)
    # Half-open intervals make a meeting ending exactly when another starts
    # nonconflicting.
    if overlap_start >= overlap_end:
        return None
    return MeetingConflict(
        first_meeting_index=first_index,
        second_meeting_index=second_index,
        first_meeting=first,
        second_meeting=second,
        days=tuple(sorted(shared_days, key=_DAY_INDEX.__getitem__)),
        overlap_start_minutes=overlap_start,
        overlap_end_minutes=overlap_end,
    )


def _section_meeting_conflicts(
    first: SectionInfo, second: SectionInfo
) -> tuple[MeetingConflict, ...]:
    overlaps: list[MeetingConflict] = []
    for first_index, first_meeting in enumerate(first.meetings):
        for second_index, second_meeting in enumerate(second.meetings):
            overlap = _meeting_conflict(
                first_meeting, second_meeting, first_index, second_index
            )
            if overlap is not None:
                overlaps.append(overlap)
    return tuple(overlaps)


def _validated_selection(
    sections: Iterable[SectionInfo],
) -> tuple[SectionInfo, ...]:
    if isinstance(sections, (str, bytes)):
        raise TypeError("sections must be an iterable of SectionInfo objects")
    try:
        iterator = iter(sections)
    except TypeError as exc:
        raise TypeError("sections must be an iterable of SectionInfo objects") from exc

    selected: list[SectionInfo] = []
    seen: set[str] = set()
    for index, section in enumerate(iterator):
        if index >= MAX_SELECTED_SECTIONS:
            raise ValueError(
                f"Select at most {MAX_SELECTED_SECTIONS} sections for conflict checks."
            )
        _validate_section(section, context=f"section at index {index}")
        key = _section_key(section)
        if key in seen:
            raise ValueError(f"Duplicate selected section: {section.section_id}.")
        seen.add(key)
        selected.append(section)
    return tuple(selected)


def _validate_section(section: SectionInfo, *, context: str) -> None:
    if not isinstance(section, SectionInfo):
        raise TypeError(f"{context} must be a SectionInfo object")
    if not isinstance(section.section_id, str) or not section.section_id.strip():
        raise ValueError(f"{context} must have a non-empty section_id")
    if not isinstance(section.course_code, str) or not section.course_code.strip():
        raise ValueError(f"{context} must have a non-empty course_code")
    if not isinstance(section.meetings, tuple):
        raise TypeError(f"{context}.meetings must be a tuple of MeetingInfo objects")
    for meeting_index, meeting in enumerate(section.meetings):
        _validate_meeting(
            meeting, context=f"{context} meeting at index {meeting_index}"
        )


def _validate_meeting(meeting: MeetingInfo, *, context: str) -> None:
    if not isinstance(meeting, MeetingInfo):
        raise TypeError(f"{context} must be a MeetingInfo object")
    if not isinstance(meeting.day_code, str):
        raise TypeError(f"{context}.day_code must be text")
    for name, value in (
        ("start_minutes", meeting.start_minutes),
        ("end_minutes", meeting.end_minutes),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{context}.{name} must be an integer")
    if not (0 <= meeting.start_minutes < meeting.end_minutes <= 24 * 60):
        raise ValueError(
            f"{context} must have 0 <= start_minutes < end_minutes <= 1440"
        )


def _section_key(section: SectionInfo) -> str:
    return section.section_id.strip().casefold()


def _human_days(days: tuple[str, ...]) -> str:
    names = [_DAY_NAMES[day] for day in days]
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def _format_minutes(minutes: int) -> str:
    hour, minute = divmod(minutes, 60)
    suffix = "am" if hour < 12 else "pm"
    return f"{hour % 12 or 12}:{minute:02d}{suffix}"


__all__ = [
    "MAX_SELECTED_SECTIONS",
    "MeetingConflict",
    "SectionConflict",
    "SectionConflictPair",
    "SectionConflictRecord",
    "SelectionCoverage",
    "meetings_conflict",
    "normalize_day_set",
    "sections_conflict",
    "selected_section_conflicts",
    "selection_coverage",
]
