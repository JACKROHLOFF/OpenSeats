"""Deterministic ranking for sections already published by USC.

Ranking never predicts instructors or fetches anything over the network; it
only orders the supplied section snapshot using preferences the current user
explicitly saved, and retains every supplied section. Instructor display rows
may include Rate My Professors ratings, but only from the local cache.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from ..usc_api import SectionInfo


RMP_SEARCH_URL = "https://www.ratemyprofessors.com/search/professors"


@dataclass(frozen=True)
class RankedSection:
    """One published section plus the facts that affected its position."""

    section: SectionInfo
    instructor_preference: str
    preference_importance: str | None
    matched_instructors: tuple[str, ...]
    rmp_search_urls: tuple[str, ...]
    flags: tuple[str, ...]
    reasons: tuple[str, ...]
    original_index: int


@dataclass(frozen=True)
class _NamedPreference:
    name: str
    preference: str
    importance: str


def build_rmp_search_url(instructor_name: str) -> str:
    """Build an outbound Rate My Professors name-search URL.

    The function creates a normal user-facing link. It does not call, scrape,
    or otherwise inspect Rate My Professors.
    """
    if not isinstance(instructor_name, str) or not _name_tokens(instructor_name):
        raise ValueError("An instructor name is required for the search link.")
    return f"{RMP_SEARCH_URL}?{urlencode({'q': instructor_name.strip()})}"


def instructor_rating_rows(
    instructors: Sequence[str],
    cached_rating: Any,
) -> list[dict[str, Any]]:
    """Build display rows for instructor names with cached RMP ratings.

    ``cached_rating`` is a callable (name -> ProfessorRating | None) that must
    not perform network requests; missing entries get a search link and a
    ``needs_lookup`` marker so the page can fill them in asynchronously.
    """
    rows: list[dict[str, Any]] = []
    for name in instructors:
        display = " ".join((name or "").split())
        if not display or display.casefold() in {"tba", "staff", "none"}:
            continue
        try:
            search_url = build_rmp_search_url(display)
        except ValueError:
            continue
        rating = None
        try:
            rating = cached_rating(display)
        except Exception:  # noqa: BLE001 - display must never break the page
            rating = None
        if rating is not None and rating.overall_rating is not None:
            rows.append({
                "name": display,
                "url": rating.profile_url or search_url,
                "rating_label": f"{rating.overall_rating:.1f}/5",
                "rating_detail": (
                    f"{rating.total_ratings} ratings"
                    if rating.total_ratings
                    else None
                ),
                "needs_lookup": False,
            })
        else:
            rows.append({
                "name": display,
                "url": search_url,
                "rating_label": None,
                "rating_detail": None,
                "needs_lookup": True,
            })
    return rows


def rank_published_sections(
    sections: Sequence[SectionInfo],
    preferences: Mapping[str, Any] | Any,
) -> list[RankedSection]:
    """Order a published USC section snapshot without dropping any rows.

    Ranking is lexicographic and intentionally conservative: cancelled rows
    are last; explicit instructor choices form the next ranking band; enabled
    time preferences, D-clearance, and unavailable seats then break ties. The
    original API order is the final tie-breaker.
    """
    named_preferences = _collect_named_preferences(preferences)
    avoid_early = _truthy(_value(preferences, "avoid_early"))
    avoid_evening = _truthy(_value(preferences, "avoid_evening"))
    avoid_friday = _truthy(_value(preferences, "avoid_friday"))

    ranked: list[tuple[tuple[int, ...], RankedSection]] = []
    for original_index, section in enumerate(sections):
        preference, importance, matched = _section_instructor_preference(
            section, named_preferences
        )
        preference_band = {
            ("preferred", "important"): 0,
            ("preferred", "optional"): 1,
            ("neutral", None): 2,
            ("avoid", "optional"): 3,
            ("avoid", "important"): 4,
        }[(preference, importance)]

        early = avoid_early and any(
            meeting.start_minutes < 9 * 60 for meeting in section.meetings
        )
        evening = avoid_evening and any(
            meeting.start_minutes >= 17 * 60 for meeting in section.meetings
        )
        friday = avoid_friday and any(
            _day_code_has_friday(meeting.day_code) for meeting in section.meetings
        )
        no_seat_capacity = section.total_seats <= 0
        full = section.is_full or (
            section.total_seats > 0
            and section.registered_seats >= section.total_seats
        )
        seat_penalty = no_seat_capacity or full

        flags: list[str] = []
        reasons: list[str] = []
        if preference != "neutral":
            flags.extend((f"{preference}_instructor", f"{importance}_preference"))
            matched_label = _human_join(matched)
            reasons.append(
                f"{importance.capitalize()} {preference} preference matches "
                f"{matched_label}."
            )
        if not section.meetings:
            flags.append("meeting_time_unknown")
            reasons.append("Meeting time is TBA; time preferences were not guessed.")
        if early:
            flags.append("early")
            reasons.append("Starts before 9:00am, which you asked to avoid.")
        if evening:
            flags.append("evening")
            reasons.append("Starts at or after 5:00pm, which you asked to avoid.")
        if friday:
            flags.append("friday")
            reasons.append("Meets on Friday, which you asked to avoid.")
        if section.has_d_clearance:
            flags.append("d_clearance")
            reasons.append("Requires D-clearance.")
        if no_seat_capacity:
            flags.append("no_seat_capacity")
            reasons.append("USC reports no positive seat capacity.")
        elif full:
            flags.append("full")
            reasons.append("No seats are currently available.")
        if section.is_cancelled:
            flags.append("cancelled")
            reasons.append("USC marks this section cancelled.")

        sort_key = (
            int(section.is_cancelled),
            preference_band,
            int(early),
            int(evening),
            int(friday),
            int(section.has_d_clearance),
            int(seat_penalty),
            original_index,
        )
        ranked.append(
            (
                sort_key,
                RankedSection(
                    section=section,
                    instructor_preference=preference,
                    preference_importance=importance,
                    matched_instructors=matched,
                    rmp_search_urls=tuple(
                        build_rmp_search_url(name) if _name_tokens(name) else ""
                        for name in section.instructors
                    ),
                    flags=tuple(flags),
                    reasons=tuple(reasons),
                    original_index=original_index,
                ),
            )
        )

    ranked.sort(key=lambda item: item[0])
    return [row for _, row in ranked]


def _collect_named_preferences(
    preferences: Mapping[str, Any] | Any,
) -> tuple[_NamedPreference, ...]:
    choices: list[_NamedPreference] = []
    for name in _split_profile_names(_value(preferences, "preferred_instructors")):
        choices.append(_NamedPreference(name, "preferred", "optional"))
    for name in _split_profile_names(_value(preferences, "avoid_instructors")):
        choices.append(_NamedPreference(name, "avoid", "optional"))
    return tuple(choices)


def _section_instructor_preference(
    section: SectionInfo,
    choices: Sequence[_NamedPreference],
) -> tuple[str, str | None, tuple[str, ...]]:
    matches: list[tuple[_NamedPreference, str]] = []
    for choice in choices:
        for actual_name in section.instructors:
            if _name_matches(choice.name, actual_name):
                matches.append((choice, actual_name))

    avoid = [(choice, name) for choice, name in matches if choice.preference == "avoid"]
    if avoid:
        importance = (
            "important"
            if any(choice.importance == "important" for choice, _ in avoid)
            else "optional"
        )
        return "avoid", importance, _unique_names(name for _, name in avoid)

    preferred = [
        (choice, name) for choice, name in matches if choice.preference == "preferred"
    ]
    if preferred:
        importance = (
            "important"
            if any(choice.importance == "important" for choice, _ in preferred)
            else "optional"
        )
        return "preferred", importance, _unique_names(name for _, name in preferred)
    return "neutral", None, ()


def _split_profile_names(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        values = re.split(r"[,;\n]+", raw)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        values = [str(item) for item in raw]
    else:
        return ()
    return tuple(value.strip() for value in values if _name_tokens(value.strip()))


def _name_tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))


def _name_matches(wanted: str, actual: str) -> bool:
    wanted_tokens = set(_name_tokens(wanted))
    actual_tokens = set(_name_tokens(actual))
    return bool(wanted_tokens) and wanted_tokens.issubset(actual_tokens)


def _day_code_has_friday(day_code: str) -> bool:
    value = day_code.casefold()
    if "friday" in value:
        return True
    tokens = [token for token in re.split(r"[\s/,;-]+", value) if token]
    if any(token in {"f", "fri"} for token in tokens):
        return True
    # USC also emits compact codes such as MWF and TTh.
    return len(tokens) == 1 and "f" in tokens[0]


def _value(source: Mapping[str, Any] | Any, key: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(key)
    try:
        keys = source.keys()
    except (AttributeError, TypeError):
        return getattr(source, key, None)
    if key in keys:
        return source[key]
    return getattr(source, key, None)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "on"}
    return bool(value)


def _unique_names(names: Any) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if key not in seen:
            result.append(name)
            seen.add(key)
    return tuple(result)


def _human_join(values: Sequence[str]) -> str:
    if len(values) < 2:
        return values[0] if values else "an instructor"
    if len(values) == 2:
        return f"{values[0]} and {values[1]}"
    return f"{', '.join(values[:-1])}, and {values[-1]}"


__all__ = [
    "RankedSection",
    "build_rmp_search_url",
    "rank_published_sections",
]
