"""Bounded Schedule of Classes observations for planner evidence.

The CLI and the My plan Review step share this module. Lookups are always an
explicit course×term product with hard caps so CoursePilot never crawls USC.
"""

from __future__ import annotations

import io
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Hashable, Iterable, TextIO, TypeVar
from urllib.parse import urlencode

from usc_alarm.planner.offerings import (
    AcademicTerm,
    normalize_course_code,
    parse_term,
)
from usc_alarm.storage import Storage
from usc_alarm.usc_api import (
    USCAPIError,
    USCClient,
    USCCourseNotFound,
    USCRateLimited,
    normalize_course_code as normalize_usc_course_code,
)

logger = logging.getLogger(__name__)

MAX_TERMS = 12
MAX_COURSES = 64
MAX_LOOKUPS = 256
MAX_INPUT_LENGTH = 64
# Auto-refresh window for the plan Review step.
AUTO_EVIDENCE_HISTORY_TERMS = 5
AUTO_EVIDENCE_MAX_COURSES = 24
AUTO_EVIDENCE_COOLDOWN = timedelta(hours=12)

_T = TypeVar("_T", bound=Hashable)


class ImportInputError(ValueError):
    """Raised when an explicit import request is invalid or too large."""


@dataclass(frozen=True)
class ImportSummary:
    requested: int
    available: int
    unavailable: int
    failed: int

    @property
    def imported(self) -> int:
        return self.available + self.unavailable

    @property
    def complete(self) -> bool:
        return self.failed == 0


def _unique(values: Iterable[_T]) -> list[_T]:
    result: list[_T] = []
    seen: set[_T] = set()
    for value in values:
        if value not in seen:
            result.append(value)
            seen.add(value)
    return result


def _canonical_course_code(value: Any) -> str:
    """Match planner/storage course identity (``ECON 351``, not ``ECON-351``)."""
    return normalize_course_code(str(value or "").replace("-", " "))


def validate_request(
    raw_terms: Iterable[str], raw_courses: Iterable[str]
) -> tuple[list[AcademicTerm], list[str]]:
    """Validate, normalize, deduplicate, and bound an explicit request."""

    term_values = list(raw_terms)
    course_values = list(raw_courses)
    if not term_values:
        raise ImportInputError("At least one term is required.")
    if not course_values:
        raise ImportInputError("At least one course is required.")
    if len(term_values) > MAX_TERMS:
        raise ImportInputError(f"At most {MAX_TERMS} terms are allowed.")
    if len(course_values) > MAX_COURSES:
        raise ImportInputError(f"At most {MAX_COURSES} courses are allowed.")
    if any(len(str(value)) > MAX_INPUT_LENGTH for value in term_values + course_values):
        raise ImportInputError(
            f"Each term or course value must be at most {MAX_INPUT_LENGTH} characters."
        )

    try:
        terms = _unique([parse_term(value) for value in term_values])
    except ValueError as exc:
        raise ImportInputError(str(exc)) from exc
    try:
        courses = _unique([_canonical_course_code(value) for value in course_values])
    except ValueError as exc:
        raise ImportInputError(str(exc)) from exc

    lookups = len(terms) * len(courses)
    if lookups > MAX_LOOKUPS:
        raise ImportInputError(
            f"The request expands to {lookups} lookups; the limit is {MAX_LOOKUPS}."
        )
    return terms, courses


def evidence_terms_for_target(
    target_term: Any, *, history: int = AUTO_EVIDENCE_HISTORY_TERMS
) -> list[str]:
    """Return the target term plus a short history of prior seasons."""

    term = parse_term(target_term)
    terms = [term]
    current = term
    for _ in range(max(0, int(history))):
        current = current.previous()
        terms.append(current)
    return [row.code for row in terms]


def _source_url(client: USCClient, term: AcademicTerm, course_code: str) -> str:
    query = urlencode({"termCode": term.code, "courseCode": course_code})
    return f"{client.base_url}/api/Courses/Course?{query}"


def _distinct(values: Iterable[str | None]) -> list[str]:
    return _unique([str(value).strip() for value in values if str(value or "").strip()])


