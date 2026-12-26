"""Small, deterministic helpers for academic terms and offering history.

The planner only treats an exact supplied offering record as confirmed.  A
seasonal pattern is useful for ordering choices, but remains an inference and
is labelled accordingly. Catalogue ``Terms Offered`` seasons are stronger than
historical patterns, but still never confirm a future published section.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import islice
from typing import Any, Iterable, Mapping


_SEASON_BY_DIGIT = {"1": "Spring", "2": "Summer", "3": "Fall"}
_DIGIT_BY_SEASON = {value.lower(): key for key, value in _SEASON_BY_DIGIT.items()}
_PLANNING_SEASONS = frozenset(_SEASON_BY_DIGIT.values())
_TERM_LABEL_RE = re.compile(r"^\s*(spring|summer|fall)\s+(\d{4})\s*$", re.I)
_CATALOGUE_SEASON_RE = re.compile(
    r"\b(?:Fall|Spring|Summer|Winter|Fa|Sp|Sm|Su|Wi)\b",
    re.IGNORECASE,
)
_CATALOGUE_SEASON_BY_TOKEN = {
    "fa": "Fall",
    "fall": "Fall",
    "sp": "Spring",
    "spring": "Spring",
    "sm": "Summer",
    "su": "Summer",
    "summer": "Summer",
    "wi": "Winter",
    "winter": "Winter",
}
_CATALOGUE_SEASON_ORDER = {"Fall": 0, "Spring": 1, "Summer": 2, "Winter": 3}
_MAX_OFFERING_RECORDS = 4096
_PATTERN_MIN_POSITIVE_OBSERVATIONS = 2
_PATTERN_MIN_RATE_PERCENT = 67


@dataclass(frozen=True, order=True)
class AcademicTerm:
    """A USC-style academic term (for example, ``20263`` is Fall 2026)."""

    year: int
    season: int

    @property
    def code(self) -> str:
        return f"{self.year}{self.season}"

    @property
    def season_name(self) -> str:
        return _SEASON_BY_DIGIT[str(self.season)]

    @property
    def label(self) -> str:
        return f"{self.season_name} {self.year}"

    def next(self) -> "AcademicTerm":
        if self.season < 3:
            return AcademicTerm(self.year, self.season + 1)
        return AcademicTerm(self.year + 1, 1)

    def previous(self) -> "AcademicTerm":
        if self.season > 1:
            return AcademicTerm(self.year, self.season - 1)
        return AcademicTerm(self.year - 1, 3)


@dataclass(frozen=True)
class OfferingAssessment:
    """The evidence available for one course in one requested term."""

    status: str
    confidence: str
    source: str
    reason: str
    schedulable: bool
    needs_verification: bool


def normalize_course_code(value: Any) -> str:
    """Normalize a concrete course code while retaining number suffixes."""

    text = re.sub(r"\s+", " ", str(value or "")[:100].strip()).upper()
    match = re.fullmatch(r"([A-Z]{2,8})\s*([0-9]{2,4}[A-Z]?)", text)
    return f"{match.group(1)} {match.group(2)}" if match else text


def parse_catalogue_seasons(value: Any) -> tuple[str, ...]:
    """Parse stored or raw catalogue Terms Offered text into season names.

    Accepts the canonical storage form ``"Fall,Spring"``, compact USC tokens
    such as ``FaSp``, or spaced full names. Returns an empty tuple when nothing
    recognizable is present — callers must not invent seasons.
    """

    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ()
    tokens = _CATALOGUE_SEASON_RE.findall(text)
    if not tokens:
        tokens = re.findall(r"Fa|Sp|Sm|Su|Wi", text, flags=re.IGNORECASE)
    seasons: list[str] = []
    for token in tokens:
        name = _CATALOGUE_SEASON_BY_TOKEN.get(token.lower())
        if name and name not in seasons:
            seasons.append(name)
    seasons.sort(key=lambda season: _CATALOGUE_SEASON_ORDER.get(season, 9))
    return tuple(seasons)


def format_season_list(seasons: Iterable[str]) -> str:
    """Format season names for student-facing copy."""

    values = [str(season) for season in seasons if season]
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} and {values[1]}"
    return f"{', '.join(values[:-1])}, and {values[-1]}"


def parse_term(value: Any) -> AcademicTerm:
    """Parse ``20263`` or ``Fall 2026`` into an :class:`AcademicTerm`."""

    if isinstance(value, AcademicTerm):
        return value
    text = str(value or "").strip()
    if re.fullmatch(r"\d{5}", text) and text[-1] in _SEASON_BY_DIGIT:
        return AcademicTerm(int(text[:4]), int(text[-1]))
    label = _TERM_LABEL_RE.fullmatch(text)
    if label:
        return AcademicTerm(int(label.group(2)), int(_DIGIT_BY_SEASON[label.group(1).lower()]))
    raise ValueError(
        f"Invalid academic term {value!r}; use a USC code like '20263' "
        "or a label like 'Fall 2026'."
    )


def terms_through(start: Any, target: Any, *, limit: int = 36) -> list[AcademicTerm]:
    """Return every Spring/Summer/Fall term from ``start`` through ``target``."""

    first = parse_term(start)
    last = parse_term(target)
    if first > last:
        raise ValueError("The planning start term must not be after the graduation term.")
    if limit < 1:
        raise ValueError("The term limit must be positive.")
    result: list[AcademicTerm] = []
    term = first
    while term <= last:
        if len(result) >= limit:
            raise ValueError(
                f"The requested planning horizon exceeds the bounded limit of {limit} terms."
            )
        result.append(term)
        term = term.next()
    return result


def _record_value(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record:
            return record[key]
    return None


def _offered_value(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {
            "false", "no", "0", "unavailable", "not offered"
        }
    return bool(value)


def summarize_offering_pattern(
    records: Iterable[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Summarize bounded historical observations without predicting a term.

    The caller should supply observations for one course. Conflicting rows for
    the same term collapse to a negative observation, so duplicates cannot
    inflate the evidence threshold and ambiguity cannot become a positive.
    Spring or Fall is labelled ``Usually`` only after at least two positive
    terms and a positive rate of at least 67 percent in that season.

    Every result remains historical evidence: it always requires checking the
    published Schedule of Classes before a future placement is treated as
    confirmed.
    """

    supplied = list(islice(records or (), _MAX_OFFERING_RECORDS + 1))
    truncated = len(supplied) > _MAX_OFFERING_RECORDS
    supplied = supplied[:_MAX_OFFERING_RECORDS]
    by_term: dict[str, dict[str, Any]] = {}
    course_codes: set[str] = set()
    ignored = 0

    for record in supplied:
        if not isinstance(record, Mapping):
            ignored += 1
            continue
        code = normalize_course_code(
            _record_value(record, "course_code", "code", "course")
        )
        if code:
            course_codes.add(code)
        try:
            term = parse_term(_record_value(record, "term_code", "term"))
        except ValueError:
            ignored += 1
            continue
        offered = _offered_value(record.get("offered", True))
        existing = by_term.get(term.code)
        if existing is None:
            by_term[term.code] = {"term": term, "offered": offered}
        elif not offered:
            # Negative wins when supplied snapshots conflict for one term.
            existing["offered"] = False

    counts: dict[str, dict[str, int | float | None]] = {}
    for season_number, season_name in sorted(_SEASON_BY_DIGIT.items()):
        season_rows = [
            row
            for row in by_term.values()
            if row["term"].season == int(season_number)
        ]
        positives = sum(1 for row in season_rows if row["offered"])
        observations = len(season_rows)
        counts[season_name.lower()] = {
            "offered": positives,
            "observations": observations,
            "rate_percent": (
                round(positives * 100 / observations, 1)
                if observations
                else None
            ),
        }

    base: dict[str, Any] = {
        "historical_only": True,
        "needs_verification": True,
        "season_counts": counts,
        "observation_count": len(by_term),
        "ignored_record_count": ignored,
        "truncated": truncated,
    }
    if len(course_codes) > 1:
        return {
            **base,
            "state": "unknown",
            "label": "No useful history",
            "likely_seasons": [],
            "detail": (
                "The supplied observations span multiple courses, so no single "
                "course pattern was inferred. Future offerings are not confirmed."
            ),
        }

    def meets_threshold(season: str) -> bool:
        count = counts[season]
        positives = int(count["offered"] or 0)
        observations = int(count["observations"] or 0)
        return (
            positives >= _PATTERN_MIN_POSITIVE_OBSERVATIONS
            and positives * 100 >= observations * _PATTERN_MIN_RATE_PERCENT
        )

    strong_spring = meets_threshold("spring")
    strong_fall = meets_threshold("fall")
    likely_seasons: list[str] = []
    if strong_fall:
        likely_seasons.append("Fall")
    if strong_spring:
        likely_seasons.append("Spring")

    def season_evidence(season: str) -> str:
        count = counts[season.lower()]
        positives = int(count["offered"] or 0)
        observations = int(count["observations"] or 0)
        if positives == observations:
            return f"{positives} supplied {season} terms"
        return f"{positives} of {observations} supplied {season} observations"

    if strong_fall and strong_spring:
        state = "fall_spring"
        label = "Fall and spring"
        evidence = (
            f"{season_evidence('Fall')} and {season_evidence('Spring')}"
        )
    elif strong_fall:
        state = "fall"
        label = "Usually fall"
        evidence = season_evidence("Fall")
    elif strong_spring:
        state = "spring"
        label = "Usually spring"
        evidence = season_evidence("Spring")
    else:
        total_positive = sum(
            int(count["offered"] or 0) for count in counts.values()
        )
        if total_positive:
            return {
                **base,
                "state": "irregular",
                "label": "Irregular",
                "likely_seasons": [],
                "detail": (
                    f"History has {total_positive} positive term "
                    f"observation{'s' if total_positive != 1 else ''}, but no "
                    "Spring or Fall pattern meets the two-term, 67% threshold. "
                    "Future offerings are not confirmed."
                ),
            }
        return {
            **base,
            "state": "unknown",
            "label": "No useful history",
            "likely_seasons": [],
            "detail": (
                "No positive offering history was supplied. Future offerings "
                "are not confirmed."
            ),
        }

    return {
        **base,
        "state": state,
        "label": label,
        "likely_seasons": likely_seasons,
        "detail": (
            f"Historical records include {evidence}. This is a pattern only; "
            "future offerings are not confirmed."
        ),
    }


