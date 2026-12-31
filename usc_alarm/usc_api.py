"""Thin client for the public classes.usc.edu JSON API."""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://classes.usc.edu"
USER_AGENT = (
    "Mozilla/5.0 (compatible; USCClassAlarm/1.0; +https://github.com/JACKROHLOFF/OpenSeats)"
)
# USC answers 99% of requests within 2.5 s. The rest mostly hang: in the
# Nov 2026 audit 0.5% of requests ran into the 10 s read timeout while only
# 0.15% finished between 5 and 10 s, and those stalls held about 4 polls an
# hour past 10 s, delaying every seat alert behind them. A fresh retry almost
# always answers in under a second, so give up on a stalled read after 5 s:
# at most 11 s per course, and the next poll, 15 s later, tries again.
DEFAULT_TIMEOUT = (5, 5)  # connect, read (seconds)
MAX_RETRIES = 2
# The poller makes one short try per course and returns to any that stalled at
# the end of the pass. In the same audit 99.7% of answers took under 2.5 s, and
# an immediate retry of a stalled request stalled again 46% of the time, so
# waiting on the spot held up every other course for up to 11 s for nothing.
QUICK_TIMEOUT = (3, 3)
# classes.usc.edu sits behind Cloudflare. Keep traffic unremarkable: never
# two requests closer together than this, from any thread of this process.
MIN_REQUEST_GAP_SECONDS = 0.25
# A 403/429 means "slow down". Go fully quiet for the server's Retry-After
# (or this default), doubling for each block in a row, up to the cap.
RATE_LIMIT_DEFAULT_SECONDS = 120
RATE_LIMIT_MAX_SECONDS = 30 * 60
RATE_LIMIT_STATUSES = frozenset({403, 429})
# The term list changes a few times a year; pages that need it reuse it.
TERMS_CACHE_SECONDS = 10 * 60
SECTIONS_CACHE_ENTRIES = 256


class USCAPIError(Exception):
    """Raised when the USC API returns an error or is unreachable."""


class USCCourseNotFound(USCAPIError):
    """Raised when USC definitively reports that a requested course is absent."""


class USCClientError(USCAPIError):
    """USC rejected the request itself (a 4xx other than 404/403/429)."""


class USCBadReply(USCClientError):
    """USC answered, but not with anything that can be read as a course."""