def import_observed_offerings(
    *,
    storage: Storage,
    client: USCClient,
    terms: Iterable[str],
    courses: Iterable[str],
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    skip: Iterable[tuple[int, str]] = (),
) -> ImportSummary:
    """Fetch and save explicit offering observations.

    ``skip`` lists (term_code, course) pairs that are already settled and
    must not be asked of USC again.

    Positive lookups are direct evidence. A negative lookup is saved only when
    USC's all-terms endpoint also recognizes the requested term. Failed or
    unverified lookups preserve any previous observation instead of turning an
    outage into false academic evidence.
    """

    normalized_terms, normalized_courses = validate_request(terms, courses)
    available = unavailable = failed = 0
    term_validation_attempted = False
    recognized_term_codes: set[int] = set()
    term_validation_error: str | None = None

    def negative_term_is_recognized(term: AcademicTerm) -> tuple[bool, str]:
        nonlocal term_validation_attempted, recognized_term_codes
        nonlocal term_validation_error
        if not term_validation_attempted:
            term_validation_attempted = True
            try:
                recognized_term_codes = {
                    int(info.term_code) for info in client.get_all_terms()
                }
            except Exception as exc:  # noqa: BLE001 - preserve prior evidence
                term_validation_error = str(exc) or type(exc).__name__

        if term_validation_error is not None:
            return (
                False,
                "USC's term list could not be fetched "
                f"({term_validation_error})",
            )
        if int(term.code) not in recognized_term_codes:
            return (
                False,
                f"term {term.code} was not present in USC's all-terms list",
            )
        return True, ""

    settled = {
        (int(term_code), _canonical_course_code(code)) for term_code, code in skip
    }
    pairs = [
        (term, course_code)
        for term in normalized_terms
        for course_code in normalized_courses
        if (int(term.code), _canonical_course_code(course_code)) not in settled
    ]
    for index, (term, course_code) in enumerate(pairs):
        label = f"{term.label} {course_code}"
        api_course_code = normalize_usc_course_code(course_code)
        course_not_found = False
        try:
            sections = client.get_sections(int(term.code), api_course_code)
        except USCCourseNotFound:
            sections = []
            course_not_found = True
        except USCRateLimited as exc:
            # Every further request would be refused without being sent;
            # stop and keep what was gathered.
            failed += len(pairs) - index
            print(
                f"ERROR {label}: {exc}; stopped, {len(pairs) - index} "
                "lookups not attempted.",
                file=stderr,
            )
            break
        except (USCAPIError, ValueError) as exc:
            failed += 1
            print(
                f"ERROR {label}: {exc}; no offering record was written.",
                file=stderr,
            )
            continue

        active_sections = [
            section for section in sections if not section.is_cancelled
        ]
        if not active_sections:
            term_recognized, reason = negative_term_is_recognized(term)
            if not term_recognized:
                failed += 1
                print(
                    f"ERROR {label}: {reason}; no negative offering record "
                    "was written.",
                    file=stderr,
                )
                continue
            storage.save_course_offering(
                course_code=course_code,
                term_code=int(term.code),
                season=term.season_name,
                year=term.year,
                offered=False,
                section_count=0,
                instructors=[],
                schedules=[],
                has_d_clearance=False,
                units=None,
                source_url=_source_url(client, term, api_course_code),
                import_complete=True,
            )
            unavailable += 1
            if course_not_found:
                detail = (
                    "USC reported that the course was not found for this "
                    "recognized term."
                )
            else:
                detail = (
                    "the successful lookup returned no non-cancelled sections."
                )
            print(f"UNAVAILABLE {label}: {detail}", file=stdout)
            continue

        instructors = _distinct(
            instructor
            for section in active_sections
            for instructor in section.instructors
        )
        schedules = _distinct(
            section.schedule_text for section in active_sections
        )
        units_seen = _distinct(section.units for section in active_sections)
        units = (
            units_seen[0]
            if len(units_seen) == 1
            else " / ".join(units_seen) or None
        )

        storage.save_course_offering(
            course_code=course_code,
            term_code=int(term.code),
            season=term.season_name,
            year=term.year,
            offered=True,
            section_count=len(active_sections),
            instructors=instructors,
            schedules=schedules,
            has_d_clearance=any(
                section.has_d_clearance for section in active_sections
            ),
            units=units,
            source_url=_source_url(client, term, api_course_code),
            import_complete=True,
        )
        available += 1
        suffix = "section" if len(active_sections) == 1 else "sections"
        print(
            f"IMPORTED {label}: {len(active_sections)} active {suffix}.",
            file=stdout,
        )

    summary = ImportSummary(
        requested=len(pairs),
        available=available,
        unavailable=unavailable,
        failed=failed,
    )
    print(
        "Summary: "
        f"{summary.available} available, {summary.unavailable} unavailable, "
        f"{summary.failed} failed, {summary.requested} requested.",
        file=stdout,
    )
    return summary