class OfferingIndex:
    """A bounded index over caller-supplied, JSON-like offering observations."""

    def __init__(
        self,
        records: Iterable[Mapping[str, Any]] | None = None,
        *,
        catalogue_terms: Mapping[str, Any] | None = None,
    ):
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._catalogue_seasons: dict[str, tuple[str, ...]] = {}
        self._assessment_cache: dict[tuple[str, str], OfferingAssessment] = {}
        self.warnings: list[str] = []
        for raw_code, raw_seasons in (catalogue_terms or {}).items():
            code = normalize_course_code(raw_code)
            seasons = parse_catalogue_seasons(raw_seasons)
            if code and seasons:
                self._catalogue_seasons[code] = seasons
        supplied = list(islice(records or (), _MAX_OFFERING_RECORDS + 1))
        if len(supplied) > _MAX_OFFERING_RECORDS:
            self.warnings.append(
                f"Only the first {_MAX_OFFERING_RECORDS} offering records were used "
                "to keep planning work bounded."
            )
            supplied = supplied[:_MAX_OFFERING_RECORDS]
        for record in supplied:
            if not isinstance(record, Mapping):
                self.warnings.append("An offering record was ignored because it was not an object.")
                continue
            code = normalize_course_code(
                _record_value(record, "course_code", "code", "course")
            )
            try:
                term = parse_term(_record_value(record, "term_code", "term"))
            except ValueError:
                self.warnings.append(
                    f"An offering record for {code or 'an unknown course'} was ignored "
                    "because its term was invalid."
                )
                continue
            if not code:
                self.warnings.append("An offering record without a course code was ignored.")
                continue
            offered = _offered_value(record.get("offered", True))
            source = str(record.get("source") or "supplied offering record")[:200].strip()
            normalized = {
                "term": term,
                "offered": offered,
                "source": source,
                "units": _safe_units(record.get("units")),
                # Callers that persist observations can apply their own
                # explicit refresh window.  Defaulting to fresh preserves the
                # pure planner API for controlled fixtures and imports.
                "fresh": bool(record.get("fresh", True)),
            }
            self._records.setdefault(code, []).append(normalized)
        for code in self._records:
            self._records[code].sort(key=lambda row: row["term"])

    @property
    def has_records(self) -> bool:
        return bool(self._records)

    def known_units(self, code: Any) -> float | None:
        """Return the newest valid unit observation for a course, if supplied."""

        rows = self._records.get(normalize_course_code(code), [])
        for row in reversed(rows):
            if row["units"] is not None:
                return row["units"]
        return None

    def assess(self, code: Any, requested_term: Any) -> OfferingAssessment:
        """Classify one placement without turning history into a guarantee."""

        course = normalize_course_code(code)
        term = parse_term(requested_term)
        cache_key = (course, term.code)
        if cache_key not in self._assessment_cache:
            self._assessment_cache[cache_key] = self._assess_uncached(course, term)
        return self._assessment_cache[cache_key]

    def _assess_uncached(
        self, course: str, term: AcademicTerm
    ) -> OfferingAssessment:
        rows = self._records.get(course, [])
        exact = [row for row in rows if row["term"] == term]
        if exact:
            # A negative record wins if conflicting observations were supplied;
            # this is the conservative and deterministic interpretation, but
            # only while that captured schedule is inside the caller's refresh
            # window. A stale zero-section snapshot must not block a course
            # that USC may have added later.
            fresh_negative = next(
                (row for row in exact if not row["offered"] and row["fresh"]),
                None,
            )
            if fresh_negative is not None:
                return OfferingAssessment(
                    "unavailable",
                    "confirmed",
                    fresh_negative["source"],
                    f"A supplied record says {course} is not offered in {term.label}.",
                    False,
                    False,
                )
            fresh_positive = next(
                (row for row in reversed(exact) if row["offered"] and row["fresh"]),
                None,
            )
            if fresh_positive is not None:
                return OfferingAssessment(
                    "confirmed",
                    "confirmed",
                    fresh_positive["source"],
                    f"A current supplied record lists {course} in {term.label}.",
                    True,
                    False,
                )
            newest = exact[-1]
            stale_detail = (
                f"once listed {course}"
                if newest["offered"]
                else f"listed no active section for {course}"
            )
            return OfferingAssessment(
                "stale",
                "needs_verification",
                newest["source"],
                f"A supplied record {stale_detail} in {term.label}, but it "
                "is outside the refresh window and is no longer treated as confirmed.",
                True,
                True,
            )

        catalogue_assessment = self._catalogue_season_assessment(course, term)
        if catalogue_assessment is not None:
            return catalogue_assessment

        if not rows:
            return OfferingAssessment(
                "unknown",
                "needs_verification",
                "no offering record",
                f"No offering history was supplied for {course}.",
                True,
                True,
            )

        same_season = [row for row in rows if row["term"].season == term.season]
        positives = sum(1 for row in same_season if row["offered"])
        observations = len(same_season)
        all_positive_seasons = {
            row["term"].season for row in rows if row["offered"]
        }
        total_positive = sum(1 for row in rows if row["offered"])

        if observations and positives == 0:
            return OfferingAssessment(
                "unlikely",
                "needs_verification",
                "historical offering pattern",
                f"Supplied history has no positive {term.season_name} observation for {course}.",
                False,
                True,
            )
        if positives >= 2 and positives / observations >= 0.67:
            negatives = observations - positives
            history = (
                f"{positives} of {observations} completed {term.season_name} observations"
                if negatives
                else f"{positives} supplied {term.season_name} terms"
            )
            return OfferingAssessment(
                "likely",
                "likely",
                "historical offering pattern",
                f"{course} appears in {history}; {term.label} is not confirmed.",
                True,
                True,
            )
        if positives:
            return OfferingAssessment(
                "possible",
                "possible",
                "historical offering pattern",
                f"{course} has limited or mixed {term.season_name} history; "
                f"{term.label} is not confirmed.",
                True,
                True,
            )
        if total_positive >= 2 and len(all_positive_seasons) == 1:
            observed_season = _SEASON_BY_DIGIT[str(next(iter(all_positive_seasons)))]
            return OfferingAssessment(
                "unlikely",
                "needs_verification",
                "historical offering pattern",
                f"Supplied history only shows {course} in {observed_season}; "
                f"do not assume it will run in {term.label}.",
                False,
                True,
            )
        return OfferingAssessment(
            "unknown",
            "needs_verification",
            "limited offering history",
            f"The supplied history cannot establish whether {course} will run in {term.label}.",
            True,
            True,
        )

    def _catalogue_season_assessment(
        self, course: str, term: AcademicTerm
    ) -> OfferingAssessment | None:
        """Use catalogue Terms Offered when schedule history is not exact.

        Exact published-term records remain authoritative above this. Catalogue
        seasons outrank historical patterns, but never become confirmation of a
        future Schedule of Classes listing.
        """

        seasons = self._catalogue_seasons.get(course)
        if not seasons:
            return None
        planning = [season for season in seasons if season in _PLANNING_SEASONS]
        if not planning:
            return None
        label = format_season_list(planning)
        if term.season_name in planning:
            return OfferingAssessment(
                "likely",
                "likely",
                "USC Catalogue terms offered",
                f"The catalogue lists {course} for {label}; "
                f"{term.label} is not a confirmed published section.",
                True,
                True,
            )
        return OfferingAssessment(
            "unlikely",
            "needs_verification",
            "USC Catalogue terms offered",
            f"The catalogue lists {course} for {label}, not {term.season_name}; "
            f"do not assume it will run in {term.label}.",
            False,
            True,
        )


def _safe_units(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0 or number > 30:
        return None
    return round(number, 2)