class USCRateLimited(USCAPIError):
    """USC (Cloudflare) asked us to slow down; no request is sent until
    ``retry_after`` seconds have passed."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - time.time())


@dataclass(frozen=True)
class MeetingInfo:
    """A meeting with a verified day code and minute-precision time range."""

    day_code: str
    start_minutes: int
    end_minutes: int


@dataclass(frozen=True)
class SectionInfo:
    section_id: str
    course_code: str
    course_name: str
    registered_seats: int
    total_seats: int
    is_cancelled: bool
    is_full: bool
    link_code: str | None
    section_type: str | None
    schedule_text: str
    units: str | None
    instructors: list[str]
    has_d_clearance: bool
    # Keep this last and defaulted so older callers that construct SectionInfo
    # directly remain source-compatible.
    meetings: tuple[MeetingInfo, ...] = ()

    @property
    def is_open(self) -> bool:
        return (
            not self.is_cancelled
            and self.total_seats > 0
            and self.registered_seats < self.total_seats
        )

    @property
    def seats_available(self) -> int:
        if self.is_cancelled or self.total_seats <= 0:
            return 0
        return max(0, self.total_seats - self.registered_seats)


@dataclass(frozen=True)
class TermInfo:
    term_code: int
    season: str
    year: int
    status: str

    @property
    def label(self) -> str:
        return f"{self.season} {self.year} ({self.term_code})"


def _format_time(value: str | None) -> str:
    """Convert 24h '14:00' to '2:00pm'."""
    if not value:
        return ""
    try:
        hour_str, minute = value.split(":")
        hour = int(hour_str)
    except ValueError:
        return value
    suffix = "am" if hour < 12 else "pm"
    return f"{hour % 12 or 12}:{minute}{suffix}"


def _format_schedule(entries: list[dict[str, Any]] | None) -> str:
    parts = []
    for entry in entries or []:
        days = entry.get("dayCode") or "/".join(entry.get("days") or [])
        start = _format_time(entry.get("startTime"))
        end = _format_time(entry.get("endTime"))
        if days and start and end:
            parts.append(f"{days} {start}\u2013{end}")
        elif days:
            parts.append(days)
    return "; ".join(parts) if parts else "TBA"


_TIME_RE = re.compile(r"^(\d{1,2}):([0-5]\d)$")
_DAY_CODE_RE = re.compile(r"^[A-Za-z]+(?:[ /,-][A-Za-z]+)*$")
_DAY_NAMES = {
    "m", "mon", "monday",
    "t", "tu", "tue", "tues", "tuesday",
    "w", "wed", "wednesday",
    "h", "r", "th", "thu", "thur", "thurs", "thursday",
    "f", "fri", "friday",
    "s", "sa", "sat", "saturday",
    "u", "su", "sun", "sunday",
}
_COMPACT_DAY_CODE_RE = re.compile(r"^[mtwhfrsu]+$", re.IGNORECASE)


def _minutes_after_midnight(value: Any) -> int | None:
    """Parse a USC ``HH:MM`` value without guessing at malformed times."""
    if not isinstance(value, str):
        return None
    match = _TIME_RE.fullmatch(value.strip())
    if not match:
        return None
    hour = int(match.group(1))
    if hour > 23:
        return None
    return hour * 60 + int(match.group(2))


def _meeting_day_code(entry: dict[str, Any]) -> str | None:
    raw = entry.get("dayCode")
    if not raw:
        days = entry.get("days")
        if not isinstance(days, list) or not days:
            return None
        if not all(isinstance(day, str) and day.strip() for day in days):
            return None
        raw = "/".join(day.strip() for day in days)
    if not isinstance(raw, str):
        return None
    day_code = raw.strip()
    if not day_code or not _DAY_CODE_RE.fullmatch(day_code):
        return None
    parts = [part for part in re.split(r"[ /,-]+", day_code) if part]
    if not parts or not all(
        part.casefold() in _DAY_NAMES or _COMPACT_DAY_CODE_RE.fullmatch(part)
        for part in parts
    ):
        return None
    return day_code


def _parse_meetings(entries: Any) -> tuple[MeetingInfo, ...]:
    """Preserve only complete, internally consistent USC meeting entries."""
    if not isinstance(entries, list):
        return ()
    meetings: list[MeetingInfo] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        day_code = _meeting_day_code(entry)
        start = _minutes_after_midnight(entry.get("startTime"))
        end = _minutes_after_midnight(entry.get("endTime"))
        if day_code is None or start is None or end is None or end <= start:
            continue
        meetings.append(MeetingInfo(day_code, start, end))
    return tuple(meetings)


def normalize_course_code(raw: str) -> str:
    """Convert 'ECON 203' or 'econ203' to 'ECON-203'."""
    cleaned = raw.strip().upper()
    cleaned = re.sub(r"\s+", "-", cleaned)
    cleaned = re.sub(r"-+", "-", cleaned)
    match = re.match(r"^([A-Z]{2,10})-?(\d+[A-Z]?)$", cleaned)
    if not match:
        raise ValueError(f"Invalid course code: {raw!r}. Use format like ECON 203.")
    return f"{match.group(1)}-{match.group(2)}"


def _search_tokens(raw: str) -> list[str]:
    """Split a free-text query into lowercase alphanumeric tokens."""
    return [tok for tok in re.split(r"[^a-z0-9]+", raw.strip().lower()) if tok]


def matches_instructor_query(query: str, instructors: list[str]) -> bool:
    """True when every query token appears in some instructor's name.

    Tokens may be in any order and need only be substrings of the name, so
    "example", "lee example", and "Example Lee" all match "Lee Example". An empty
    query matches everything.
    """
    tokens = _search_tokens(query)
    if not tokens:
        return True
    if not instructors:
        return False
    for name in instructors:
        haystack = name.lower()
        if all(token in haystack for token in tokens):
            return True
    # Allow tokens split across co-instructors ("Smith Jones").
    joined = " ".join(instructors).lower()
    return all(token in joined for token in tokens)


def matches_section_query(query: str, section_id: str) -> bool:
    """True when the section id equals or contains the query digits/text."""
    needle = query.strip().lower()
    if not needle:
        return True
    return needle in str(section_id).strip().lower()


def filter_sections(
    sections: list[SectionInfo],
    *,
    section_query: str = "",
    instructor_query: str = "",
) -> list[SectionInfo]:
    """Apply optional section-id and instructor filters (AND)."""
    section_query = (section_query or "").strip()
    instructor_query = (instructor_query or "").strip()
    if not section_query and not instructor_query:
        return list(sections)
    return [
        section
        for section in sections
        if matches_section_query(section_query, section.section_id)
        and matches_instructor_query(instructor_query, section.instructors)
    ]


def _parse_section(
    section: dict[str, Any], course_code: str, course_name: str
) -> SectionInfo:
    schedule = section.get("schedule")
    schedule = [
        e for e in (schedule if isinstance(schedule, list) else [])
        if isinstance(e, dict)
    ]
    people = section.get("instructors")
    names = [
        f"{i.get('firstName') or ''} {i.get('lastName') or ''}".strip()
        for i in (people if isinstance(people, list) else [])
        if isinstance(i, dict)
    ]
    units = section.get("units")
    units = units if isinstance(units, list) else [units] if units else []
    try:
        schedule_text = _format_schedule(schedule)
    except (TypeError, AttributeError, ValueError):
        schedule_text = "TBA"
    return SectionInfo(
        section_id=str(section.get("sisSectionId") or ""),
        course_code=course_code,
        course_name=course_name,
        registered_seats=int(section.get("registeredSeats") or 0),
        total_seats=int(section.get("totalSeats") or 0),
        is_cancelled=bool(section.get("isCancelled")),
        is_full=bool(section.get("isFull")),
        link_code=section.get("linkCode"),
        section_type=section.get("rnrMode"),
        schedule_text=schedule_text,
        units=", ".join(str(u) for u in units) or None,
        instructors=[name for name in names if name],
        has_d_clearance=bool(section.get("hasDClearance")),
        meetings=_parse_meetings(schedule),
    )


class USCClient:
    def __init__(
        self,
        base_url: str = BASE_URL,
        timeout: float | tuple[float, float] = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.session.headers.setdefault("Accept", "application/json")
        self.min_request_gap = MIN_REQUEST_GAP_SECONDS
        self._lock = threading.Lock()
        self._next_request_at = 0.0
        self._blocked_until = 0.0
        self._blocks_in_a_row = 0
        self._terms_cache: dict[str, tuple[float, list[TermInfo]]] = {}
        # Courses whose last reply had sections that couldn't be read.
        self.partly_unreadable: set[tuple[int, str]] = set()
        # (term, course) → (fingerprint of the reply, what it parsed to).
        self._parsed: dict[tuple[int, str], tuple[bytes, list[SectionInfo]]] = {}
        # (term, course) → (fetched_at, sections or the not-found error)
        self._sections_cache: dict[
            tuple[int, str], tuple[float, list[SectionInfo] | USCCourseNotFound]
        ] = {}

    # ------------------------------------------------------------ politeness

    def cooldown_remaining(self) -> float:
        """Seconds until USC may be asked again after a rate limit."""
        return max(0.0, self._blocked_until - time.monotonic())

    def _wait_turn(self) -> None:
        """Block until this process may send its next request."""
        remaining = self.cooldown_remaining()
        if remaining > 0:
            raise USCRateLimited(
                f"USC asked us to slow down; waiting {remaining:.0f}s more",
                remaining,
            )
        with self._lock:
            now = time.monotonic()
            wait = self._next_request_at - now
            self._next_request_at = max(now, self._next_request_at) + (
                self.min_request_gap
            )
        if wait > 0:
            time.sleep(wait)

    def _note_rate_limited(self, response: Any, path: str) -> USCRateLimited:
        headers = getattr(response, "headers", None) or {}
        asked = _retry_after_seconds(headers.get("Retry-After"))
        with self._lock:
            self._blocks_in_a_row += 1
            backoff = RATE_LIMIT_DEFAULT_SECONDS * 2 ** (self._blocks_in_a_row - 1)
            delay = min(
                RATE_LIMIT_MAX_SECONDS,
                max(asked or 0.0, backoff),
            )
            self._blocked_until = time.monotonic() + delay
        return USCRateLimited(
            f"USC returned {response.status_code} for {path}; "
            f"pausing requests for {delay:.0f}s",
            delay,
        )

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        definitive_absence: USCCourseNotFound | None = None,
        attempts: int = MAX_RETRIES,
        timeout: float | tuple[float, float] | None = None,
        decode: Callable[[Any], Any] | None = None,
    ) -> Any:
        """Fetch JSON, optionally recognizing endpoint-specific absence.

        The generic terms endpoints legitimately use empty responses, while a
        404, 204, or empty successful response from the single-course endpoint
        is definitive absence.  Callers opt into that narrower interpretation
        so transient and malformed responses never become negative evidence.
        """
        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(attempts):
            self._wait_turn()
            try:
                response = self.session.get(
                    url, params=params, timeout=timeout or self.timeout
                )
                if response.status_code in RATE_LIMIT_STATUSES or (
                    response.status_code == 503
                    and (getattr(response, "headers", None) or {}).get(
                        "Retry-After"
                    )
                ):
                    raise self._note_rate_limited(response, path)
                if 400 <= response.status_code < 500 and response.status_code != 404:
                    # A client error will not change on retry.
                    raise USCClientError(
                        f"USC API error {response.status_code} for {path}"
                    )
                self._blocks_in_a_row = 0
                if response.status_code >= 500:
                    raise USCAPIError(
                        f"USC API server error {response.status_code} for {path}"
                    )
                if response.status_code == 404:
                    if definitive_absence is not None:
                        raise definitive_absence
                    raise USCAPIError(f"Not found: {path} with {params}")
                response.raise_for_status()
                if response.status_code == 204 or (
                    200 <= response.status_code < 300 and not response.content
                ):
                    if definitive_absence is not None:
                        raise definitive_absence
                    return None
                return decode(response) if decode else response.json()
            except (USCCourseNotFound, USCRateLimited, USCClientError):
                # A definitive absence, a request to slow down, or a client
                # error: repeating the same request cannot help.
                raise
            except (requests.RequestException, USCAPIError) as exc:
                last_error = exc
                if attempt < attempts - 1:
                    time.sleep(2**attempt)

        raise USCAPIError(
            f"Failed after {attempts} attempt{'' if attempts == 1 else 's'}: "
            f"{last_error}"
        ) from last_error

    @staticmethod
    def _parse_terms(data: Any) -> list[TermInfo]:
        terms: list[TermInfo] = []
        for item in data or []:
            term = item.get("term") or {}
            code = item.get("termCode") or term.get("termCode")
            if code is None:
                continue
            terms.append(
                TermInfo(
                    term_code=int(code),
                    season=str(item.get("season") or item.get("seasonName") or ""),
                    year=int(item.get("year") or term.get("year") or 0),
                    status=str(item.get("status") or ""),
                )
            )
        return sorted(terms, key=lambda t: t.term_code, reverse=True)

    def _cached_terms(self, path: str) -> list[TermInfo]:
        hit = self._terms_cache.get(path)
        if hit is not None and time.monotonic() - hit[0] < TERMS_CACHE_SECONDS:
            return list(hit[1])
        terms = self._parse_terms(self._get(path))
        self._terms_cache[path] = (time.monotonic(), terms)
        return list(terms)

    def get_active_terms(self) -> list[TermInfo]:
        return self._cached_terms("/api/Terms/Active")

    def get_all_terms(self) -> list[TermInfo]:
        """Return USC's archived and active schedule terms.

        The schedule API is undocumented, so callers should cache this result
        and degrade gracefully if its schema or availability changes.
        """
        return self._cached_terms("/api/Terms/All")

    def _get_course(
        self, term_code: int, normalized: str, **request: Any
    ) -> Any:
        return self._get(
            "/api/Courses/Course",
            params={"termCode": term_code, "courseCode": normalized},
            definitive_absence=USCCourseNotFound(
                f"Course {normalized} not found for term {term_code}"
            ),
            **request,
        )

    def get_course(self, term_code: int, course_code: str) -> dict[str, Any]:
        normalized = normalize_course_code(course_code)
        course = self._get_course(term_code, normalized)
        if not isinstance(course, dict):
            raise USCAPIError(
                f"Unexpected course response for {normalized} in term {term_code}"
            )
        return course

    def get_sections_cached(
        self, term_code: int, course_code: str, max_age: float
    ) -> list[SectionInfo]:
        """Like ``get_sections``, but reuse a listing fetched in the last
        ``max_age`` seconds (by a page view or the poller). For pages only:
        the poller always asks USC directly."""
        key = (int(term_code), normalize_course_code(course_code))
        hit = self._sections_cache.get(key)
        if hit is not None and time.monotonic() - hit[0] < max_age:
            if isinstance(hit[1], USCCourseNotFound):
                raise hit[1]
            return list(hit[1])
        return self.get_sections(term_code, course_code)

    def _remember_sections(
        self,
        key: tuple[int, str],
        value: list[SectionInfo] | USCCourseNotFound,
    ) -> None:
        with self._lock:
            cache = self._sections_cache
            cache.pop(key, None)
            cache[key] = (time.monotonic(), value)
            while len(cache) > SECTIONS_CACHE_ENTRIES:
                cache.pop(next(iter(cache)))

    def get_sections(
        self, term_code: int, course_code: str, **request: Any
    ) -> list[SectionInfo]:
        """A fresh listing. ``request`` may set ``attempts`` and ``timeout``."""
        key = (int(term_code), normalize_course_code(course_code))
        try:
            sections = self._fetch_sections(term_code, course_code, **request)
        except USCCourseNotFound as exc:
            self._remember_sections(key, exc)
            raise
        self._remember_sections(key, sections)
        return list(sections)

    def _fetch_sections(
        self, term_code: int, course_code: str, **request: Any
    ) -> list[SectionInfo]:
        """Fetch and parse, or reuse the last parse when USC's reply is the
        same byte for byte, as it nearly always is from one check to the next.
        The same section objects come back then, so callers can compare cheaply.
        """
        normalized = normalize_course_code(course_code)
        key = (int(term_code), normalized)

        def decode(response: Any) -> list[SectionInfo]:
            body = hashlib.blake2b(response.content, digest_size=16).digest()
            last = self._parsed.get(key)
            if last is not None and last[0] == body:
                return last[1]
            course = response.json()
            try:
                sections, unreadable = self._parse_sections(
                    course, normalized, previous=last[1] if last else []
                )
            except Exception as exc:
                # Whatever shape this is, it is this course's problem only.
                raise USCBadReply(
                    f"Unexpected course response for {normalized} "
                    f"in term {term_code} ({type(exc).__name__})"
                ) from exc
            with self._lock:
                (self.partly_unreadable.add if unreadable
                 else self.partly_unreadable.discard)(key)
                self._parsed.pop(key, None)
                self._parsed[key] = (body, sections)
                while len(self._parsed) > SECTIONS_CACHE_ENTRIES:
                    self._parsed.pop(next(iter(self._parsed)))
            return sections

        return self._get_course(term_code, normalized, decode=decode, **request)

    @staticmethod
    def _parse_sections(
        course: dict[str, Any], normalized: str,
        previous: list[SectionInfo] | tuple[SectionInfo, ...] = (),
    ) -> tuple[list[SectionInfo], int]:
        """Parse every section that can be, and count those that can't. Seats
        must make sense; anything else malformed is just left blank."""
        course_name = str(course.get("fullCourseName") or normalized)
        rows = course.get("sections") or []
        if not isinstance(rows, list):
            raise TypeError("sections is not a list")
        sections: list[SectionInfo] = []
        unreadable = 0
        for row in rows:
            try:
                sections.append(_parse_section(row, normalized, course_name))
            except Exception:
                unreadable += 1
                # Not the same as gone from the schedule: keep what we last
                # knew, so nobody is told the section was dropped.
                sid = str(row.get("sisSectionId")) if isinstance(row, dict) else ""
                sections.extend(s for s in previous if s.section_id == sid)
        if unreadable:
            logger.warning(
                "%d of %d sections of %s unreadable",
                unreadable, len(rows), normalized,
            )
            if not sections:
                raise ValueError("no readable sections")
        return sections, unreadable

    def get_section(
        self,
        term_code: int,
        course_code: str,
        section_id: str,
        *,
        max_age: float = 0,
    ) -> SectionInfo | None:
        sections = (
            self.get_sections_cached(term_code, course_code, max_age)
            if max_age > 0
            else self.get_sections(term_code, course_code)
        )
        for section in sections:
            if section.section_id == str(section_id):
                return section
        return None


# Page views may reuse a listing this fresh instead of asking USC again.
PAGE_CACHE_SECONDS = 20


def page_sections(
    client: Any, term_code: int, course_code: str, max_age: float = PAGE_CACHE_SECONDS
) -> list[SectionInfo]:
    """Sections for a page view, reusing a recent fetch when the client can."""
    cached = getattr(client, "get_sections_cached", None)
    if cached is not None:
        return cached(term_code, course_code, max_age)
    return client.get_sections(term_code, course_code)


def page_section(
    client: Any,
    term_code: int,
    course_code: str,
    section_id: str,
    max_age: float = PAGE_CACHE_SECONDS,
) -> SectionInfo | None:
    """One section for a page view, reusing a recent fetch when possible."""
    if isinstance(client, USCClient):
        return client.get_section(
            term_code, course_code, section_id, max_age=max_age
        )
    return client.get_section(term_code, course_code, section_id)