def _settled_pairs(
    client: USCClient, existing: Iterable[dict[str, Any]]
) -> set[tuple[int, str]]:
    """Recorded (term, course) observations for terms USC has archived.

    A term older than every term USC still publishes cannot change, so its
    recorded answer is final and is never fetched again. If the term list is
    unavailable, nothing counts as settled.
    """
    try:
        active = [int(t.term_code) for t in client.get_active_terms()]
    except (USCAPIError, ValueError, TypeError):
        return set()
    if not active:
        return set()
    oldest_active = min(active)
    return {
        (int(row["term_code"]), _canonical_course_code(row["course_code"]))
        for row in existing
        if row.get("course_code") and int(row["term_code"]) < oldest_active
    }


def refresh_plan_offering_evidence(
    *,
    storage: Storage,
    client: USCClient,
    target_term: Any,
    course_codes: Iterable[str],
    force: bool = False,
    preferences: dict[str, Any] | None = None,
) -> tuple[ImportSummary | None, dict[str, Any]]:
    """Refresh schedule evidence for planned courses when stale or missing.

    Automatic refreshes only look up courses that still have no offering rows,
    so manually imported or previously gathered history is not overwritten.
    ``force=True`` (Refresh schedule evidence) rechecks every planned course.

    Returns ``(summary, updated_preferences)``. ``summary`` is ``None`` when
    nothing needed refreshing.
    """

    prefs = dict(preferences or {})
    codes = [
        _canonical_course_code(code)
        for code in course_codes
        if str(code or "").strip()
    ]
    codes = _unique(codes)[:AUTO_EVIDENCE_MAX_COURSES]
    if not codes:
        return None, prefs

    existing = storage.get_course_offerings(codes)
    known_codes = {
        str(row.get("course_code") or "")
        for row in existing
        if row.get("course_code")
    }
    if force:
        refresh_codes = codes
    else:
        refresh_codes = [code for code in codes if code not in known_codes]
        if not refresh_codes:
            return None, prefs
        now = datetime.now(timezone.utc)
        last_raw = str(prefs.get("offering_evidence_refreshed_at") or "").strip()
        if last_raw:
            try:
                last = datetime.fromisoformat(last_raw)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if now - last < AUTO_EVIDENCE_COOLDOWN:
                    return None, prefs
            except ValueError:
                pass

    terms = evidence_terms_for_target(target_term)
    sink = io.StringIO()
    try:
        summary = import_observed_offerings(
            storage=storage,
            client=client,
            terms=terms,
            courses=refresh_codes,
            stdout=sink,
            stderr=sink,
            skip=_settled_pairs(client, existing),
        )
    except ImportInputError:
        logger.exception("Plan offering evidence request was invalid")
        raise
    prefs["offering_evidence_refreshed_at"] = datetime.now(timezone.utc).isoformat()
    prefs["offering_evidence_last_summary"] = {
        "available": summary.available,
        "unavailable": summary.unavailable,
        "failed": summary.failed,
        "requested": summary.requested,
        "course_count": len(refresh_codes),
        "term_count": len(terms),
    }
    return summary, prefs
