"""A bounded, explainable greedy graduation-plan generator.

This is deliberately not a general-purpose optimizer.  It performs a small,
fixed amount of work, never calls the network, and never upgrades inferred
rules into facts.  The result is suitable for an e2-micro web process and is
fully JSON serializable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import islice
from typing import Any

from .models import PlanningTask
from .offerings import (
    AcademicTerm,
    OfferingAssessment,
    OfferingIndex,
    normalize_course_code,
    parse_catalogue_seasons,
    parse_term,
    terms_through,
)
from .requirements import RemainingItem, derive_remaining_state


_MAX_TERMS = 36
_MAX_TASKS = 160
_MAX_INTENDED_COURSES = 32
_MAX_PREREQUISITE_RECORDS = 4096
_MAX_PREREQUISITES_PER_COURSE = 32
_SCENARIOS = ("Recommended", "Faster", "Lighter")
_CONFIDENCE_RANK = {
    "confirmed": 4,
    "likely": 3,
    "possible": 2,
    "needs_verification": 1,
}


@dataclass
class _Placement:
    task: PlanningTask
    assessment: OfferingAssessment


@dataclass(frozen=True)
class _PrerequisiteRule:
    course_code: str
    prerequisites: tuple[str, ...]
    verified: bool
    source: str
    issue: str | None = None


class _PrerequisiteIndex:
    """Bounded prerequisite coverage supplied by a trusted caller.

    An explicit, verified record with ``prerequisites: []`` is meaningful: it
    says the caller verified that the course has no prerequisites.  Merely
    omitting a record never becomes an assertion that no prerequisites exist.
    """

    def __init__(self, records: Iterable[Mapping[str, Any]] | None = None):
        self._rules: dict[str, _PrerequisiteRule] = {}
        self.warnings: list[str] = []
        supplied = list(islice(records or (), _MAX_PREREQUISITE_RECORDS + 1))
        if len(supplied) > _MAX_PREREQUISITE_RECORDS:
            self.warnings.append(
                f"Only the first {_MAX_PREREQUISITE_RECORDS} prerequisite records "
                "were used to keep planning work bounded."
            )
            supplied = supplied[:_MAX_PREREQUISITE_RECORDS]
        for record in supplied:
            if not isinstance(record, Mapping):
                self.warnings.append(
                    "A prerequisite record was ignored because it was not an object."
                )
                continue
            code = normalize_course_code(
                record.get("course_code") or record.get("course") or record.get("code")
            )
            if not _is_concrete_course(code):
                self.warnings.append(
                    "A prerequisite record was ignored because its course code was invalid."
                )
                continue

            has_prerequisite_field = any(
                key in record for key in ("prerequisites", "requires", "prerequisite")
            )
            raw_prerequisites = record.get("prerequisites")
            if "prerequisites" not in record:
                raw_prerequisites = record.get("requires")
            if "prerequisites" not in record and "requires" not in record:
                raw_prerequisites = record.get("prerequisite")
            if raw_prerequisites is None:
                values: list[Any] = []
            elif isinstance(raw_prerequisites, (str, bytes)):
                values = [raw_prerequisites]
            else:
                try:
                    values = list(
                        islice(
                            raw_prerequisites,
                            _MAX_PREREQUISITES_PER_COURSE + 1,
                        )
                    )
                except TypeError:
                    values = [raw_prerequisites]

            valid = has_prerequisite_field
            if len(values) > _MAX_PREREQUISITES_PER_COURSE:
                valid = False
                values = values[:_MAX_PREREQUISITES_PER_COURSE]
                self.warnings.append(
                    f"{code} exceeds the {_MAX_PREREQUISITES_PER_COURSE}-prerequisite "
                    "limit; its prerequisite coverage is unverified."
                )
            prerequisites: list[str] = []
            seen: set[str] = set()
            for raw in values:
                prerequisite = normalize_course_code(raw)
                if not _is_concrete_course(prerequisite):
                    valid = False
                    self.warnings.append(
                        f"{code} has an invalid prerequisite entry; its coverage is "
                        "unverified."
                    )
                    continue
                if prerequisite not in seen:
                    seen.add(prerequisite)
                    prerequisites.append(prerequisite)

            explicitly_verified = record.get("verified") is True or str(
                record.get("status") or ""
            ).strip().lower() == "verified"
            verified = bool(valid and explicitly_verified)
            if not has_prerequisite_field:
                issue = "The record does not explicitly list prerequisites, even as an empty list."
            elif not explicitly_verified:
                issue = "The record is not marked verified."
            elif not valid:
                issue = "The record contains invalid or truncated prerequisite data."
            else:
                issue = None
            source = re.sub(
                r"\s+", " ", str(record.get("source") or "supplied prerequisite record")
            )[:200].strip()
            rule = _PrerequisiteRule(
                course_code=code,
                prerequisites=tuple(prerequisites),
                verified=verified,
                source=source,
                issue=issue,
            )
            existing = self._rules.get(code)
            if existing is not None and (
                existing.prerequisites != rule.prerequisites
                or existing.verified != rule.verified
            ):
                combined = tuple(sorted(set(existing.prerequisites) | set(rule.prerequisites)))
                rule = _PrerequisiteRule(
                    course_code=code,
                    prerequisites=combined,
                    verified=False,
                    source="conflicting supplied prerequisite records",
                    issue="Conflicting prerequisite records were supplied.",
                )
                self.warnings.append(
                    f"Conflicting prerequisite records for {code} were treated as unverified."
                )
            self._rules[code] = rule

    @property
    def has_records(self) -> bool:
        return bool(self._rules)

    def get(self, code: Any) -> _PrerequisiteRule | None:
        return self._rules.get(normalize_course_code(code))


def _is_concrete_course(value: Any) -> bool:
    return bool(re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", str(value or "")))


def _catalogue_terms_from_records(
    records: Iterable[Mapping[str, Any]] | None,
) -> dict[str, str]:
    """Collect catalogue Terms Offered seasons from prerequisite records."""

    seasons_by_code: dict[str, str] = {}
    for record in islice(records or (), _MAX_PREREQUISITE_RECORDS):
        if not isinstance(record, Mapping):
            continue
        code = normalize_course_code(
            record.get("course_code") or record.get("course") or record.get("code")
        )
        if not _is_concrete_course(code):
            continue
        seasons = parse_catalogue_seasons(record.get("terms_offered"))
        if seasons:
            seasons_by_code[code] = ",".join(seasons)
    return seasons_by_code


def _number(value: Any, *, name: str, minimum: float, maximum: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}.")
    return round(result, 2)


def _summer_preference(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    normalized = str(value or "maybe").strip().lower()
    aliases = {
        "include": "yes",
        "always": "yes",
        "avoid": "maybe",
        "optional": "maybe",
        "exclude": "no",
        "never": "no",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"yes", "maybe", "no"}:
        raise ValueError("summer_preference must be 'yes', 'maybe', or 'no'.")
    return normalized


def _priority(value: Any) -> tuple[str, str]:
    normalized = str(value or "balanced").strip().lower().replace("_", " ")
    aliases = {
        "recommended": "balanced",
        "balance": "balanced",
        "graduate as early as possible": "faster",
        "earliest": "faster",
        "fast": "faster",
        "light": "lighter",
        "lighter semesters": "lighter",
        "keep more options open": "flexibility",
        "options": "flexibility",
        "open": "flexibility",
    }
    normalized = aliases.get(normalized, normalized)
    defaults = {
        "balanced": "Recommended",
        "faster": "Faster",
        "lighter": "Lighter",
        "flexibility": "Recommended",
    }
    if normalized not in defaults:
        raise ValueError(
            "priority must be 'balanced', 'faster', 'lighter', or 'flexibility'."
        )
    return normalized, defaults[normalized]


def _dedupe(messages: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for message in messages:
        clean = re.sub(r"\s+", " ", str(message or "")).strip()
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result


def _infer_start_term(stars_data: Mapping[str, Any], target: AcademicTerm) -> AcademicTerm:
    """Choose a reproducible start from STARS, never from the wall clock."""

    in_progress_terms: list[AcademicTerm] = []
    for section in stars_data.get("sections") or []:
        if not isinstance(section, Mapping):
            continue
        containers = [section, *(section.get("subrequirements") or [])]
        for container in containers:
            if not isinstance(container, Mapping):
                continue
            for course in container.get("courses") or []:
                if not isinstance(course, Mapping) or not course.get("in_progress"):
                    continue
                try:
                    in_progress_terms.append(parse_term(course.get("term")))
                except ValueError:
                    pass
    if in_progress_terms:
        return max(in_progress_terms).next()

    prepared = str((stars_data.get("header") or {}).get("prepared") or "")
    date_match = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", prepared)
    if date_match:
        month = int(date_match.group(1))
        year = int(date_match.group(3))
        if month <= 4:
            return AcademicTerm(year, 1)
        if month <= 7:
            return AcademicTerm(year, 2)
        return AcademicTerm(year, 3)
    # With no temporal evidence, planning only the requested term is safer
    # than inventing how many prior terms the student has available.
    return target


def _safe_remaining_units(stars_data: Mapping[str, Any]) -> float | None:
    units = stars_data.get("units") or {}
    try:
        value = float(units.get("needs"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0 or value > 240:
        return None
    return round(value, 2)


def _candidate_rank(
    code: str,
    terms: list[AcademicTerm],
    index: OfferingIndex,
) -> tuple[int, int, int]:
    assessments = [index.assess(code, term) for term in terms]
    schedulable = [assessment for assessment in assessments if assessment.schedulable]
    best = max(
        (_CONFIDENCE_RANK.get(assessment.confidence, 0) for assessment in schedulable),
        default=0,
    )
    first = next(
        (offset for offset, assessment in enumerate(assessments) if assessment.schedulable),
        len(terms) + 1,
    )
    return best, len(schedulable), -first


def _task_units(
    code: str | None,
    *,
    index: OfferingIndex,
    observed_units: Mapping[str, float],
    default_units: float,
) -> tuple[float, bool]:
    if code:
        known = index.known_units(code)
        if known is None:
            known = observed_units.get(code)
        if known is not None:
            return float(known), False
    return default_units, True


def _expand_tasks(
    items: list[RemainingItem],
    *,
    terms: list[AcademicTerm],
    index: OfferingIndex,
    completed: frozenset[str],
    in_progress: frozenset[str],
    intended_courses: tuple[str, ...],
    observed_units: Mapping[str, float],
    overall_remaining_units: float | None,
    default_units: float,
) -> tuple[list[PlanningTask], list[str]]:
    """Choose bounded concrete candidates, preserving unresolved rules."""

    tasks: list[PlanningTask] = []
    warnings: list[str] = []
    used_codes = set(completed) | set(in_progress)
    intended_set = set(intended_courses)
    matched_intended: set[str] = set()
    rules_per_requirement: dict[str, int] = {}
    for item in items:
        rules_per_requirement[item.requirement] = (
            rules_per_requirement.get(item.requirement, 0) + 1
        )

    for item in items:
        if len(tasks) >= _MAX_TASKS:
            break
        rule_text = f"{item.requirement} {item.detail or ''}".upper()
        if item.kind == "units":
            warnings.append(
                f"{item.requirement} is a unit threshold that can overlap course "
                "requirements. It was kept as a verification rule instead of being "
                "added as separate courses."
            )
            continue
        if " UNIQUE" in f" {rule_text}" or "MINIMUM UNIQUE" in rule_text:
            warnings.append(
                f"{item.detail or item.requirement} is a uniqueness/double-counting "
                "constraint. It was not converted into extra courses without an "
                "official structured rule."
            )
            continue
        if (
            (item.detail or "").strip().upper() in {"REQUIRED COURSE WORK", "COURSE WORK"}
            and rules_per_requirement.get(item.requirement, 0) > 1
            and not item.concrete_options
            and not item.unresolved_options
        ):
            warnings.append(
                f"{item.detail} under {item.requirement} appears to be an aggregate "
                "summary alongside more specific rules. It was not counted again."
            )
            continue
        if item.course_count is not None:
            slots = item.course_count
        elif item.unit_count:
            slots = max(1, int(math.ceil(item.unit_count / default_units)))
        else:
            slots = 1
        slots = min(slots, 32, _MAX_TASKS - len(tasks))

        candidates = [code for code in item.concrete_options if code not in used_codes]
        # Stable sort preserves STARS order when two choices have equal support.
        candidates.sort(
            key=lambda code: (
                1 if code in intended_set else 0,
                _candidate_rank(code, terms, index),
            ),
            reverse=True,
        )
        remaining_rule_units = item.unit_count
        for slot in range(slots):
            code = next((value for value in candidates if value not in used_codes), None)
            if code:
                used_codes.add(code)
                user_intended = code in intended_set
                if user_intended:
                    matched_intended.add(code)
                units, estimated = _task_units(
                    code,
                    index=index,
                    observed_units=observed_units,
                    default_units=default_units,
                )
                placeholder = False
                placeholder_reason = None
                label = code
            else:
                units = default_units
                if remaining_rule_units is not None:
                    units = min(units, max(0.25, remaining_rule_units))
                estimated = True
                placeholder = True
                user_intended = False
                if item.unresolved_options:
                    label = item.unresolved_options[min(slot, len(item.unresolved_options) - 1)]
                    placeholder_reason = (
                        "STARS describes this choice as a wildcard or category, not a "
                        "specific course."
                    )
                elif item.concrete_options:
                    label = "Additional course choice"
                    placeholder_reason = (
                        "The STARS rule needs more course choices than the unused concrete "
                        "options available to this bounded planner."
                    )
                else:
                    label = "Course choice to verify"
                    placeholder_reason = (
                        "STARS marks this requirement outstanding but does not identify a "
                        "specific course option."
                    )
            if remaining_rule_units is not None:
                remaining_rule_units = max(0.0, remaining_rule_units - units)
            tasks.append(
                PlanningTask(
                    key=f"{item.key}-slot-{slot + 1}",
                    requirement_key=item.key,
                    requirement=item.requirement,
                    detail=item.detail,
                    kind=item.kind,
                    course_code=code,
                    label=label,
                    units=round(units, 2),
                    units_estimated=estimated,
                    is_placeholder=placeholder,
                    user_intended=user_intended,
                    placeholder_reason=placeholder_reason,
                    stars_needs=item.needs,
                    source_options=item.concrete_options + item.unresolved_options,
                )
            )

    if len(tasks) >= _MAX_TASKS and len(items) > 0:
        warnings.append(
            f"Planning work was capped at {_MAX_TASKS} course-sized items to protect "
            "the small server. Review the remaining STARS rules manually."
        )

    # Preserve unmatched user choices as additional assumptions. They do not
    # reduce the STARS deficit or claim to satisfy a requirement.
    named_units = round(sum(task.units for task in tasks), 2)
    for offset, code in enumerate(intended_courses, start=1):
        if code in matched_intended:
            continue
        if code in completed:
            warnings.append(
                f"{code} was not added as an intended course because STARS marks it completed."
            )
            continue
        if code in in_progress:
            warnings.append(
                f"{code} was not added as an intended course because STARS marks it in progress."
            )
            continue
        if code in used_codes:
            continue
        if len(tasks) >= _MAX_TASKS:
            warnings.append(
                f"{code} could not be represented within the bounded {_MAX_TASKS}-item limit."
            )
            continue
        units, estimated = _task_units(
            code,
            index=index,
            observed_units=observed_units,
            default_units=default_units,
        )
        tasks.append(
            PlanningTask(
                key=f"user-intended-slot-{offset}",
                requirement_key=f"user-intended-{offset}",
                requirement="Student-intended course",
                detail=None,
                kind="student_preference",
                course_code=code,
                label=code,
                units=round(units, 2),
                units_estimated=estimated,
                is_placeholder=False,
                user_intended=True,
                placeholder_reason=None,
                stars_needs=None,
                source_options=(code,),
            )
        )
        used_codes.add(code)

    # The overall STARS unit deficit is authoritative and may include electives
    # that do not appear as named unmet subrequirements.  Keep those units as
    # explicit flexible placeholders rather than inventing course codes.
    if overall_remaining_units is not None and named_units < overall_remaining_units:
        gap = round(overall_remaining_units - named_units, 2)
        slot = 1
        while gap > 0 and len(tasks) < _MAX_TASKS:
            units = min(default_units, gap)
            tasks.append(
                PlanningTask(
                    key=f"degree-units-slot-{slot}",
                    requirement_key="degree-units",
                    requirement="Remaining degree units",
                    detail=None,
                    kind="units",
                    course_code=None,
                    label="Flexible course choice",
                    units=round(units, 2),
                    units_estimated=True,
                    is_placeholder=True,
                    user_intended=False,
                    placeholder_reason=(
                        "STARS reports remaining degree units that are not accounted for "
                        "by the named concrete choices."
                    ),
                    stars_needs=f"{overall_remaining_units:g} UNITS total",
                    source_options=(),
                )
            )
            gap = round(gap - units, 2)
            slot += 1
        if gap > 0:
            warnings.append(
                f"{gap:g} remaining STARS unit(s) could not be represented within the "
                f"bounded {_MAX_TASKS}-item planning limit."
            )
    elif overall_remaining_units is not None and named_units > overall_remaining_units:
        warnings.append(
            "Estimated units for the named outstanding rules exceed the overall STARS "
            "unit deficit. Course-unit values and possible rule overlap need verification."
        )
    return tasks, warnings


def _eligible_terms(
    terms: list[AcademicTerm],
    *,
    unavailable: set[str],
    summer_preference: str,
) -> list[AcademicTerm]:
    return [
        term
        for term in terms
        if term.code not in unavailable
        and not (term.season_name == "Summer" and summer_preference == "no")
    ]


def _assessment_for(task: PlanningTask, term: AcademicTerm, index: OfferingIndex) -> OfferingAssessment:
    if not task.course_code:
        return OfferingAssessment(
            "unresolved",
            "needs_verification",
            "STARS report",
            task.placeholder_reason or "A specific course has not been verified.",
            True,
            True,
        )
    return index.assess(task.course_code, term)


def _desired_active_terms(
    scenario: str,
    total_units: float,
    eligible_count: int,
    min_units: float,
    max_units: float,
) -> int:
    if not total_units or not eligible_count:
        return 0
    fewest = max(1, int(math.ceil(total_units / max_units)))
    if min_units > 0:
        most = max(1, int(math.floor(total_units / min_units)))
    else:
        most = eligible_count
    most = max(fewest, min(most, eligible_count))
    if scenario == "Faster":
        return min(fewest, eligible_count)
    if scenario == "Lighter":
        return most
    midpoint = (min_units + max_units) / 2 if min_units else max_units * 0.75
    balanced = max(1, int(round(total_units / max(midpoint, 0.25))))
    return max(fewest, min(most, balanced, eligible_count))


def _placement_score(
    *,
    scenario: str,
    term: AcademicTerm,
    term_index: int,
    assessment: OfferingAssessment,
    current_load: float,
    task_units: float,
    active_codes: set[str],
    desired_active: int,
    target_load: float,
    summer_preference: str,
) -> tuple[Any, ...]:
    projected = current_load + task_units
    confidence = _CONFIDENCE_RANK.get(assessment.confidence, 0)
    summer_penalty = (
        1
        if term.season_name == "Summer" and summer_preference == "maybe"
        else 0
    )
    active = term.code in active_codes
    if len(active_codes) < desired_active:
        activation_penalty = 0 if not active else 1
    else:
        activation_penalty = 0 if active else 2

    if scenario == "Faster":
        # Fill the earliest small set of terms to an even target load.  This
        # avoids a 16/8 split when a 12-unit minimum permits a 12/12 split.
        return (
            summer_penalty,
            1 if projected > target_load + 0.001 else 0,
            activation_penalty,
            term_index,
            -confidence,
            projected,
        )
    if scenario == "Lighter":
        return (
            summer_penalty,
            activation_penalty,
            projected,
            -confidence,
            term_index,
        )
    return (
        summer_penalty,
        abs(projected - target_load),
        activation_penalty,
        -confidence,
        term_index,
    )


def _course_dict(task: PlanningTask, assessment: OfferingAssessment, term: AcademicTerm) -> dict[str, Any]:
    if task.kind == "student_preference":
        reasons = [
            "You asked to include this course. It is not matched to a specific "
            "outstanding STARS rule.",
            assessment.reason,
        ]
        sources: list[dict[str, str]] = [
            {
                "type": "user_assumption",
                "label": "Student preference",
                "detail": "Intended course",
            }
        ]
    else:
        reasons = [
            f"STARS identifies this work under {task.detail or task.requirement}.",
            assessment.reason,
        ]
        sources = [
            {
                "type": "student_record",
                "label": "STARS report",
                "detail": task.stars_needs or "Outstanding requirement",
            }
        ]
        if task.user_intended:
            reasons.insert(1, "You also marked this concrete STARS option as intended.")
            sources.append(
                {
                    "type": "user_assumption",
                    "label": "Student preference",
                    "detail": "Intended course",
                }
            )
    if task.is_placeholder:
        reasons.append(task.placeholder_reason or "A specific course still needs to be chosen.")
    else:
        sources.append(
            {
                "type": "offering_record"
                if assessment.status == "confirmed"
                else "offering_history",
                "label": assessment.source,
                "detail": assessment.status,
            }
        )
    if task.units_estimated:
        reasons.append(
            f"The {task.units:g}-unit value is a planning estimate and must be verified."
        )
        sources.append(
            {
                "type": "planner_estimate",
                "label": "Planning estimate",
                "detail": f"{task.units:g} units",
            }
        )
    needs_verification = bool(
        task.is_placeholder
        or task.kind == "student_preference"
        or task.units_estimated
        or assessment.needs_verification
    )
    result = task.base_dict()
    result.update(
        {
            "term": term.code,
            "term_label": term.label,
            "reason": reasons,
            "confidence": assessment.confidence,
            "source": sources,
            "source_summary": ", ".join(source["label"] for source in sources),
            "offering_status": assessment.status,
            "matches_stars_requirement": task.kind != "student_preference",
            "needs_verification": needs_verification,
        }
    )
    return result


def _task_bottleneck(
    task: PlanningTask,
    reason: str,
    *,
    kind: str,
) -> dict[str, Any]:
    return {
        "type": kind,
        "requirement_key": task.requirement_key,
        "requirement": task.requirement,
        "course_code": task.course_code,
        "item": task.label,
        "message": reason,
        "needs_verification": True,
    }


def _prerequisite_metadata(
    task: PlanningTask,
    *,
    term: AcademicTerm,
    rule: _PrerequisiteRule | None,
    completed: frozenset[str],
    in_progress: frozenset[str],
    tasks_by_code: Mapping[str, PlanningTask],
    placed_terms: Mapping[str, AcademicTerm],
) -> dict[str, Any]:
    """Describe prerequisite evidence without treating silence as coverage."""

    if not task.course_code:
        return {
            "prerequisite_coverage": "not_applicable",
            "prerequisite_source": None,
            "prerequisites": [],
            "prerequisites_verified": False,
        }
    if rule is None:
        return {
            "prerequisite_coverage": "absent",
            "prerequisite_source": None,
            "prerequisites": [],
            "prerequisites_verified": False,
        }
    prerequisite_results: list[dict[str, Any]] = []
    all_satisfied = True
    for prerequisite in rule.prerequisites:
        if prerequisite in completed:
            status = "completed"
            satisfied = True
        elif prerequisite in in_progress:
            # Planning begins after the report's in-progress term, so this is
            # accepted as prior work but remains grounded in the STARS input.
            status = "in_progress_before_plan"
            satisfied = True
        elif prerequisite in tasks_by_code:
            prerequisite_task = tasks_by_code[prerequisite]
            prerequisite_term = placed_terms.get(prerequisite_task.key)
            if prerequisite_term is None:
                status = "planned_but_unplaced"
                satisfied = False
            elif prerequisite_term < term:
                status = "planned_prior_term"
                satisfied = True
            else:
                status = "invalid_planned_order"
                satisfied = False
        else:
            status = "missing"
            satisfied = False
        all_satisfied = all_satisfied and satisfied
        prerequisite_results.append(
            {
                "course_code": prerequisite,
                "status": status,
                "satisfied": satisfied,
            }
        )
    return {
        "prerequisite_coverage": "verified" if rule.verified else "unverified",
        "prerequisite_source": rule.source,
        "prerequisites": prerequisite_results,
        "prerequisites_verified": bool(rule.verified and all_satisfied),
    }


def _topological_task_order(
    tasks: list[PlanningTask],
    dependencies: Mapping[str, set[str]],
    *,
    sort_key: Any,
) -> tuple[list[PlanningTask], list[PlanningTask]]:
    """Return a deterministic dependency order and cycle-blocked remainder."""

    by_key = {task.key: task for task in tasks}
    indegree = {task.key: len(dependencies.get(task.key, set())) for task in tasks}
    dependents: dict[str, set[str]] = {task.key: set() for task in tasks}
    for dependent, prerequisites in dependencies.items():
        for prerequisite in prerequisites:
            if prerequisite in dependents:
                dependents[prerequisite].add(dependent)
    ready = [task for task in tasks if indegree[task.key] == 0]
    ordered: list[PlanningTask] = []
    while ready:
        ready.sort(key=sort_key)
        task = ready.pop(0)
        ordered.append(task)
        for dependent in sorted(dependents[task.key]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(by_key[dependent])
    ordered_keys = {task.key for task in ordered}
    blocked = [task for task in tasks if task.key not in ordered_keys]
    blocked.sort(key=sort_key)
    return ordered, blocked


def _build_scenario(
    name: str,
    *,
    tasks: list[PlanningTask],
    terms: list[AcademicTerm],
    index: OfferingIndex,
    unavailable: set[str],
    summer_preference: str,
    min_units: float,
    max_units: float,
    prerequisites: _PrerequisiteIndex,
    completed: frozenset[str],
    in_progress: frozenset[str],
) -> dict[str, Any]:
    eligible = _eligible_terms(
        terms, unavailable=unavailable, summer_preference=summer_preference
    )
    total_units = round(sum(task.units for task in tasks), 2)
    desired_active = _desired_active_terms(
        name, total_units, len(eligible), min_units, max_units
    )
    target_load = (
        min(max_units, max(min_units, total_units / desired_active))
        if desired_active
        else max_units
    )
    loads = {term.code: 0.0 for term in terms}
    placements: dict[str, list[_Placement]] = {term.code: [] for term in terms}
    bottlenecks: list[dict[str, Any]] = []
    warnings: list[str] = []
    active_codes: set[str] = set()
    tasks_by_code = {
        task.course_code: task for task in tasks if task.course_code is not None
    }
    dependencies: dict[str, set[str]] = {task.key: set() for task in tasks}
    prerequisite_tasks: dict[str, tuple[str, ...]] = {}

    # Coverage and missing-work findings do not prevent a useful draft slot
    # placement. Verified edges between planned courses do constrain ordering.
    for task in tasks:
        if not task.course_code:
            continue
        rule = prerequisites.get(task.course_code)
        if rule is None:
            bottlenecks.append(
                _task_bottleneck(
                    task,
                    f"No prerequisite coverage was supplied for {task.course_code}. "
                    "An explicit verified record is required, even when the course "
                    "has no prerequisites.",
                    kind="prerequisite_coverage",
                )
            )
            continue
        if not rule.verified:
            bottlenecks.append(
                _task_bottleneck(
                    task,
                    f"Prerequisite coverage for {task.course_code} is unverified: "
                    f"{rule.issue or 'the supplied record is incomplete.'}",
                    kind="prerequisite_coverage",
                )
            )
            continue
        planned_prerequisite_keys: list[str] = []
        for prerequisite in rule.prerequisites:
            if prerequisite in completed or prerequisite in in_progress:
                continue
            prerequisite_task = tasks_by_code.get(prerequisite)
            if prerequisite_task is None:
                bottlenecks.append(
                    _task_bottleneck(
                        task,
                        f"Verified prerequisite {prerequisite} for {task.course_code} "
                        "is not completed, in progress, or included in this plan.",
                        kind="prerequisite_missing",
                    )
                )
                continue
            dependencies[task.key].add(prerequisite_task.key)
            planned_prerequisite_keys.append(prerequisite_task.key)
        prerequisite_tasks[task.key] = tuple(planned_prerequisite_keys)

    def viable_for(
        task: PlanningTask, *, earliest_offset: int = 0
    ) -> list[tuple[int, AcademicTerm, OfferingAssessment]]:
        viable: list[tuple[int, AcademicTerm, OfferingAssessment]] = []
        for offset, term in enumerate(terms):
            if offset < earliest_offset:
                continue
            if term.code in unavailable:
                continue
            if term.season_name == "Summer" and summer_preference == "no":
                continue
            assessment = _assessment_for(task, term, index)
            if assessment.schedulable and task.units <= max_units + 0.001:
                viable.append((offset, term, assessment))
        return viable

    # Scarce and concrete choices go first among dependency-ready tasks. The
    # original order is the final tie-breaker for byte-for-byte determinism.
    original_order = {task.key: offset for offset, task in enumerate(tasks)}
    task_sort_key = lambda task: (
        len(viable_for(task)),
        1 if task.is_placeholder else 0,
        original_order[task.key],
    )
    ordered_tasks, cycle_blocked = _topological_task_order(
        tasks, dependencies, sort_key=task_sort_key
    )
    for task in cycle_blocked:
        bottlenecks.append(
            _task_bottleneck(
                task,
                "A cycle exists in the verified prerequisite graph, or this course "
                "depends on that cycle. The planner left it unplaced rather than "
                "showing an impossible order.",
                kind="prerequisite_cycle",
            )
        )

    placed_terms: dict[str, AcademicTerm] = {}
    term_offsets = {term.code: offset for offset, term in enumerate(terms)}
    for task in ordered_tasks:
        prerequisite_keys = prerequisite_tasks.get(task.key, ())
        missing_planned = [key for key in prerequisite_keys if key not in placed_terms]
        if missing_planned:
            bottlenecks.append(
                _task_bottleneck(
                    task,
                    "A verified prerequisite that is part of this plan could not be "
                    "placed, so the dependent course was also left unplaced.",
                    kind="prerequisite_order",
                )
            )
            continue
        earliest_offset = 0
        if prerequisite_keys:
            earliest_offset = 1 + max(
                term_offsets[placed_terms[key].code] for key in prerequisite_keys
            )
        viable = viable_for(task, earliest_offset=earliest_offset)
        if task.units > max_units + 0.001:
            bottlenecks.append(
                _task_bottleneck(
                    task,
                    f"This item is estimated at {task.units:g} units, above the "
                    f"{max_units:g}-unit term maximum.",
                    kind="capacity",
                )
            )
            continue
        capacity = [
            entry
            for entry in viable
            if loads[entry[1].code] + task.units <= max_units + 0.001
        ]
        if not capacity:
            if not viable:
                if prerequisite_keys and earliest_offset >= len(terms):
                    reason = (
                        f"No term remains after the planned prerequisite(s) through "
                        f"{terms[-1].label}."
                    )
                    kind = "prerequisite_order"
                elif prerequisite_keys:
                    reason = (
                        f"No allowed supported term after the planned prerequisite(s) "
                        f"can hold {task.course_code or task.label} through "
                        f"{terms[-1].label}."
                    )
                    kind = "prerequisite_order"
                elif task.course_code:
                    reason = (
                        f"No allowed term through {terms[-1].label} has supplied evidence "
                        f"supporting {task.course_code}."
                    )
                    kind = "offering"
                else:
                    reason = (
                        f"No allowed term through {terms[-1].label} can hold this "
                        "unresolved requirement item."
                    )
                    kind = "term_availability"
            else:
                reason = (
                    f"Every plausible term would exceed the {max_units:g}-unit maximum."
                )
                kind = "capacity"
            bottlenecks.append(_task_bottleneck(task, reason, kind=kind))
            continue
        offset, chosen, assessment = min(
            capacity,
            key=lambda entry: _placement_score(
                scenario=name,
                term=entry[1],
                term_index=entry[0],
                assessment=entry[2],
                current_load=loads[entry[1].code],
                task_units=task.units,
                active_codes=active_codes,
                desired_active=desired_active,
                target_load=target_load,
                summer_preference=summer_preference,
            ),
        )
        placements[chosen.code].append(_Placement(task, assessment))
        loads[chosen.code] = round(loads[chosen.code] + task.units, 2)
        active_codes.add(chosen.code)
        placed_terms[task.key] = chosen

    term_results: list[dict[str, Any]] = []
    verification_count = 0
    min_violations: list[AcademicTerm] = []
    all_course_results: list[dict[str, Any]] = []
    final_planned_term_code = next(
        (term.code for term in reversed(terms) if placements[term.code]),
        None,
    )
    for term in terms:
        courses: list[dict[str, Any]] = []
        for placement in placements[term.code]:
            course = _course_dict(placement.task, placement.assessment, term)
            prerequisite_metadata = _prerequisite_metadata(
                placement.task,
                term=term,
                rule=prerequisites.get(placement.task.course_code),
                completed=completed,
                in_progress=in_progress,
                tasks_by_code=tasks_by_code,
                placed_terms=placed_terms,
            )
            course.update(prerequisite_metadata)
            if not prerequisite_metadata["prerequisites_verified"]:
                course["needs_verification"] = True
                coverage = prerequisite_metadata["prerequisite_coverage"]
                if coverage == "absent":
                    course["reason"].append(
                        "No verified prerequisite coverage was supplied for this course."
                    )
                elif coverage == "unverified":
                    course["reason"].append(
                        "The supplied prerequisite record is not verified."
                    )
                elif coverage == "verified":
                    course["reason"].append(
                        "At least one verified prerequisite is missing or not placed earlier."
                    )
            if prerequisite_metadata["prerequisite_source"]:
                course["source"].append(
                    {
                        "type": "prerequisite_record",
                        "label": prerequisite_metadata["prerequisite_source"],
                        "detail": prerequisite_metadata["prerequisite_coverage"],
                    }
                )
                course["source_summary"] = ", ".join(
                    source["label"] for source in course["source"]
                )
            courses.append(course)
        # Restore the stable academic-work order inside each term.
        order = {task.key: offset for offset, task in enumerate(tasks)}
        courses.sort(key=lambda row: order[row["task_key"]])
        all_course_results.extend(courses)
        verification_count += sum(1 for course in courses if course["needs_verification"])
        load = round(loads[term.code], 2)
        minimum_units_applies = term.code != final_planned_term_code
        if minimum_units_applies and 0 < load < min_units - 0.001:
            min_violations.append(term)
        if term.code in unavailable:
            status = "unavailable"
            availability_reason = "Marked unavailable by the student."
        elif term.season_name == "Summer" and summer_preference == "no":
            status = "summer_skipped"
            availability_reason = "Summer courses are excluded by preference."
        elif courses:
            status = "planned"
            availability_reason = None
        else:
            status = "empty"
            availability_reason = None
        confidence = "confirmed"
        if any(course["needs_verification"] for course in courses):
            confidence = "needs_verification"
        elif any(course["confidence"] == "possible" for course in courses):
            confidence = "possible"
        elif any(course["confidence"] == "likely" for course in courses):
            confidence = "likely"
        term_results.append(
            {
                "term": term.code,
                "label": term.label,
                "season": term.season_name,
                "status": status,
                "availability_reason": availability_reason,
                "planned_units": load,
                "min_units": min_units,
                "max_units": max_units,
                "minimum_units_applies": minimum_units_applies,
                "within_unit_limits": load <= max_units + 0.001
                and (
                    load == 0
                    or not minimum_units_applies
                    or load >= min_units - 0.001
                ),
                "confidence": confidence,
                "courses": courses,
            }
        )

    for term in min_violations:
        message = (
            f"{term.label} has {loads[term.code]:g} planned units, below the "
            f"{min_units:g}-unit minimum. The available STARS work could not be "
            "distributed without inventing another course."
        )
        warnings.append(message)
        bottlenecks.append(
            {
                "type": "minimum_units",
                "term": term.code,
                "term_label": term.label,
                "message": message,
                "needs_verification": True,
            }
        )
    if any(course["is_placeholder"] for course in all_course_results):
        warnings.append(
            "Wildcard, category, or unit-only STARS rules are shown as course-choice "
            "placeholders; they are not claims that a specific requirement is satisfied."
        )
    if any(course["offering_status"] != "confirmed" for course in all_course_results):
        warnings.append(
            "At least one future placement is based on history or has no offering record. "
            "Only exact supplied term records are treated as confirmed."
        )
    if any(course["units_estimated"] for course in all_course_results):
        warnings.append(
            "At least one course-unit value is estimated and must be checked before using "
            "the load totals."
        )
    if any(
        course["prerequisite_coverage"] in {"absent", "unverified"}
        for course in all_course_results
    ):
        warnings.append(
            "At least one planned course lacks verified prerequisite coverage. An "
            "explicit verified empty list is required to assert that a course has no "
            "prerequisites."
        )
    if any(
        not course["prerequisites_verified"]
        and course["prerequisite_coverage"] == "verified"
        for course in all_course_results
    ):
        warnings.append(
            "At least one verified prerequisite is missing or cannot be completed in "
            "an earlier planned term."
        )
    if bottlenecks:
        warnings.insert(
            0,
            f"The {name.lower()} scenario has {len(bottlenecks)} scheduling or "
            "verification bottleneck(s); the target may not work as shown.",
        )

    used_terms = [term for term in term_results if term["courses"]]
    completion_term = used_terms[-1] if used_terms else None
    scheduled_count = len(all_course_results)
    placement_found = scheduled_count == len(tasks) and not min_violations
    schedule_found = bool(
        placement_found
        and all(not course["needs_verification"] for course in all_course_results)
        and not bottlenecks
    )
    return {
        "name": name,
        "slug": name.lower(),
        "schedule_found": schedule_found,
        "placement_found": placement_found,
        "target_status": (
            "verified_schedule"
            if schedule_found
            else "draft_placement"
            if placement_found
            else "may_not_work"
        ),
        "advisor_review_required": True,
        # A placement can be fully supported by the supplied schedule and
        # prerequisite records without proving catalogue-specific
        # double-counting, residency, substitution, or degree-completion
        # rules. STARS/advising remain authoritative for requirements.
        "requirements_verified": False,
        "completion_term": (
            {"code": completion_term["term"], "label": completion_term["label"]}
            if completion_term
            else None
        ),
        "planned_item_count": scheduled_count,
        "unplaced_item_count": len(tasks) - scheduled_count,
        "total_planned_units": round(sum(loads.values()), 2),
        "peak_term_units": max(loads.values(), default=0.0),
        "verification_count": verification_count + len(bottlenecks),
        "terms": term_results,
        "bottlenecks": bottlenecks,
        "warnings": _dedupe(warnings),
    }


def build_graduation_plans(
    stars_data: Mapping[str, Any],
    target_term: Any,
    *,
    start_term: Any | None = None,
    max_units: float = 18,
    min_units: float = 0,
    summer_preference: str = "maybe",
    unavailable_terms: Iterable[Any] | None = None,
    offering_records: Iterable[Mapping[str, Any]] | None = None,
    prerequisite_records: Iterable[Mapping[str, Any]] | None = None,
    default_course_units: float = 4,
    intended_courses: Iterable[Any] | None = None,
    priority: str = "balanced",
) -> dict[str, Any]:
    """Build Recommended, Faster, and Lighter plans from parsed STARS data.

    Parameters are intentionally plain dictionaries, strings, and numbers so a
    Flask route can pass confirmed report JSON directly and persist the result
    unchanged.  ``offering_records`` accepts simple objects such as::

        {"course_code": "ECON 351", "term": "20263",
         "offered": True, "units": 4, "source": "USC schedule"}

    No network or database work occurs here.  The search is capped at 36 terms,
    128 unmet STARS rules, 160 course-sized tasks, 32 options per rule, and
    4,096 offering records.

    ``prerequisite_records`` accepts bounded, plain JSON objects such as::

        {"course_code": "ECON 352", "prerequisites": ["ECON 351"],
         "verified": True, "source": "official catalogue",
         "terms_offered": "Fall,Spring"}

    A verified ``prerequisites: []`` record is required to establish explicit
    no-prerequisite coverage. Missing or unverified records keep placements in
    draft status. Optional ``terms_offered`` seasons are used as catalogue
    evidence for placement, never as confirmation of a published section.
    """

    if not isinstance(stars_data, Mapping):
        raise ValueError("stars_data must be the parsed STARS report object.")
    maximum = _number(max_units, name="max_units", minimum=0.25, maximum=30)
    minimum = _number(min_units, name="min_units", minimum=0, maximum=30)
    if minimum > maximum:
        raise ValueError("min_units must not exceed max_units.")
    default_units = _number(
        default_course_units,
        name="default_course_units",
        minimum=0.25,
        maximum=30,
    )
    summer = _summer_preference(summer_preference)
    priority_key, preferred_scenario = _priority(priority)
    supplied_intended = list(
        islice(intended_courses or (), _MAX_INTENDED_COURSES + 1)
    )
    if len(supplied_intended) > _MAX_INTENDED_COURSES:
        raise ValueError(
            f"No more than {_MAX_INTENDED_COURSES} intended courses may be supplied."
        )
    intended: list[str] = []
    intended_seen: set[str] = set()
    for raw in supplied_intended:
        code = normalize_course_code(raw)
        if not re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", code):
            raise ValueError(
                f"Invalid intended course {raw!r}; use a code like ECON 351."
            )
        if code not in intended_seen:
            intended_seen.add(code)
            intended.append(code)
    target = parse_term(target_term)
    start = parse_term(start_term) if start_term is not None else _infer_start_term(stars_data, target)
    terms = terms_through(start, target, limit=_MAX_TERMS)

    unavailable: set[str] = set()
    for value in unavailable_terms or []:
        term = parse_term(value)
        if start <= term <= target:
            unavailable.add(term.code)

    catalogue_terms = _catalogue_terms_from_records(prerequisite_records)
    index = OfferingIndex(offering_records, catalogue_terms=catalogue_terms)
    prerequisite_index = _PrerequisiteIndex(prerequisite_records)
    items, state, requirement_warnings = derive_remaining_state(stars_data)
    candidate_terms = _eligible_terms(
        terms, unavailable=unavailable, summer_preference=summer
    )
    tasks, task_warnings = _expand_tasks(
        items,
        terms=candidate_terms or terms,
        index=index,
        completed=state.completed,
        in_progress=state.in_progress,
        intended_courses=tuple(intended),
        observed_units=state.observed_units,
        overall_remaining_units=_safe_remaining_units(stars_data),
        default_units=default_units,
    )

    root_warnings = [
        *requirement_warnings,
        *task_warnings,
        *index.warnings,
        *prerequisite_index.warnings,
    ]
    if not index.has_records:
        root_warnings.append(
            "No offering records were supplied. Placements are possible planning slots, "
            "not predictions that USC will offer those courses."
        )
    if not prerequisite_index.has_records:
        root_warnings.append(
            "No prerequisite records were supplied. Course slots may still be placed, "
            "but none can be reported as an academically verified schedule."
        )
    root_warnings.append(
        "Prerequisites are evaluated only from explicit verified supplied records. "
        "Co-requisite, restriction, repeat-credit, and double-counting rules are not "
        "asserted by this core and must be checked against the student's official "
        "catalogue year."
    )
    if any(item.needs_verification for item in items):
        root_warnings.append(
            "At least one STARS rule lacks a concrete course choice and remains explicitly "
            "marked for verification."
        )

    scenario_order = [
        preferred_scenario,
        *(name for name in _SCENARIOS if name != preferred_scenario),
    ]
    scenarios = [
        _build_scenario(
            name,
            tasks=tasks,
            terms=terms,
            index=index,
            unavailable=unavailable,
            summer_preference=summer,
            min_units=minimum,
            max_units=maximum,
            prerequisites=prerequisite_index,
            completed=state.completed,
            in_progress=state.in_progress,
        )
        for name in scenario_order
    ]
    return {
        "planner_version": 2,
        "start_term": {"code": start.code, "label": start.label},
        "target_term": {"code": target.code, "label": target.label},
        "constraints": {
            "min_units": minimum,
            "max_units": maximum,
            "summer_preference": summer,
            "unavailable_terms": sorted(unavailable),
            "default_course_units": default_units,
            "intended_courses": intended,
            "priority": priority_key,
        },
        "student_state": {
            "completed_courses": sorted(state.completed),
            "in_progress_courses": sorted(state.in_progress),
            "remaining_units": _safe_remaining_units(stars_data),
        },
        "remaining_items": [item.as_dict() for item in items],
        "prerequisite_coverage": {
            "records_supplied": prerequisite_index.has_records,
            "contract": (
                "Each concrete planned course needs an explicit verified record; "
                "an empty prerequisite list means verified no-prerequisite coverage."
            ),
        },
        "scenario_order": scenario_order,
        "scenarios": scenarios,
        "warnings": _dedupe(root_warnings),
        "disclaimer": (
            "This is an explainable planning aid, not an official degree audit or a "
            "guarantee of future course availability. STARS and USC advising remain "
            "authoritative."
        ),
        "bounds": {
            "max_terms": _MAX_TERMS,
            "max_requirements": 128,
            "max_tasks": _MAX_TASKS,
            "max_options_per_requirement": 32,
            "max_offering_records": 4096,
            "max_prerequisite_records": _MAX_PREREQUISITE_RECORDS,
            "max_prerequisites_per_course": _MAX_PREREQUISITES_PER_COURSE,
        },
    }
