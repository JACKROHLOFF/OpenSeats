"""Student-facing routes for CoursePilot's guided academic planning flow.

Route registration is kept outside the already-large ``web.py`` while using
the parent app's existing authentication and catalogue helpers.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from pathlib import Path

from flask import abort, flash, redirect, render_template, request, url_for

from usc_alarm import catalogue_imports, stars_parser
from usc_alarm.degree_compare import normalize_code as comparison_code
from usc_alarm.storage import (
    WatchBatchSelection,
    WatchCapacityExceeded,
    planner_semantic_preferences,
)
from usc_alarm.usc_api import (
    USCAPIError,
    normalize_course_code as normalize_usc_course_code,
    page_sections,
)
from usc_alarm.planner import (
    AcademicTerm,
    build_graduation_plans,
    derive_remaining_items,
    parse_term,
    summarize_offering_pattern,
)
from usc_alarm.planner.offerings import (
    format_season_list,
    normalize_course_code,
    parse_catalogue_seasons,
)
from usc_alarm.planner.offering_import import (
    ImportInputError,
    refresh_plan_offering_evidence,
)
from usc_alarm.planner.sections import (
    instructor_rating_rows,
    rank_published_sections,
)
from usc_alarm.planner.conflicts import (
    MAX_SELECTED_SECTIONS,
    selected_section_conflicts,
    selection_coverage,
)


_PRIORITIES = (
    ("balanced", "Balanced plan", "A reasonable load with fewer risky placements."),
    ("faster", "Graduate as early as possible", "Use the fewest realistic terms first."),
    ("lighter", "Lighter semesters", "Spread work across more available terms."),
    ("flexibility", "Keep more options open", "Prefer flexibility over filling every term."),
)
_SUMMER_OPTIONS = (
    ("yes", "Yes", "Use summer when it helps."),
    ("maybe", "Maybe", "Use summer only when useful."),
    ("no", "No", "Keep summers open."),
)
_MAX_PUBLISHED_PLAN_COURSES = 8


def _report_summary(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not report:
        return None
    return report.get("summary") or stars_parser.summarize(report["data"])


def _profile(storage: Any, user_id: int) -> dict[str, Any]:
    stored = storage.get_plan_profile(user_id)
    if stored:
        stored.setdefault("preferences", {})
        return stored
    return {
        "target_term": None,
        "priority": "balanced",
        "max_units": 16,
        "min_units": 12,
        "summer_preference": "maybe",
        "preferences": {},
        "updated_at": None,
    }


def _planning_start(stars_data: dict[str, Any]) -> AcademicTerm:
    in_progress: list[AcademicTerm] = []
    for course in stars_parser.transcript_courses(stars_data):
        if not course.get("in_progress"):
            continue
        try:
            in_progress.append(parse_term(course.get("term")))
        except ValueError:
            continue
    if in_progress:
        return max(in_progress).next()
    now = datetime.now()
    if now.month <= 4:
        return AcademicTerm(now.year, 2)
    if now.month <= 7:
        return AcademicTerm(now.year, 3)
    return AcademicTerm(now.year + 1, 1)


def _regular_terms(start: AcademicTerm, count: int = 10) -> list[AcademicTerm]:
    terms: list[AcademicTerm] = []
    term = start
    while len(terms) < count:
        if term.season_name != "Summer":
            terms.append(term)
        term = term.next()
    return terms


def _target_choices(
    stars_data: dict[str, Any], selected: int | None
) -> tuple[list[dict[str, Any]], int]:
    start = _planning_start(stars_data)
    regular = _regular_terms(start)
    try:
        needs = float((stars_data.get("units") or {}).get("needs") or 0)
    except (TypeError, ValueError):
        needs = 0
    likely_terms = max(1, int(math.ceil(needs / 16))) if needs else 3
    recommended_index = min(len(regular) - 1, max(1, likely_terms - 1))
    recommended = regular[recommended_index]
    chosen = int(selected or recommended.code)
    choices: list[dict[str, Any]] = []
    for index, term in enumerate(regular[:6]):
        if index < recommended_index:
            note = "A tighter target"
        elif index == recommended_index:
            note = "Based on remaining units"
        else:
            note = "More room to adjust"
        choices.append({
            "code": int(term.code),
            "label": term.label,
            "note": note,
            "recommended": index == recommended_index,
        })
    if chosen not in {choice["code"] for choice in choices}:
        try:
            term = parse_term(chosen)
            choices.append({
                "code": int(term.code),
                "label": term.label,
                "note": "Your saved target",
                "recommended": False,
            })
        except ValueError:
            chosen = int(recommended.code)
    return choices, chosen


def _split_values(raw: str | None) -> list[str]:
    return [part.strip() for part in re.split(r"[,;\n]+", raw or "") if part.strip()]


def _parse_course_codes(raw: str | None) -> tuple[list[str], list[str]]:
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for value in _split_values(raw):
        code = normalize_course_code(value)
        if not re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", code):
            invalid.append(value)
        elif code not in seen:
            seen.add(code)
            valid.append(code)
    return valid, invalid


def _parse_unavailable_terms(
    raw: str | None, *, start: AcademicTerm, target: AcademicTerm
) -> tuple[list[str], list[str]]:
    valid: list[str] = []
    invalid: list[str] = []
    for value in _split_values(raw):
        try:
            term = parse_term(value)
        except ValueError:
            invalid.append(value)
            continue
        if not (start <= term <= target):
            invalid.append(value)
        elif term.code not in valid:
            valid.append(term.code)
    return valid, invalid


def _planner_offerings(storage: Any, codes: list[str] | None = None) -> list[dict[str, Any]]:
    freshness_as_of = datetime.now(timezone.utc)
    records: list[dict[str, Any]] = []
    for row in storage.get_course_offerings(codes):
        # A negative observation is authoritative only when its term import
        # completed. Otherwise absence remains unknown.
        if not row.get("offered") and not row.get("import_complete"):
            continue
        normalized = dict(row)
        normalized["source"] = (
            row.get("source_url") or "USC Schedule of Classes snapshot"
        )
        try:
            captured_at = datetime.fromisoformat(
                str(row.get("captured_at") or "").replace("Z", "+00:00")
            )
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=timezone.utc)
            age = freshness_as_of - captured_at.astimezone(timezone.utc)
            fresh = timedelta(0) <= age <= timedelta(days=14)
        except (TypeError, ValueError):
            fresh = False
        # Exact positive schedule evidence is current for only a short window.
        # Completed negative observations remain useful for the captured
        # schedule snapshot; OfferingIndex interprets their sign separately.
        normalized["fresh"] = fresh
        normalized["freshness_as_of"] = freshness_as_of.date().isoformat()
        records.append(normalized)
    return records


def _planner_prerequisites(
    storage: Any,
    *,
    catoid: int | None,
    codes: list[str],
) -> list[dict[str, Any]]:
    """Load only catalogue-matched, explicitly imported course records."""
    if catoid is None or not codes:
        return []
    return storage.get_course_catalog_records(
        int(catoid), sorted(set(codes))[:256]
    )


def _planning_course_universe(
    report: dict[str, Any], profile: dict[str, Any]
) -> list[str]:
    """Return the one course set used by every planning evidence source.

    Program and graduate-goal courses are persisted as explicit intended
    courses.  They must receive the same offering and prerequisite treatment
    as concrete STARS requirements; otherwise the auxiliary tools appear to
    add a course while the planner silently ignores its evidence.
    """
    raw_codes = [
        code
        for item in derive_remaining_items(report["data"])
        for code in item.get("concrete_options") or []
    ]
    raw_codes.extend(
        (profile.get("preferences") or {}).get("intended_course_codes") or []
    )
    codes: list[str] = []
    for raw in raw_codes:
        code = normalize_course_code(raw)
        if (
            re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", code)
            and code not in codes
        ):
            codes.append(code)
    return sorted(codes)


def _exact_catalogue_for_report(
    catalogue: dict[str, Any], summary: dict[str, Any] | None
) -> tuple[int | None, str | None]:
    """Resolve only the student's exact STARS catalogue year.

    A current catalogue remains useful for exploration, but it cannot verify
    requirements or prerequisites for a student governed by another year.
    """
    wanted = str((summary or {}).get("catalog_year_label") or "").strip()
    if not wanted:
        return None, None
    for row in catalogue.get("catalogues") or []:
        if str(row.get("label") or "").strip() == wanted and row.get("catoid"):
            return int(row["catoid"]), wanted
    return None, wanted


def _selected_raw_scenario(
    plan: dict[str, Any] | None, *, allow_stale: bool = False
) -> dict[str, Any] | None:
    if (
        not plan
        or plan.get("status") != "complete"
        or (plan.get("stale_at") and not allow_stale)
    ):
        return None
    scenarios = [
        row
        for row in (plan.get("result") or {}).get("scenarios") or []
        if isinstance(row, dict)
    ]
    if not scenarios:
        return None
    wanted = str(
        plan.get("selected_scenario_key")
        or scenarios[0].get("slug")
        or scenarios[0].get("name")
        or "recommended"
    ).strip().lower()
    return next(
        (
            row
            for row in scenarios
            if str(
                row.get("slug") or row.get("name") or "recommended"
            ).strip().lower()
            == wanted
        ),
        scenarios[0],
    )


def _input_hash(
    report: dict[str, Any],
    profile: dict[str, Any],
    offerings: list[dict[str, Any]],
    prerequisite_records: list[dict[str, Any]] | None = None,
) -> str:
    semantic_profile = {
        "target_term": profile.get("target_term"),
        "priority": profile.get("priority"),
        "max_units": profile.get("max_units"),
        "min_units": profile.get("min_units"),
        "summer_preference": profile.get("summer_preference"),
        "preferences": planner_semantic_preferences(
            profile.get("preferences") or {}
        ),
    }
    payload = {
        "report_uploaded_at": report.get("uploaded_at"),
        "report": report.get("data"),
        "profile": semantic_profile,
        "offerings": offerings,
        "prerequisite_records": prerequisite_records or [],
        "offering_freshness_as_of": (
            datetime.now(timezone.utc).date().isoformat() if offerings else None
        ),
        "planner_contract": 3,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _require_report(app: Any, user_id: int) -> dict[str, Any] | None:
    report = app.storage.get_stars_report(user_id)
    if not report:
        flash("Import and confirm your STARS report before building a plan.", "error")
    return report


def _assumption_context(
    app: Any,
    report: dict[str, Any],
    profile: dict[str, Any],
    *,
    prerequisite_records: list[dict[str, Any]] | None = None,
    prerequisite_catoid: int | None = None,
    prerequisite_catalogue_label: str | None = None,
) -> dict[str, Any]:
    summary = _report_summary(report) or {}
    remaining = derive_remaining_items(report["data"])
    concrete_codes = _planning_course_universe(report, profile)
    offerings = _planner_offerings(app.storage, concrete_codes)
    by_code: dict[str, list[dict[str, Any]]] = {}
    for row in offerings:
        by_code.setdefault(row["course_code"], []).append(row)

    catalogue_seasons_by_code: dict[str, tuple[str, ...]] = {}
    for record in prerequisite_records or []:
        if not isinstance(record, dict):
            continue
        code = normalize_course_code(record.get("course_code"))
        seasons = parse_catalogue_seasons(record.get("terms_offered"))
        if code and seasons:
            catalogue_seasons_by_code[code] = seasons

    schedule_items: list[dict[str, Any]] = []
    predicted = 0
    confirmed = 0
    for code in concrete_codes[:8]:
        rows = by_code.get(code, [])
        exact = [row for row in rows if row.get("term_code") == profile["target_term"]]
        positives = [row for row in rows if row.get("offered")]
        fresh_exact = [
            row for row in exact if row.get("offered") and row.get("fresh")
        ]
        catalogue_seasons = catalogue_seasons_by_code.get(code) or ()
        catalogue_label = format_season_list(catalogue_seasons)
        if fresh_exact:
            confirmed += 1
            detail = (
                f"Listed in {stars_parser.term_label(profile['target_term'])} in a "
                f"schedule snapshot captured {str(fresh_exact[-1].get('captured_at') or '')[:10] or 'recently'}."
            )
            if catalogue_label:
                detail += f" Catalogue seasons: {catalogue_label}."
            schedule_items.append({
                "title": code,
                "detail": detail,
                "state": "confirmed",
                "source_url": fresh_exact[-1].get("source_url"),
            })
        elif positives:
            predicted += 1
            seasons = sorted({row.get("season") for row in positives if row.get("season")})
            stale_target = any(row.get("offered") for row in exact)
            if stale_target:
                detail = (
                    f"An older {stars_parser.term_label(profile['target_term'])} snapshot exists, "
                    "but it is no longer current enough to confirm the target term."
                )
            elif catalogue_label:
                detail = (
                    f"The catalogue lists {catalogue_label}; historical schedule evidence "
                    f"also exists for {', '.join(str(s) for s in seasons if s) or 'other terms'}. "
                    "The target term is not confirmed."
                )
            else:
                detail = (
                    f"Historical evidence exists for {', '.join(str(s) for s in seasons if s) or 'other terms'}; "
                    "the target term is not confirmed."
                )
            schedule_items.append({
                "title": code,
                "detail": detail,
                "state": "predicted",
                "source_url": positives[-1].get("source_url"),
            })
        elif catalogue_label:
            predicted += 1
            schedule_items.append({
                "title": code,
                "detail": (
                    f"The catalogue lists {catalogue_label}. That guides placement, "
                    "but it is not a confirmed published section."
                ),
                "state": "predicted",
                "source_url": None,
            })
        else:
            schedule_items.append({
                "title": code,
                "detail": "No imported offering history yet. Placement will stay unverified.",
                "state": "review",
                "source_url": None,
            })
    if len(concrete_codes) > len(schedule_items):
        schedule_items.append({
            "title": f"{len(concrete_codes) - len(schedule_items)} more course options",
            "detail": "They will remain source-labelled in the generated plan.",
            "state": "review",
            "source_url": None,
        })
    if not schedule_items:
        schedule_items.append({
            "title": "No concrete course options were found",
            "detail": "STARS leaves these choices open; CoursePilot will show placeholders rather than invent courses.",
            "state": "review",
            "source_url": None,
        })

    checks = (report.get("summary") or {}).get("catalogue_checks") or []
    catalogue_items: list[dict[str, Any]] = []
    for label, kind in ((summary.get("major"), "Major"), (summary.get("minor"), "Minor")):
        if not label:
            continue
        check = next(
            (item for item in checks if (item.get("kind") or "").lower() == kind.lower()),
            None,
        )
        if check and check.get("program_title") and not check.get("error"):
            detail = (
                f"Candidate identity: {check['program_title']} in catalogue {check.get('catoid')}, "
                f"program {check.get('poid')}. Confirm that this is your declared program; "
                "its choose-N and double-counting rules are not fully structured."
            )
            state = "review"
            source_url = check.get("program_url")
        else:
            detail = (
                (check or {}).get("error")
                or "The exact catalogue program has not been verified for planning."
            )
            state = "review"
            source_url = (check or {}).get("program_url")
        catalogue_items.append({
            "title": f"{kind}: {label}",
            "detail": detail,
            "state": state,
            "source_url": source_url,
        })

    prerequisite_records = prerequisite_records or []
    if prerequisite_catoid is not None:
        records_by_code = {
            row.get("course_code"): row for row in prerequisite_records
        }
        verified_count = sum(
            1 for row in prerequisite_records if row.get("verified")
        )
        missing_count = sum(
            1 for code in concrete_codes if code not in records_by_code
        )
        review_count = len(prerequisite_records) - verified_count + missing_count
        catalogue_items.append({
            "title": "Course prerequisite coverage",
            "detail": (
                f"{verified_count} imported course record(s) are exact-only verified; "
                f"{review_count} planned course option(s) are missing or need review in "
                f"USC Catalogue {prerequisite_catalogue_label or prerequisite_catoid}."
            ),
            "state": "confirmed" if review_count == 0 and concrete_codes else "review",
            "source_url": None,
        })

    preferences = profile.get("preferences") or {}
    preference_items = [
        {
            "title": f"Graduate by {stars_parser.term_label(profile['target_term'])}",
            "detail": f"{profile['min_units']}–{profile['max_units']} units in fall or spring; summer preference: {profile['summer_preference']}.",
            "state": "predicted",
            "source_url": None,
        }
    ]
    if preferences.get("unavailable_terms"):
        preference_items.append({
            "title": "Terms to keep open",
            "detail": preferences["unavailable_terms"],
            "state": "predicted",
            "source_url": None,
        })
    if preferences.get("intended_courses"):
        preference_items.append({
            "title": "Courses you intend to take",
            "detail": preferences["intended_courses"],
            "state": "predicted",
            "source_url": None,
        })
    deferred_preferences: list[str] = []
    if preferences.get("avoid_early"):
        deferred_preferences.append("avoid early classes")
    if preferences.get("avoid_evening"):
        deferred_preferences.append("avoid evening classes")
    if preferences.get("avoid_friday"):
        deferred_preferences.append("avoid Friday classes")
    if preferences.get("preferred_instructors"):
        deferred_preferences.append("preferred instructors")
    if preferences.get("avoid_instructors"):
        deferred_preferences.append("instructors to avoid")
    if deferred_preferences:
        preference_items.append({
            "title": "Ready for published-section comparison",
            "detail": (
                f"Saved: {', '.join(deferred_preferences)}. They will rank real USC "
                "sections after instructors and meeting times are published; they do not "
                "change future course placement."
            ),
            "state": "review",
            "source_url": None,
        })

    unresolved = [item for item in remaining if item.get("needs_verification")]
    no_history = sum(
        1
        for code in concrete_codes
        if not by_code.get(code) and code not in catalogue_seasons_by_code
    )
    catalogue_review = sum(1 for item in catalogue_items if item["state"] == "review")
    groups = [
        {
            "title": "Student record",
            "note": "Completed, in-progress, and outstanding work comes from the report you confirmed.",
            "badge": "STARS report",
            "badge_class": "official",
            "items": [{
                "title": f"{summary.get('major') or 'Program'} · catalogue year {summary.get('catalog_year_label') or report.get('catalog_year') or 'unknown'}",
                "detail": f"{len(remaining)} outstanding planning items were derived from the report imported {report.get('uploaded_at', '')[:10]}.",
                "state": "confirmed",
                "source_url": None,
            }],
        },
        {
            "title": "Academic requirements",
            "note": "A catalogue identity candidate requires your review and is not a fully normalized rule tree.",
            "badge": "USC Catalogue",
            "badge_class": "official" if catalogue_items and not catalogue_review else "review",
            "items": catalogue_items or [{
                "title": "No declared program match",
                "detail": "Review the STARS header before planning.",
                "state": "review",
                "source_url": None,
            }],
        },
        {
            "title": "Course availability",
            "note": (
                "Only an exact published-term record is confirmed. Catalogue seasons "
                "and schedule history guide placement, but neither confirms a future section."
            ),
            "badge": "Schedule evidence",
            "badge_class": (
                "predicted"
                if offerings or catalogue_seasons_by_code
                else "review"
            ),
            "items": schedule_items,
        },
        {
            "title": "Your constraints",
            "note": "These are preferences you supplied, not USC rules.",
            "badge": "Your assumptions",
            "badge_class": "assumption",
            "items": preference_items,
        },
    ]
    missing_offering_codes = [
        code
        for code in concrete_codes
        if code not in by_code and code not in catalogue_seasons_by_code
    ]
    missing_prerequisite_codes = []
    if prerequisite_catoid is not None:
        have_prereq = {
            normalize_course_code(row.get("course_code"))
            for row in (prerequisite_records or [])
            if isinstance(row, dict)
        }
        missing_prerequisite_codes = [
            code for code in concrete_codes if code not in have_prereq
        ]
    programs_url = None
    if prerequisite_catoid is not None:
        try:
            programs_url = app.catalogue.programs_list_url(prerequisite_catoid)
        except Exception:  # noqa: BLE001 - UI hint only
            programs_url = (
                f"https://catalogue.usc.edu/content.php?"
                f"catoid={prerequisite_catoid}&navoid=9396"
            )
    evidence_summary = (
        (profile.get("preferences") or {}).get("offering_evidence_last_summary")
        if isinstance(profile.get("preferences"), dict)
        else None
    )
    return {
        "assumption_groups": groups,
        "coverage": {
            "confirmed": confirmed,
            "predicted": predicted,
            "needs_review": len(unresolved) + no_history + catalogue_review,
        },
        "blockers": unresolved,
        "offerings": offerings,
        "prerequisite_records": prerequisite_records,
        "concrete_codes": concrete_codes,
        "missing_offering_codes": missing_offering_codes[:24],
        "missing_prerequisite_codes": missing_prerequisite_codes[:24],
        "prerequisite_catoid": prerequisite_catoid,
        "prerequisite_catalogue_label": prerequisite_catalogue_label,
        "programs_list_url": programs_url,
        "has_program_index": (
            prerequisite_catoid is not None
            and app.catalogue.has_program_index(prerequisite_catoid)
        ),
        "evidence_summary": evidence_summary,
    }


def _workspace_context(
    app: Any,
    report: dict[str, Any] | None,
    profile: dict[str, Any],
    latest_plan: dict[str, Any] | None,
    catalogue: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build one compact status model for the integrated student workspace."""
    if not report:
        return {
            "target_label": None,
            "catalogue_label": None,
            "catalogue_exact": False,
            "course_count": 0,
            "offering_covered": 0,
            "offering_missing": 0,
            "prerequisite_verified": 0,
            "prerequisite_missing": 0,
            "next_term_label": None,
            "next_term_url": None,
            "selected_scenario_name": None,
            "program_goal_name": None,
            "graduate_goal_name": None,
        }

    summary = _report_summary(report) or {}
    preferences = profile.get("preferences") or {}
    codes = _planning_course_universe(report, profile)
    offering_rows = _planner_offerings(app.storage, codes)
    offering_codes = {
        row.get("course_code") for row in offering_rows if row.get("offered")
    }
    exact_catoid, exact_label = _exact_catalogue_for_report(
        catalogue or {}, summary
    )
    prerequisite_records = _planner_prerequisites(
        app.storage, catoid=exact_catoid, codes=codes
    )
    verified_prerequisites = {
        normalize_course_code(row.get("course_code"))
        for row in prerequisite_records
        if row.get("verified") and not row.get("needs_review")
    }

    selected = _selected_raw_scenario(latest_plan)
    next_term_label = None
    if selected:
        for term in selected.get("terms") or []:
            if isinstance(term, dict) and _planned_course_codes(term):
                next_term_label = (
                    term.get("label")
                    or stars_parser.term_label(term.get("term"))
                )
                break
    try:
        target_label = (
            stars_parser.term_label(profile.get("target_term"))
            if profile.get("target_term")
            else None
        )
    except (TypeError, ValueError):
        target_label = None

    return {
        "target_label": target_label,
        "catalogue_label": exact_label or summary.get("catalog_year_label"),
        "catalogue_exact": exact_catoid is not None,
        "course_count": len(codes),
        "offering_covered": len({code for code in codes if code in offering_codes}),
        "offering_missing": len({code for code in codes if code not in offering_codes}),
        "prerequisite_verified": len(
            {code for code in codes if code in verified_prerequisites}
        ),
        "prerequisite_missing": len(
            {code for code in codes if code not in verified_prerequisites}
        ),
        "next_term_label": next_term_label,
        "next_term_url": url_for("plan_next_term") if selected else None,
        "selected_scenario_name": (
            _scenario_display_label(
                str(selected.get("slug") or selected.get("name") or "plan"),
                selected.get("name") or "Plan",
            )
            if selected
            else None
        ),
        "program_goal_name": (
            (preferences.get("program_goal") or {}).get("title")
        ),
        "graduate_goal_name": (
            (preferences.get("graduate_goal") or {}).get("program_name")
        ),
    }


def register_planner_routes(
    app: Any,
    *,
    login_required: Callable[..., Any],
    current_user: Callable[[], Any],
    current_catalogue: Callable[[], dict[str, Any]],
    crosscheck_catoid: Callable[[dict[str, Any], dict[str, Any] | None], tuple[int | None, str | None]],
    reverify_catalogue_checks: Callable[[int], None] | None = None,
    degree_page_context: Callable[[Any], dict[str, Any]] | None = None,
) -> None:
    """Register the guided planner without expanding ``web.py`` further."""

    @app.route("/plan", endpoint="plan_home")
    @login_required
    def plan_home():
        user = current_user()
        report = app.storage.get_stars_report(user.id)
        profile = _profile(app.storage, user.id)
        latest_plan = app.storage.latest_plan_scenario(user.id)
        workspace = _workspace_context(
            app,
            report,
            profile,
            latest_plan,
            current_catalogue() if report else None,
        )
        fresh_plan = _selected_raw_scenario(latest_plan) is not None
        if not report:
            timeline_url = url_for("plan_home")
        elif fresh_plan:
            timeline_url = url_for("plan_result", scenario_id=latest_plan["id"])
        else:
            timeline_url = url_for("plan_goal")
        degree_ctx = degree_page_context(user) if degree_page_context else {
            "report": report,
            "draft": app.storage.get_stars_draft(user.id),
            "summary": _report_summary(report),
            "catalogue": current_catalogue() if report else None,
            "targets": [],
            "crosscheck_label": None,
            "catalogue_context": {"exact_match": False},
            "catalogue_status": "pending",
            "term_label": stars_parser.term_label,
            "outstanding_items": stars_parser.outstanding_items,
        }
        return render_template(
            "plan_home.html",
            latest_plan=latest_plan,
            workspace=workspace,
            timeline_url=timeline_url,
            **degree_ctx,
        )

    @app.route("/plan/next-term", endpoint="plan_next_term")
    @login_required
    def plan_next_term():
        """Open the first saved plan term USC is currently publishing."""
        user = current_user()
        plan = app.storage.latest_plan_scenario(user.id)
        selected = _selected_raw_scenario(plan)
        if not selected:
            flash("Build or refresh your term plan before choosing sections.", "error")
            return redirect(url_for("plan_home"))
        try:
            active_codes = {
                int(term.term_code) for term in app.usc_client.get_active_terms()
            }
        except USCAPIError as exc:
            flash(f"USC's published terms could not be loaded: {exc}", "error")
            return redirect(url_for("plan_result", scenario_id=plan["id"]))
        scenario_key = str(
            selected.get("slug") or selected.get("name") or "recommended"
        ).strip().lower()
        planned_terms = [
            term
            for term in selected.get("terms") or []
            if isinstance(term, dict) and _planned_course_codes(term)
        ]
        for term in sorted(
            planned_terms,
            key=lambda row: int(row.get("term") or 0),
        ):
            try:
                term_code = int(term.get("term"))
            except (TypeError, ValueError):
                continue
            if term_code in active_codes:
                return redirect(url_for(
                    "plan_sections",
                    scenario_id=plan["id"],
                    term_code=term_code,
                    scenario=scenario_key,
                ))
        flash(
            "USC has not published sections for a term in your saved plan yet. "
            "Your historical placements remain estimates until a term is published.",
            "info",
        )
        return redirect(url_for("plan_result", scenario_id=plan["id"]))

    @app.route("/plan/start", endpoint="plan_start")
    @login_required
    def plan_start():
        user = current_user()
        report = _require_report(app, user.id)
        if not report:
            return redirect(url_for("degree"))
        in_progress = [
            course
            for course in stars_parser.transcript_courses(report["data"])
            if course.get("in_progress")
        ]
        return render_template(
            "plan_start.html",
            report=report,
            summary=_report_summary(report),
            in_progress_courses=in_progress,
        )

    @app.route("/plan/goal", methods=["GET", "POST"], endpoint="plan_goal")
    @login_required
    def plan_goal():
        user = current_user()
        report = _require_report(app, user.id)
        if not report:
            return redirect(url_for("degree"))
        profile = _profile(app.storage, user.id)
        choices, selected = _target_choices(report["data"], profile.get("target_term"))
        if request.method == "POST":
            try:
                target = parse_term(request.form.get("target_term"))
            except ValueError:
                flash("Choose a valid graduation term.", "error")
                return redirect(url_for("plan_goal"))
            if target < _planning_start(report["data"]):
                flash("Choose a graduation term after your current in-progress work.", "error")
                return redirect(url_for("plan_goal"))
            priority = (request.form.get("priority") or "balanced").strip()
            if priority not in {row[0] for row in _PRIORITIES}:
                priority = "balanced"
            app.storage.save_plan_profile(
                user.id,
                target_term=int(target.code),
                priority=priority,
                max_units=profile["max_units"],
                min_units=profile["min_units"],
                summer_preference=profile["summer_preference"],
                preferences=profile.get("preferences"),
            )
            return redirect(url_for("plan_preferences"))
        return render_template(
            "plan_goal.html",
            term_choices=choices,
            selected_target=selected,
            selected_priority=profile["priority"],
            priorities=_PRIORITIES,
        )

    @app.route(
        "/plan/preferences", methods=["GET", "POST"], endpoint="plan_preferences"
    )
    @login_required
    def plan_preferences():
        user = current_user()
        report = _require_report(app, user.id)
        if not report:
            return redirect(url_for("degree"))
        profile = _profile(app.storage, user.id)
        if not profile.get("target_term"):
            return redirect(url_for("plan_goal"))
        if request.method == "POST":
            try:
                minimum = int(request.form.get("min_units", "12"))
                maximum = int(request.form.get("max_units", "16"))
            except ValueError:
                minimum, maximum = -1, -1
            if not (0 <= minimum <= maximum <= 24) or maximum < 4:
                flash("Choose a maximum of 4–24 units and a minimum no higher than it.", "error")
                return redirect(url_for("plan_preferences"))
            summer = (request.form.get("summer_preference") or "maybe").strip()
            if summer not in {row[0] for row in _SUMMER_OPTIONS}:
                summer = "maybe"
            intended, invalid_courses = _parse_course_codes(
                request.form.get("intended_courses")
            )
            target = parse_term(profile["target_term"])
            unavailable, invalid_terms = _parse_unavailable_terms(
                request.form.get("unavailable_terms"),
                start=_planning_start(report["data"]),
                target=target,
            )
            if invalid_courses:
                flash(
                    "Use course codes like ECON 351. Check: "
                    + ", ".join(invalid_courses[:4]),
                    "error",
                )
                return redirect(url_for("plan_preferences"))
            if invalid_terms:
                flash(
                    "Use terms inside this plan like Fall 2027. Check: "
                    + ", ".join(invalid_terms[:4]),
                    "error",
                )
                return redirect(url_for("plan_preferences"))
            preferences = dict(profile.get("preferences") or {})
            preferences.update({
                "unavailable_terms": ", ".join(stars_parser.term_label(code) for code in unavailable),
                "unavailable_term_codes": unavailable,
                "intended_courses": ", ".join(intended),
                "intended_course_codes": intended,
                "avoid_early": request.form.get("avoid_early") == "1",
                "avoid_evening": request.form.get("avoid_evening") == "1",
                "avoid_friday": request.form.get("avoid_friday") == "1",
            })
            # Instructor preferences are retired: ratings now come straight
            # from Rate My Professors. Remove legacy free-text fields so an
            # old value cannot silently reorder section results.
            preferences.pop("preferred_instructors", None)
            preferences.pop("avoid_instructors", None)
            app.storage.save_plan_profile(
                user.id,
                target_term=profile["target_term"],
                priority=profile["priority"],
                max_units=maximum,
                min_units=minimum,
                summer_preference=summer,
                preferences=preferences,
            )
            return redirect(url_for("plan_assumptions"))
        return render_template(
            "plan_preferences.html",
            profile=profile,
            preferences=profile.get("preferences") or {},
            summer_options=_SUMMER_OPTIONS,
        )

    def _save_plan_preferences(user_id: int, profile: dict[str, Any], preferences: dict) -> dict[str, Any]:
        app.storage.save_plan_profile(
            user_id,
            target_term=profile["target_term"],
            priority=profile["priority"],
            max_units=profile["max_units"],
            min_units=profile["min_units"],
            summer_preference=profile["summer_preference"],
            preferences=preferences,
        )
        return _profile(app.storage, user_id)

    def _maybe_refresh_offerings(
        user_id: int,
        report: dict[str, Any],
        profile: dict[str, Any],
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        codes = _planning_course_universe(report, profile)
        if not codes or not profile.get("target_term"):
            return profile
        try:
            summary, prefs = refresh_plan_offering_evidence(
                storage=app.storage,
                client=app.usc_client,
                target_term=profile["target_term"],
                course_codes=codes,
                force=force,
                preferences=profile.get("preferences") or {},
            )
        except (ImportInputError, USCAPIError, ValueError) as exc:
            flash(
                f"Schedule evidence could not be refreshed automatically: {exc}",
                "warning",
            )
            return profile
        if summary is None:
            return profile
        profile = _save_plan_preferences(user_id, profile, prefs)
        if summary.imported:
            flash(
                f"Updated schedule evidence for {prefs['offering_evidence_last_summary']['course_count']} "
                f"planned courses across "
                f"{prefs['offering_evidence_last_summary']['term_count']} terms "
                f"({summary.available} offered, {summary.unavailable} not listed).",
                "success",
            )
        elif summary.failed:
            flash(
                "USC’s schedule API did not return usable evidence for some courses. "
                "Those rows stay unverified instead of guessing.",
                "warning",
            )
        return profile

    def _import_catalogue_for_plan(
        user: Any,
        *,
        expected_catoid: int | None,
        expected_label: str | None,
    ) -> None:
        source_url = (request.form.get("source_url") or "").strip()
        upload = request.files.get("catalogue_html")
        if not source_url or upload is None or not upload.filename:
            flash(
                "Paste the USC catalogue URL and choose the saved HTML Only file.",
                "error",
            )
            return
        if Path(upload.filename).suffix.lower() not in {".html", ".htm"}:
            flash(
                "Save the USC page as Webpage, HTML Only (.html), not .mhtml.",
                "error",
            )
            return
        try:
            identity = catalogue_imports.classify_source_url(source_url)
            if expected_catoid is not None and identity.catoid != expected_catoid:
                flash(
                    f"That page is catalogue ID {identity.catoid}, but your STARS "
                    f"report needs {expected_label or expected_catoid}. Switch the "
                    "USC catalogue year and try again.",
                    "error",
                )
                return
            years = catalogue_imports.catalogue_year_choices(
                app.storage, Path(app.storage.db_path).parent
            )
            known = next(
                (row for row in years if int(row["catoid"]) == identity.catoid),
                None,
            )
            catalogue_label = (
                str(known["label"])
                if known is not None
                else catalogue_imports.normalize_catalogue_label(
                    expected_label
                    or request.form.get("custom_catalogue_label")
                    or ""
                )
            )
            if not catalogue_import_lock_acquired():
                flash("Another catalogue import is running. Try again shortly.", "error")
                return
            temp_path = None
            try:
                temp_path = catalogue_imports.save_temporary_html(
                    upload.stream, Path(app.storage.db_path).parent
                )
                outcome = catalogue_imports.import_saved_page(
                    temp_path,
                    expected_kind=identity.kind,
                    source_url=source_url,
                    catoid=identity.catoid,
                    catalogue_label=catalogue_label,
                    storage=app.storage,
                    catalogue_client=app.catalogue,
                )
                catalogue_imports.register_catalogue_year(
                    app.storage,
                    catoid=identity.catoid,
                    catalogue_label=catalogue_label,
                )
                flash(f"{outcome.heading}. {outcome.message}", outcome.category)
                app.storage.log_event(
                    "info",
                    "plan",
                    outcome.event_message,
                    user_id=user.id,
                    username=user.username,
                )
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                catalogue_imports.catalogue_import_lock.release()
        except (
            catalogue_imports.CatalogueImportError,
            OSError,
            ValueError,
        ) as exc:
            flash(str(exc).strip() or "CoursePilot could not import that page.", "error")

    def catalogue_import_lock_acquired() -> bool:
        return catalogue_imports.catalogue_import_lock.acquire(blocking=False)

    @app.route(
        "/plan/assumptions", methods=["GET", "POST"], endpoint="plan_assumptions"
    )
    @login_required
    def plan_assumptions():
        user = current_user()
        report = _require_report(app, user.id)
        if not report:
            return redirect(url_for("degree"))
        profile = _profile(app.storage, user.id)
        if not profile.get("target_term"):
            return redirect(url_for("plan_goal"))
        catalogue = current_catalogue()
        prerequisite_catoid, prerequisite_label = _exact_catalogue_for_report(
            catalogue, _report_summary(report)
        )

        if request.method == "POST":
            action = (request.form.get("form_action") or "build").strip()
            if action == "refresh_evidence":
                profile = _maybe_refresh_offerings(
                    user.id, report, profile, force=True
                )
                return redirect(url_for("plan_assumptions"))
            if action == "import_catalogue":
                _import_catalogue_for_plan(
                    user,
                    expected_catoid=prerequisite_catoid,
                    expected_label=prerequisite_label,
                )
                if reverify_catalogue_checks is not None:
                    try:
                        reverify_catalogue_checks(user.id)
                    except Exception:  # noqa: BLE001 - import already succeeded
                        app.logger.exception(
                            "Could not re-verify catalogue checks after import"
                        )
                return redirect(url_for("plan_assumptions"))

        # Gather schedule evidence automatically when the Review step opens
        # (or when building) so students are not sent to a CLI first.
        profile = _maybe_refresh_offerings(user.id, report, profile, force=False)

        prerequisite_codes = _planning_course_universe(report, profile)
        prerequisite_records = _planner_prerequisites(
            app.storage,
            catoid=prerequisite_catoid,
            codes=prerequisite_codes,
        )
        context = _assumption_context(
            app,
            report,
            profile,
            prerequisite_records=prerequisite_records,
            prerequisite_catoid=prerequisite_catoid,
            prerequisite_catalogue_label=prerequisite_label,
        )
        if request.method == "GET":
            return render_template("plan_assumptions.html", **context)

        offerings = context["offerings"]
        digest = _input_hash(
            report, profile, offerings, prerequisite_records
        )
        cached = app.storage.find_plan_scenario_by_hash(user.id, digest)
        if cached:
            flash("Loaded the matching saved plan.", "success")
            return redirect(url_for("plan_result", scenario_id=cached["id"]))
        job_id = app.storage.create_planner_job(user.id, digest)
        if not app.storage.start_planner_job(job_id, user.id):
            app.storage.finish_planner_job(
                job_id, user.id, error_summary="Another planning job is running."
            )
            flash("Another plan is being built. Try again in a moment.", "error")
            return redirect(url_for("plan_assumptions"))
        preferences = profile.get("preferences") or {}
        try:
            result = build_graduation_plans(
                report["data"],
                profile["target_term"],
                start_term=_planning_start(report["data"]).code,
                max_units=profile["max_units"],
                min_units=profile["min_units"],
                summer_preference=profile["summer_preference"],
                unavailable_terms=preferences.get("unavailable_term_codes") or [],
                offering_records=offerings,
                prerequisite_records=prerequisite_records,
                intended_courses=preferences.get("intended_course_codes") or [],
                priority=profile["priority"],
            )
            versions = {
                "stars_uploaded_at": report.get("uploaded_at"),
                "catalogue_checks": [
                    {
                        "catoid": item.get("catoid"),
                        "poid": item.get("poid"),
                        "checked_at": item.get("checked_at"),
                        "program_source_sha256": item.get(
                            "program_source_sha256"
                        ),
                    }
                    for item in (report.get("summary") or {}).get("catalogue_checks") or []
                ],
                "offerings_captured_at": max(
                    (row.get("captured_at") or "" for row in offerings), default=""
                ),
                "planner_version": result.get("planner_version"),
                "course_catalog": (
                    app.storage.course_catalog_dataset_version(
                        prerequisite_catoid
                    )
                    if prerequisite_catoid is not None
                    else None
                ),
            }
            scenario_id = app.storage.save_plan_scenario(
                user.id,
                name="Graduation plan",
                input_hash=digest,
                status="complete",
                result=result,
                confidence_summary="Advisor review required",
                warnings=result.get("warnings") or [],
                data_versions=versions,
            )
            app.storage.finish_planner_job(
                job_id, user.id, scenario_id=scenario_id
            )
        except Exception as exc:
            app.logger.exception("Planner failed for user %s", user.id)
            app.storage.finish_planner_job(
                job_id, user.id, error_summary=str(exc)[:500]
            )
            flash(f"CoursePilot could not build that plan: {exc}", "error")
            return redirect(url_for("plan_assumptions"))
        return redirect(url_for("plan_result", scenario_id=scenario_id))

    _register_result_route(app, login_required, current_user)
    _register_published_sections_routes(app, login_required, current_user)
    _register_program_route(
        app, login_required, current_user, current_catalogue, crosscheck_catoid
    )
    _register_graduate_route(app, login_required, current_user)


def _display_number(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return str(int(number)) if number.is_integer() else f"{number:.1f}"


_SCENARIO_DISPLAY_LABELS = {
    "recommended": "Balanced",
    "faster": "Fewer terms first",
    "lighter": "Lighter terms first",
}


def _scenario_display_label(key: str, fallback: str | None = None) -> str:
    normalized = str(key or "").strip().lower()
    return _SCENARIO_DISPLAY_LABELS.get(
        normalized,
        fallback or normalized.replace("_", " ").title() or "Plan",
    )


def _short_item_list(items: list[str], *, limit: int = 4) -> str:
    unique = list(dict.fromkeys(item for item in items if item))
    shown = unique[:limit]
    if not shown:
        return "the courses shown"
    rendered = ", ".join(shown)
    remaining = len(unique) - len(shown)
    if remaining:
        rendered += f", and {remaining} more"
    return rendered


def _warning_views(
    root_warnings: list[str], scenario: dict[str, Any]
) -> list[dict[str, Any]]:
    views: list[dict[str, Any]] = []
    seen: set[str] = set()
    prerequisite_coverage_items: list[str] = []
    for bottleneck in scenario.get("bottlenecks") or []:
        message = re.sub(
            r"\s+",
            " ",
            str(bottleneck.get("message") or "This item needs review."),
        ).strip()
        if not message or message in seen:
            continue
        seen.add(message)
        kind = str(bottleneck.get("type") or "").strip().lower()
        item = str(
            bottleneck.get("item")
            or bottleneck.get("term_label")
            or "this plan item"
        ).strip()
        if kind == "prerequisite_coverage":
            prerequisite_coverage_items.append(item)
            continue
        if kind == "minimum_units":
            title = f"Adjust the load for {item}"
        elif kind == "prerequisite_missing":
            title = f"Add a prerequisite for {item}"
        elif kind in {"prerequisite_cycle", "prerequisite_order"}:
            title = f"Fix the course order for {item}"
        elif kind == "capacity":
            title = f"Make room for {item}"
        else:
            title = f"Review {item}"
        views.append({
            "severity": "blocker",
            "label": "Fix first",
            "title": title,
            "detail": message,
            "action_url": url_for("plan_preferences"),
            "action_label": "Edit settings",
        })

    if prerequisite_coverage_items:
        count = len(list(dict.fromkeys(prerequisite_coverage_items)))
        noun = "course" if count == 1 else "courses"
        views.append({
            "severity": "risk",
            "label": "Verify",
            "title": f"Check prerequisites for {count} {noun}",
            "detail": (
                "CoursePilot does not have verified prerequisite coverage for "
                f"{_short_item_list(prerequisite_coverage_items)}. Check the matching "
                "USC Catalogue before relying on their order."
            ),
            "action_url": None,
            "action_label": None,
        })

    course_rows = [
        course
        for term in scenario.get("terms") or []
        for course in term.get("courses") or []
        if isinstance(course, dict)
    ]
    placeholder_count = sum(
        bool(course.get("is_placeholder")) for course in course_rows
    )
    future_course_codes = list(dict.fromkeys(
        str(course.get("course_code") or "").strip()
        for course in course_rows
        if course.get("course_code") and course.get("offering_status") != "confirmed"
    ))
    estimated_unit_count = sum(
        bool(course.get("units_estimated")) for course in course_rows
    )
    has_academic_rule_scope = any(
        "prerequisites are evaluated only" in str(message).casefold()
        for message in root_warnings
    )

    if placeholder_count:
        noun = "course choice" if placeholder_count == 1 else "course choices"
        views.append({
            "severity": "risk",
            "label": "Choose",
            "title": f"Make {placeholder_count} specific {noun}",
            "detail": (
                "Some STARS requirements do not name one exact course. Confirm each "
                "choice in STARS or with your advisor."
            ),
            "action_url": None,
            "action_label": None,
        })

    if future_course_codes:
        count = len(future_course_codes)
        noun = "course" if count == 1 else "courses"
        views.append({
            "severity": "risk",
            "label": "Confirm",
            "title": f"Confirm future offerings for {count} {noun}",
            "detail": (
                "Published-term evidence is not available for "
                f"{_short_item_list(future_course_codes)}. Confirm each course after "
                "USC publishes that term."
            ),
            "action_url": None,
            "action_label": None,
        })

    if estimated_unit_count:
        noun = "item" if estimated_unit_count == 1 else "items"
        views.append({
            "severity": "risk",
            "label": "Verify",
            "title": f"Check estimated units for {estimated_unit_count} {noun}",
            "detail": "Some course units are estimates, so the term totals may change.",
            "action_url": None,
            "action_label": None,
        })

    if has_academic_rule_scope:
        views.append({
            "severity": "risk",
            "label": "Verify",
            "title": "Check USC academic rules",
            "detail": (
                "CoursePilot cannot verify every prerequisite, co-requisite, "
                "restriction, repeat-credit, or double-counting rule. Use your "
                "catalogue year and STARS."
            ),
            "action_url": None,
            "action_label": None,
        })

    other_notes: list[str] = []
    for message in [*(scenario.get("warnings") or []), *root_warnings]:
        clean = re.sub(r"\s+", " ", str(message)).strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        folded = clean.casefold()
        # Structured bottlenecks above are more useful than the solver's
        # repeated scenario-level count of the same findings.
        if "scenario has" in folded and "bottleneck" in folded:
            continue
        if any(
            phrase in folded
            for phrase in (
                "no prerequisite records were supplied",
                "lacks verified prerequisite coverage",
                "explicit verified empty list",
            )
        ) and prerequisite_coverage_items:
            continue
        if placeholder_count and any(
            phrase in folded
            for phrase in (
                "wildcard",
                "course-choice",
                "course choice",
                "concrete course",
                "stars rule",
            )
        ):
            continue
        if future_course_codes and any(
            phrase in folded
            for phrase in (
                "no offering records were supplied",
                "future placement",
                "future course availability",
            )
        ):
            continue
        if estimated_unit_count and any(
            phrase in folded
            for phrase in (
                "course-unit value is estimated",
                "load totals",
            )
        ):
            continue
        if has_academic_rule_scope and any(
            phrase in folded
            for phrase in (
                "no prerequisite records were supplied",
                "prerequisites are evaluated only",
                "at least one verified prerequisite",
                "co-requisite",
                "repeat-credit",
                "double-counting",
            )
        ):
            continue

        other_notes.append(clean)

    if other_notes:
        if len(other_notes) == 1:
            first_sentence = other_notes[0].split(". ", 1)[0].rstrip(".")
            title = (
                first_sentence
                if first_sentence and len(first_sentence) <= 90
                else "Review one more planner note"
            )
        else:
            title = f"Review {len(other_notes)} additional planner notes"
        views.append({
            "severity": "note",
            "label": "Note" if len(other_notes) == 1 else "Notes",
            "title": title,
            "detail": other_notes[0] if len(other_notes) == 1 else None,
            "details": other_notes if len(other_notes) > 1 else [],
            "action_url": None,
            "action_label": None,
        })
    return views


def _scenario_view(
    result: dict[str, Any], scenario: dict[str, Any]
) -> dict[str, Any]:
    terms: list[dict[str, Any]] = []
    for term in scenario.get("terms") or []:
        # Empty summers add noise; a planned or explicitly unavailable summer
        # remains visible because it changes the story of the plan.
        if term.get("season") == "Summer" and not term.get("courses") and term.get("status") != "unavailable":
            continue
        courses: list[dict[str, Any]] = []
        for course in term.get("courses") or []:
            code = course.get("course_code") or course.get("label") or "Course choice"
            requirement = course.get("detail") or course.get("requirement") or "Requirement to verify"
            confidence = course.get("confidence") or "needs_verification"
            offering_status = course.get("offering_status")
            reasons = course.get("reason") or []
            if isinstance(reasons, str):
                reasons = [reasons]
            sources = course.get("source") or []
            evidence = course.get("source_summary") or ", ".join(
                str(source.get("label"))
                for source in sources
                if isinstance(source, dict) and source.get("label")
            )
            catalogue_season_evidence = any(
                "catalogue terms offered" in str(source.get("label") or "").lower()
                for source in sources
                if isinstance(source, dict)
            )
            if confidence == "confirmed" and offering_status == "confirmed":
                confidence_label, source_class = "Published term", "official"
            elif confidence == "likely" and catalogue_season_evidence:
                confidence_label, source_class = "Catalogue seasons", "predicted"
            elif confidence == "likely":
                confidence_label, source_class = "Past pattern", "predicted"
            elif confidence == "possible":
                confidence_label, source_class = "Limited history", "predicted"
            elif course.get("user_intended"):
                confidence_label, source_class = "Your choice", "assumption"
            else:
                confidence_label, source_class = "Needs review", "review"
            prerequisite_rows = course.get("prerequisites") or []
            prerequisite_coverage = course.get("prerequisite_coverage")
            if prerequisite_rows:
                prerequisite_summary = ", ".join(
                    f"{row.get('course_code')} ({str(row.get('status') or 'review').replace('_', ' ')})"
                    for row in prerequisite_rows
                    if isinstance(row, dict) and row.get("course_code")
                )
            elif prerequisite_coverage == "verified":
                prerequisite_summary = "The imported official record explicitly lists no prerequisites."
            elif course.get("course_code"):
                prerequisite_summary = "No exact-only verified prerequisite record is available."
            else:
                prerequisite_summary = "Not applicable until a specific course is selected."
            alternatives = [
                option
                for option in course.get("source_options") or []
                if normalize_course_code(option) != normalize_course_code(
                    code
                )
            ]
            try:
                unit_value = float(course.get("units") or 0)
            except (TypeError, ValueError):
                unit_value = 0.0
            courses.append({
                "code": code,
                "units": _display_number(course.get("units")),
                "_unit_value": unit_value,
                "group_count": 1,
                "units_estimated": bool(course.get("units_estimated")),
                "is_placeholder": bool(course.get("is_placeholder")),
                "purpose": requirement,
                "requirement": course.get("requirement") or requirement,
                "placement_reason": " ".join(dict.fromkeys(str(reason) for reason in reasons if reason))
                or "Placed within the available unit limit.",
                "evidence": evidence or "No supporting offering record",
                "alternatives": alternatives[:8],
                "prerequisites": prerequisite_summary,
                "prerequisite_source": course.get("prerequisite_source"),
                "needs_review": bool(course.get("needs_verification")),
                "confidence_label": confidence_label,
                "source_class": source_class,
                "can_schedule": bool(course.get("course_code") and offering_status == "confirmed"),
                "lookup_code": str(course.get("course_code") or "").replace(" ", "-"),
            })

        # Repeated unresolved slots are useful information, but repeating the
        # same placeholder row makes the result look more certain and much
        # denser than it is. Group only rows whose requirement and evidence
        # are otherwise identical.
        grouped_courses: list[dict[str, Any]] = []
        placeholder_groups: dict[tuple[Any, ...], dict[str, Any]] = {}
        for course in courses:
            if not course["is_placeholder"]:
                grouped_courses.append(course)
                continue
            group_key = (
                course["code"],
                course["purpose"],
                course["requirement"],
                course["evidence"],
                tuple(course["alternatives"]),
                course["prerequisites"],
                course["prerequisite_source"],
                course["confidence_label"],
                course["source_class"],
            )
            grouped = placeholder_groups.get(group_key)
            if grouped is None:
                placeholder_groups[group_key] = course
                grouped_courses.append(course)
                continue
            grouped["group_count"] += 1
            grouped["_unit_value"] += course["_unit_value"]
            grouped["units"] = _display_number(grouped["_unit_value"])
            grouped["units_estimated"] = bool(
                grouped["units_estimated"] or course["units_estimated"]
            )
            grouped["code"] = f"Choose {grouped['group_count']} courses"
            grouped["placement_reason"] = (
                "These slots share the same STARS item and evidence. Each still "
                "needs a specific course."
            )
        courses = grouped_courses
        for course in courses:
            course.pop("_unit_value", None)

        units = float(term.get("planned_units") or 0)
        if units == 0:
            load_label = "Open term"
        elif units <= 12:
            load_label = "Light load"
        elif units <= 16:
            load_label = "Balanced load"
        else:
            load_label = "Demanding load"
        units_estimated = any(course["units_estimated"] for course in courses)
        if units_estimated:
            load_label = f"Estimated {load_label.lower()}"
        note = term.get("availability_reason")
        terms.append({
            "code": term.get("term"),
            "label": term.get("label"),
            "units": _display_number(units),
            "units_estimated": units_estimated,
            "load_label": load_label,
            "courses": courses,
            "can_schedule": any(course["can_schedule"] for course in courses),
            "note": note,
        })
    target = result.get("target_term") or {}
    completion = scenario.get("completion_term") or {}
    target_status = str(scenario.get("target_status") or "").strip().lower()
    verification_count = int(scenario.get("verification_count") or 0)
    placement_found = bool(
        scenario.get("placement_found", scenario.get("schedule_found", False))
    )
    verified_schedule = target_status == "verified_schedule" or (
        target_status in {"", "schedule_found"}
        and bool(scenario.get("schedule_found"))
        and verification_count == 0
    )
    target_label = target.get("label") or "your target term"
    has_unplaced_count = scenario.get("unplaced_item_count") is not None
    unplaced_count = int(scenario.get("unplaced_item_count") or 0)
    all_items_placed = (
        unplaced_count == 0 if has_unplaced_count else placement_found
    )
    if verified_schedule and all_items_placed:
        summary = (
            "USC has published-term evidence for the courses shown. Degree "
            "requirements and registration still need official review."
        )
        status_label, status_class = "Published-term draft", "official"
    elif all_items_placed:
        if placement_found:
            summary = (
                "Built from your STARS report, settings, and available course evidence. "
                "Future offerings and academic rules may change."
            )
            status_label, status_class = "Planning draft", "predicted"
        else:
            summary = (
                f"All plan items are placed by {target_label}, but at least one term "
                "falls outside your workload settings."
            )
            status_label, status_class = "Workload needs changes", "review"
    else:
        noun = "item" if unplaced_count == 1 else "items"
        if has_unplaced_count:
            summary = (
                f"This draft does not reach {target_label}. {unplaced_count} planning "
                f"{noun} could not be placed within your settings."
            )
        else:
            summary = (
                f"This draft does not reach {target_label}. Some planning items "
                "could not be placed within your settings."
            )
        status_label, status_class = "Target not reached", "review"
    if completion.get("label"):
        completion_label = completion["label"]
    else:
        completion_label = "No planned term"
    warnings = _warning_views(result.get("warnings") or [], scenario)
    scenario_key = str(
        scenario.get("slug") or scenario.get("name") or "recommended"
    ).strip().lower()
    return {
        "key": scenario_key,
        "label": _scenario_display_label(
            scenario_key, scenario.get("name") or "Plan"
        ),
        "target_label": target.get("label") or "Graduation term not set",
        "completion_label": completion_label,
        "reaches_target": all_items_placed,
        "unplaced_count": unplaced_count,
        "status_label": status_label,
        "status_class": status_class,
        "summary": summary,
        "regular_term_count": sum(
            1 for term in scenario.get("terms") or []
            if term.get("season") != "Summer" and term.get("courses")
        ),
        "planned_units": _display_number(scenario.get("total_planned_units")),
        "units_estimated": any(
            course.get("units_estimated")
            for term in scenario.get("terms") or []
            for course in term.get("courses") or []
        ),
        "terms": terms,
        "warnings": warnings,
        "blocker_count": sum(
            warning["severity"] == "blocker" for warning in warnings
        ),
    }


def _register_result_route(
    app: Any,
    login_required: Callable[..., Any],
    current_user: Callable[[], Any],
) -> None:
    @app.route("/plan/result/<int:scenario_id>", endpoint="plan_result")
    @login_required
    def plan_result(scenario_id: int):
        user = current_user()
        plan = app.storage.get_plan_scenario(scenario_id, user.id)
        if not plan or plan.get("status") != "complete":
            abort(404)
        result = plan.get("result") or {}
        scenarios = [
            _scenario_view(result, scenario)
            for scenario in result.get("scenarios") or []
        ]
        if not scenarios:
            abort(404)
        requested = (request.args.get("scenario") or "").strip().lower()
        saved_key = str(
            plan.get("selected_scenario_key") or scenarios[0]["key"]
        ).strip().lower()
        active = next(
            (scenario for scenario in scenarios if scenario["key"] == requested),
            next(
                (
                    scenario
                    for scenario in scenarios
                    if scenario["key"] == saved_key
                ),
                scenarios[0],
            ),
        )
        return render_template(
            "plan_result.html",
            plan=plan,
            scenarios=scenarios,
            active=active,
            saved_key=saved_key,
        )

    @app.route(
        "/plan/result/<int:scenario_id>/select",
        methods=["POST"],
        endpoint="plan_result_select",
    )
    @login_required
    def plan_result_select(scenario_id: int):
        user = current_user()
        plan = app.storage.get_plan_scenario(scenario_id, user.id)
        if not plan or plan.get("status") != "complete":
            abort(404)
        requested = (request.form.get("scenario") or "").strip().lower()
        allowed = {
            _raw_scenario_key(scenario)
            for scenario in (plan.get("result") or {}).get("scenarios") or []
            if isinstance(scenario, dict)
        }
        if requested not in allowed:
            abort(400)
        if not app.storage.select_plan_scenario(
            scenario_id, user.id, requested
        ):
            abort(404)
        flash(
            f"{_scenario_display_label(requested)} is now your current plan version.",
            "success",
        )
        return redirect(url_for(
            "plan_result", scenario_id=scenario_id, scenario=requested
        ))

    @app.route(
        "/plan/choose-course",
        methods=["POST"],
        endpoint="plan_choose_course",
    )
    @login_required
    def plan_choose_course():
        """Record one student-chosen course for an unresolved plan slot.

        The chosen code is validated against the saved scenario's own
        placeholder options — never against the submitted form — and is
        recorded through the same intended-course mechanism the program
        comparison uses, which also marks saved plans stale.
        """
        user = current_user()
        try:
            scenario_id = int(request.form.get("scenario_id") or "")
        except ValueError:
            abort(400)
        plan = app.storage.get_plan_scenario(scenario_id, user.id)
        if not plan or plan.get("status") != "complete":
            abort(404)
        requested_key = (request.form.get("scenario") or "").strip().lower()
        raw_scenarios = [
            row
            for row in (plan.get("result") or {}).get("scenarios") or []
            if isinstance(row, dict)
        ]
        if not raw_scenarios:
            abort(404)
        wanted = requested_key or str(
            plan.get("selected_scenario_key")
            or _raw_scenario_key(raw_scenarios[0])
        ).strip().lower()
        raw_scenario = next(
            (
                row for row in raw_scenarios
                if _raw_scenario_key(row) == wanted
            ),
            None,
        )
        if raw_scenario is None:
            abort(404)

        def back():
            return redirect(url_for(
                "plan_result", scenario_id=scenario_id, scenario=wanted
            ))

        code = normalize_course_code(request.form.get("course_code"))
        allowed = {
            normalize_course_code(option)
            for term in raw_scenario.get("terms") or []
            if isinstance(term, dict)
            for course in term.get("courses") or []
            if isinstance(course, dict) and course.get("is_placeholder")
            for option in course.get("source_options") or []
        }
        allowed.discard("")
        if not code or code not in allowed:
            flash(
                "Choose one of the course options listed for this plan slot.",
                "error",
            )
            return back()
        added = _add_intended_courses(app.storage, user.id, [code])
        if added:
            flash(
                f"Added {code} to your planning assumptions. Rebuild the "
                "draft to place it in a term.",
                "success",
            )
        else:
            flash(
                f"{code} is already in your planning assumptions.",
                "success",
            )
        return back()


def _raw_scenario_key(scenario: dict[str, Any]) -> str:
    return str(
        scenario.get("slug")
        or scenario.get("name")
        or "recommended"
    ).strip().lower()


def _planned_term_context(
    plan: dict[str, Any], scenario_key: str | None, term_code: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve an exact saved scenario and one of its terms.

    An explicitly supplied, unknown scenario is rejected rather than silently
    switching the user to a different plan while they select real sections.
    """
    result = plan.get("result") or {}
    raw_scenarios = [
        row for row in result.get("scenarios") or [] if isinstance(row, dict)
    ]
    if not raw_scenarios:
        abort(404)
    explicit = bool(str(scenario_key or "").strip())
    wanted = str(
        scenario_key
        or plan.get("selected_scenario_key")
        or _raw_scenario_key(raw_scenarios[0])
    ).strip().lower()
    raw_scenario = next(
        (row for row in raw_scenarios if _raw_scenario_key(row) == wanted),
        None,
    )
    if raw_scenario is None:
        if explicit:
            abort(404)
        raw_scenario = raw_scenarios[0]
    raw_term = next(
        (
            row
            for row in raw_scenario.get("terms") or []
            if isinstance(row, dict) and str(row.get("term")) == str(term_code)
        ),
        None,
    )
    if raw_term is None:
        abort(404)
    return raw_scenario, raw_term


def _planned_course_codes(raw_term: dict[str, Any]) -> list[str]:
    codes: list[str] = []
    seen: set[str] = set()
    for course in raw_term.get("courses") or []:
        if not isinstance(course, dict) or not course.get("course_code"):
            continue
        try:
            code = normalize_usc_course_code(str(course["course_code"]))
        except ValueError:
            continue
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _register_published_sections_routes(
    app: Any,
    login_required: Callable[..., Any],
    current_user: Callable[[], Any],
) -> None:
    """Compare and atomically watch real sections for one planned term."""

    @app.route(
        "/plan/result/<int:scenario_id>/term/<int:term_code>/sections",
        endpoint="plan_sections",
    )
    @login_required
    def plan_sections(scenario_id: int, term_code: int):
        user = current_user()
        plan = app.storage.get_plan_scenario(scenario_id, user.id)
        if not plan or plan.get("status") != "complete":
            abort(404)
        requested_key = (request.args.get("scenario") or "").strip().lower()
        raw_scenario, raw_term = _planned_term_context(
            plan, requested_key or None, term_code
        )
        scenario_key = _raw_scenario_key(raw_scenario)
        course_codes = _planned_course_codes(raw_term)
        omitted_course_count = max(
            0, len(course_codes) - _MAX_PUBLISHED_PLAN_COURSES
        )
        course_codes = course_codes[:_MAX_PUBLISHED_PLAN_COURSES]
        profile = _profile(app.storage, user.id)
        preferences = profile.get("preferences") or {}
        ranking_active = bool(
            any(
                preferences.get(key)
                for key in (
                    "preferred_instructors",
                    "avoid_instructors",
                    "avoid_early",
                    "avoid_evening",
                    "avoid_friday",
                )
            )
        )
        existing = app.storage.existing_watch_map(user.id)
        groups: list[dict[str, Any]] = []
        page_error = None
        active_term = None
        try:
            active_term = next(
                (
                    term
                    for term in app.usc_client.get_active_terms()
                    if int(term.term_code) == int(term_code)
                ),
                None,
            )
        except USCAPIError as exc:
            page_error = f"USC’s published-term list could not be loaded: {exc}"

        if active_term is None and page_error is None:
            page_error = (
                "USC is not currently publishing this term, so CoursePilot "
                "will not guess at sections or meeting times."
            )
        if not course_codes and page_error is None:
            page_error = "This plan term has no concrete course codes to compare."

        if active_term is not None:
            for course_code in course_codes:
                group: dict[str, Any] = {
                    "course_code": course_code,
                    "course_name": None,
                    "rows": [],
                    "error": None,
                }
                try:
                    published = page_sections(
                        app.usc_client, term_code, course_code, max_age=60
                    )
                    ranked = rank_published_sections(published, preferences)
                    if not ranked:
                        group["error"] = "USC returned no published sections."
                    for index, ranked_row in enumerate(ranked):
                        section = ranked_row.section
                        group["course_name"] = (
                            group["course_name"] or section.course_name
                        )
                        watch_key = (
                            int(term_code),
                            course_code,
                            str(section.section_id),
                        )
                        group["rows"].append({
                            "section": section,
                            "token": f"{course_code}|{section.section_id}",
                            "watched": watch_key in existing,
                            "watch_id": existing.get(watch_key),
                            "best_fit": (
                                ranking_active
                                and index == 0
                                and not section.is_cancelled
                            ),
                            "reasons": ranked_row.reasons[:4],
                            "instructors": instructor_rating_rows(
                                section.instructors,
                                app.rmp_client.cached_professor,
                            ),
                        })
                except (ValueError, USCAPIError) as exc:
                    group["error"] = str(exc)
                groups.append(group)

        return render_template(
            "plan_sections.html",
            plan=plan,
            scenario_key=scenario_key,
            scenario_label=_scenario_display_label(
                _raw_scenario_key(raw_scenario),
                raw_scenario.get("name") or "Plan",
            ),
            term_code=term_code,
            term_label=(
                raw_term.get("label")
                or (active_term.label if active_term is not None else str(term_code))
            ),
            term_is_published=active_term is not None,
            groups=groups,
            page_error=page_error,
            omitted_course_count=omitted_course_count,
            return_url=url_for(
                "plan_sections",
                scenario_id=scenario_id,
                term_code=term_code,
                scenario=scenario_key,
            ),
            current_watch_count=app.storage.count_watched_sections(user.id),
            watch_limit=user.effective_section_limit,
        )

    @app.route(
        "/plan/result/<int:scenario_id>/term/<int:term_code>/sections/watch",
        methods=["POST"],
        endpoint="plan_sections_watch",
    )
    @login_required
    def plan_sections_watch(scenario_id: int, term_code: int):
        user = current_user()
        plan = app.storage.get_plan_scenario(scenario_id, user.id)
        if not plan or plan.get("status") != "complete":
            abort(404)
        requested_key = (request.form.get("scenario") or "").strip().lower()
        raw_scenario, raw_term = _planned_term_context(
            plan, requested_key or None, term_code
        )
        scenario_key = _raw_scenario_key(raw_scenario)

        def back():
            return redirect(url_for(
                "plan_sections",
                scenario_id=scenario_id,
                term_code=term_code,
                scenario=scenario_key,
            ))

        if plan.get("stale_at"):
            flash("Rebuild this stale plan before adding its sections.", "error")
            return back()
        try:
            active_codes = {
                int(term.term_code) for term in app.usc_client.get_active_terms()
            }
        except USCAPIError as exc:
            flash(f"Could not verify USC’s published terms: {exc}", "error")
            return back()
        if int(term_code) not in active_codes:
            flash("USC is not currently publishing that term.", "error")
            return back()

        tokens = request.form.getlist("selection")
        if not tokens:
            flash("Select at least one published section.", "error")
            return back()
        if len(tokens) > MAX_SELECTED_SECTIONS:
            flash(
                f"Select at most {MAX_SELECTED_SECTIONS} sections at once.",
                "error",
            )
            return back()
        allowed_codes = set(
            _planned_course_codes(raw_term)[:_MAX_PUBLISHED_PLAN_COURSES]
        )
        requested: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        try:
            for token in tokens:
                if not isinstance(token, str) or token.count("|") != 1:
                    raise ValueError("One selected section was malformed.")
                raw_code, raw_section_id = token.split("|", 1)
                code = normalize_usc_course_code(raw_code)
                section_id = raw_section_id.strip()
                if code not in allowed_codes or not section_id or len(section_id) > 40:
                    raise ValueError("One selected section is not part of this plan term.")
                key = (code, section_id)
                if key in seen:
                    raise ValueError("The same section was selected more than once.")
                seen.add(key)
                requested.append(key)

            sections_by_course: dict[str, dict[str, Any]] = {}
            for code in dict.fromkeys(code for code, _ in requested):
                sections_by_course[code] = {
                    str(section.section_id): section
                    for section in page_sections(
                        app.usc_client, term_code, code
                    )
                }
            selected = []
            for code, section_id in requested:
                section = sections_by_course.get(code, {}).get(section_id)
                if section is None:
                    raise ValueError(
                        f"USC no longer lists {code} section {section_id}."
                    )
                if section.is_cancelled:
                    raise ValueError(
                        f"{code} section {section_id} is cancelled and was not added."
                    )
                selected.append(section)

            conflicts = selected_section_conflicts(selected)
            if conflicts:
                flash(conflicts[0].reason, "error")
                return back()
            coverage = selection_coverage(selected)
            accepts_unknown = (
                request.form.get("accept_unknown") or ""
            ).strip().lower() in {"1", "true", "yes", "on"}
            if not coverage.is_complete and not accepts_unknown:
                detail = " ".join(coverage.warnings)
                flash(
                    "Some selected meetings are TBA or structurally unknown. "
                    f"{detail} Confirm the uncertainty before adding them.",
                    "error",
                )
                return back()

            result = app.storage.add_watches_batch(
                user.id,
                [
                    WatchBatchSelection(
                        term_code=term_code,
                        course_code=code,
                        section_id=section.section_id,
                        snapshot=section,
                    )
                    for (code, _), section in zip(requested, selected)
                ],
                max_total=user.effective_section_limit,
            )
        except WatchCapacityExceeded as exc:
            flash(
                f"Your account can watch {exc.max_total} sections. "
                f"You already have {exc.current_count}, and this would add "
                f"{exc.requested_new} more.",
                "error",
            )
            return back()
        except (ValueError, USCAPIError) as exc:
            flash(str(exc), "error")
            return back()

        added_count = len(result.added_watch_ids)
        existing_count = len(result.existing_watch_ids)
        if added_count:
            app.storage.log_event(
                "info",
                "watch",
                f"Started {added_count} plan-based section watch(es) for term {term_code}.",
                user_id=user.id,
                username=user.username,
            )
            message = f"Added {added_count} section watch{'es' if added_count != 1 else ''}."
            if existing_count:
                message += f" {existing_count} were already watched."
            flash(message, "success")
        else:
            flash("Every selected section was already being watched.", "success")
        return back()


def _program_overlap_view(
    hit: dict[str, Any],
    cached: dict[str, Any] | None,
    *,
    transcript_codes: set[str],
    catalogue_label: str,
    catalogue_id: int | None = None,
    offering_patterns: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    url = hit.get("url") or cached and (cached.get("data") or {}).get("url")
    if not cached:
        return {
            "title": hit.get("title") or "USC program",
            "catalogue_label": catalogue_label,
            "source_class": "listed",
            "status": "Official page not imported",
            "already_completed": "—",
            "needs_review": "—",
            "overlap_percent": 0,
            "overlap_label": "No official requirement page imported",
            "covered_courses": [],
            "new_courses": [],
            "requirement_groups": [],
            "offering_patterns": [],
            "url": url,
            "can_load": False,
            "requires_import": True,
            "poid": hit.get("poid"),
        }
    program = cached.get("data") or {}
    courses = program.get("courses") or []
    canonical: list[str] = []
    for course in courses:
        code = normalize_course_code(course.get("code"))
        if code and code not in canonical:
            canonical.append(code)
    covered = [code for code in canonical if comparison_code(code) in transcript_codes]
    new = [code for code in canonical if comparison_code(code) not in transcript_codes]
    overlap = round((len(covered) / len(canonical)) * 100) if canonical else 0

    course_details = {
        normalize_course_code(course.get("code")): course
        for course in courses
        if course.get("code")
    }
    groups: list[dict[str, Any]] = []
    requirements = program.get("requirements") or []
    if not requirements and canonical:
        requirements = [{
            "heading": "Listed courses",
            "courses": [course_details[code] for code in canonical],
            "notes": [],
        }]
    seen_group_codes: set[str] = set()
    for index, block in enumerate(requirements):
        if not isinstance(block, dict):
            continue
        rows: list[dict[str, Any]] = []
        for raw_course in block.get("courses") or []:
            if not isinstance(raw_course, dict):
                continue
            code = normalize_course_code(raw_course.get("code"))
            if not code:
                continue
            seen_group_codes.add(code)
            rows.append({
                "code": code,
                "title": raw_course.get("title"),
                "units": raw_course.get("units"),
                "covered": comparison_code(code) in transcript_codes,
                "offering": (offering_patterns or {}).get(code),
            })
        notes = [
            str(note).strip()
            for note in block.get("notes") or []
            if str(note).strip()
        ]
        if rows or notes:
            # The importer preserves groups and prose but does not parse
            # choose-N/all-of semantics, so no group is ever "structured".
            # A group with prose notes carries rules a student must read;
            # a plain course list only claims provenance, never semantics.
            groups.append({
                "heading": block.get("heading") or f"Requirement group {index + 1}",
                "courses": rows,
                "notes": notes,
                "structured": False,
                "badge_label": (
                    "Includes prose rules — review"
                    if notes else "Course list from official page"
                ),
                "badge_class": "review" if notes else "listed",
            })
    for code in canonical:
        if code not in seen_group_codes:
            groups.append({
                "heading": "Other listed coursework",
                "courses": [{
                    "code": code,
                    "title": course_details.get(code, {}).get("title"),
                    "units": course_details.get(code, {}).get("units"),
                    "covered": comparison_code(code) in transcript_codes,
                    "offering": (offering_patterns or {}).get(code),
                }],
                "notes": [],
                "structured": False,
                "badge_label": "Course list from official page",
                "badge_class": "listed",
            })

    pattern_rows = [
        {"code": code, **pattern}
        for code in new
        if (pattern := (offering_patterns or {}).get(code))
    ]
    is_minor = "minor" in str(
        program.get("title") or cached.get("title") or hit.get("title") or ""
    ).casefold()
    return {
        "title": program.get("title") or cached.get("title") or hit.get("title"),
        "catalogue_label": catalogue_label,
        "source_class": "listed",
        "status": "Catalogue comparison",
        "already_completed": f"{len(covered)} of {len(canonical)}",
        # Only groups carrying prose rules need a student's judgement; a
        # parsed course list is provenance, not an unresolved rule.
        "needs_review": sum(1 for group in groups if group["notes"]),
        "overlap_percent": overlap,
        "overlap_label": (
            f"{overlap}% of listed course references appear in STARS"
            if canonical else "No course references were parsed"
        ),
        "covered_courses": covered,
        "new_courses": new,
        "requirement_groups": groups,
        "offering_patterns": pattern_rows,
        "url": program.get("url") or url,
        "can_load": False,
        "requires_import": False,
        "poid": hit.get("poid"),
        "fetched_at": cached.get("fetched_at"),
        "policy_note": (
            "USC minor rules include a minimum unique-unit requirement; CoursePilot "
            "has not proven double-counting or residency for this comparison."
            if is_minor else None
        ),
        "policy_url": (
            f"https://catalogue.usc.edu/content.php?catoid={catalogue_id}&navoid=9381"
            if is_minor and catalogue_id else None
        ),
    }


def _register_program_route(
    app: Any,
    login_required: Callable[..., Any],
    current_user: Callable[[], Any],
    current_catalogue: Callable[[], dict[str, Any]],
    crosscheck_catoid: Callable[[dict[str, Any], dict[str, Any] | None], tuple[int | None, str | None]],
) -> None:
    @app.route(
        "/plan/programs", methods=["GET", "POST"], endpoint="plan_programs"
    )
    @login_required
    def plan_programs():
        user = current_user()
        report = app.storage.get_stars_report(user.id)
        values = request.form if request.method == "POST" else request.args
        query = (values.get("q") or "").strip()
        kind = (values.get("kind") or "minor").strip().lower()
        if kind not in {"major", "minor"}:
            kind = "minor"
        results: list[dict[str, Any]] = []
        result_message = None
        catalogue_url = None
        if report and query:
            catalogue = current_catalogue()
            summary = _report_summary(report)
            catoid, label = _exact_catalogue_for_report(catalogue, summary)
            catalogue_url = (
                app.catalogue.programs_list_url(catoid) if catoid else None
            )
            if catoid is None or not app.catalogue.has_program_index(catoid):
                result_message = (
                    f"CoursePilot does not yet have the {label or 'matching'} program "
                    "index. Import the saved USC programs-list HTML before calculating overlap."
                )
            else:
                hits = app.catalogue.resolve_program(catoid, query, kind=kind)[:3]
                if not hits:
                    result_message = f"No {kind} in the local {label} index matched “{query}”."
                if request.method == "POST":
                    action = (request.form.get("action") or "load").strip()
                    try:
                        selected_poid = int(
                            request.form.get("poid")
                            or request.form.get("load")
                            or ""
                        )
                    except ValueError:
                        selected_poid = 0
                    selected = next(
                        (
                            hit for hit in hits
                            if int(hit.get("poid") or 0) == selected_poid
                        ),
                        None,
                    )
                    if not selected:
                        flash("Choose a program from the current catalogue results.", "error")
                    elif action == "add_courses":
                        cached = app.storage.get_cached_program(catoid, selected_poid)
                        program = (cached or {}).get("data") or {}
                        allowed = {
                            normalize_course_code(course.get("code"))
                            for course in program.get("courses") or []
                            if course.get("code")
                        }
                        requested_codes, invalid_codes = _parse_course_codes(
                            ",".join(request.form.getlist("course_code"))
                        )
                        requested = [
                            code for code in requested_codes if code in allowed
                        ]
                        if invalid_codes or len(requested) != len(requested_codes):
                            flash(
                                "Choose courses from the loaded official comparison.",
                                "error",
                            )
                        elif not requested:
                            flash("Choose at least one course to add.", "error")
                        else:
                            added = _add_intended_courses(
                                app.storage, user.id, requested
                            )
                            _save_planning_goal(
                                app.storage,
                                user.id,
                                "program_goal",
                                {
                                    "kind": kind,
                                    "title": selected.get("title"),
                                    "catoid": catoid,
                                    "poid": selected_poid,
                                    "source_url": selected.get("url"),
                                    "selected_courses": requested,
                                },
                            )
                            flash(
                                (
                                    f"Added {added} selected course assumption(s) to your plan."
                                    if added
                                    else "Those courses are already in your planning assumptions."
                                ),
                                "success",
                            )
                            return redirect(url_for("plan_home"))
                    else:
                        cached = app.storage.get_cached_program(
                            catoid, selected_poid
                        )
                        flash(
                            (
                                "This official requirement page is already available offline."
                                if cached
                                else "CoursePilot does not automate catalogue pages that USC "
                                "blocks or disallows. A saved official page must be imported "
                                "offline before CoursePilot can compare its requirements."
                            ),
                            "success" if cached else "info",
                        )
                    return redirect(url_for("plan_programs", q=query, kind=kind))
                transcript_codes = {
                    comparison_code(course.get("code") or "")
                    for course in stars_parser.transcript_courses(report["data"])
                    if course.get("completed") or course.get("transfer") or course.get("in_progress")
                }
                cached_hits = {
                    int(hit["poid"]): app.storage.get_cached_program(
                        catoid, int(hit["poid"])
                    )
                    for hit in hits
                }
                compared_codes = sorted({
                    normalize_course_code(course.get("code"))
                    for cached in cached_hits.values()
                    for course in ((cached or {}).get("data") or {}).get("courses") or []
                    if course.get("code")
                })
                offering_rows = _planner_offerings(
                    app.storage, compared_codes
                )
                offering_by_code: dict[str, list[dict[str, Any]]] = {}
                for row in offering_rows:
                    offering_by_code.setdefault(row["course_code"], []).append(row)
                offering_patterns = {
                    code: summarize_offering_pattern(
                        offering_by_code.get(code) or []
                    )
                    for code in compared_codes
                }
                for hit in hits:
                    cached = cached_hits[int(hit["poid"])]
                    results.append(
                        _program_overlap_view(
                            hit,
                            cached,
                            transcript_codes=transcript_codes,
                            catalogue_label=label or str(catoid),
                            catalogue_id=catoid,
                            offering_patterns=offering_patterns,
                        )
                    )
        if request.method == "POST":
            flash("Import a STARS report and choose a valid catalogue result first.", "error")
            return redirect(url_for("plan_programs", q=query, kind=kind))
        return render_template(
            "plan_programs.html",
            report=report,
            query=query,
            kind=kind,
            results=results,
            result_message=result_message,
            catalogue_url=catalogue_url,
        )


def _planned_codes(plan: dict[str, Any] | None) -> set[str]:
    codes: set[str] = set()
    scenario = _selected_raw_scenario(plan)
    if not scenario:
        return codes
    for term in scenario.get("terms") or []:
        for course in term.get("courses") or []:
            code = course.get("course_code")
            if code:
                codes.add(normalize_course_code(code))
    return codes


def _save_planning_goal(
    storage: Any,
    user_id: int,
    key: str,
    value: dict[str, Any],
) -> None:
    """Persist tool context inside the shared plan profile without a new silo."""
    profile = _profile(storage, user_id)
    preferences = dict(profile.get("preferences") or {})
    preferences[key] = value
    storage.save_plan_profile(
        user_id,
        target_term=profile.get("target_term"),
        priority=profile["priority"],
        max_units=profile["max_units"],
        min_units=profile["min_units"],
        summer_preference=profile["summer_preference"],
        preferences=preferences,
    )


def _add_intended_courses(storage: Any, user_id: int, codes: list[str]) -> int:
    """Merge explicit user-selected course assumptions into the plan profile."""
    profile = _profile(storage, user_id)
    preferences = dict(profile.get("preferences") or {})
    existing: list[str] = []
    for raw in preferences.get("intended_course_codes") or []:
        code = normalize_course_code(raw)
        if re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", code) and code not in existing:
            existing.append(code)
    added = 0
    for raw in codes:
        code = normalize_course_code(raw)
        if not re.fullmatch(r"[A-Z]{2,8}\s\d{2,4}[A-Z]?", code):
            continue
        if code not in existing:
            existing.append(code)
            added += 1
    if not added:
        return 0
    preferences["intended_course_codes"] = existing
    preferences["intended_courses"] = ", ".join(existing)
    storage.save_plan_profile(
        user_id,
        target_term=profile.get("target_term"),
        priority=profile["priority"],
        max_units=profile["max_units"],
        min_units=profile["min_units"],
        summer_preference=profile["summer_preference"],
        preferences=preferences,
    )
    return added


def _register_graduate_route(
    app: Any,
    login_required: Callable[..., Any],
    current_user: Callable[[], Any],
) -> None:
    @app.route(
        "/plan/graduate", methods=["GET", "POST"], endpoint="plan_graduate"
    )
    @login_required
    def plan_graduate():
        user = current_user()
        current_year = datetime.now().year
        profile = _profile(app.storage, user.id)
        saved_goal = (profile.get("preferences") or {}).get("graduate_goal") or {}
        form = {
            "institution": "USC",
            "program_name": "",
            "application_year": current_year + 1,
            "program_mode": "readiness",
            "required_courses": "",
            "recommended_courses": "",
        }
        for key in form:
            if saved_goal.get(key) not in (None, ""):
                form[key] = saved_goal[key]
        result = None
        if request.method == "POST":
            form = {
                "institution": (request.form.get("institution") or "").strip(),
                "program_name": (request.form.get("program_name") or "").strip(),
                "application_year": request.form.get("application_year") or "",
                "program_mode": (request.form.get("program_mode") or "readiness").strip(),
                "required_courses": request.form.get("required_courses") or "",
                "recommended_courses": request.form.get("recommended_courses") or "",
            }
            report = _require_report(app, user.id)
            if not report:
                return redirect(url_for("degree"))
            required, invalid_required = _parse_course_codes(form["required_courses"])
            recommended, invalid_recommended = _parse_course_codes(
                form["recommended_courses"]
            )
            ignored = invalid_required + invalid_recommended
            # Only normalized codes are stored or compared; the form echoes
            # them back so the student sees exactly what was recognized.
            form["required_courses"] = ", ".join(required)
            form["recommended_courses"] = ", ".join(recommended)
            if not required and not recommended:
                if ignored:
                    flash(
                        "None of those entries look like USC course codes "
                        "(like MATH 225). Check: " + ", ".join(ignored[:4]),
                        "error",
                    )
                else:
                    flash("Enter at least one published prerequisite or recommended course.", "error")
            else:
                transcript = stars_parser.transcript_courses(report["data"])
                completed_codes = {
                    normalize_course_code(course.get("code"))
                    for course in transcript
                    if course.get("completed") or course.get("transfer")
                }
                current_codes = {
                    normalize_course_code(course.get("code"))
                    for course in transcript
                    if course.get("in_progress")
                }
                latest_plan = app.storage.latest_plan_scenario(user.id)
                selected_scenario = _selected_raw_scenario(latest_plan)
                current_codes.update(_planned_codes(latest_plan))

                def classify(codes: list[str]) -> dict[str, list[str]]:
                    return {
                        "completed": [
                            code for code in codes if code in completed_codes
                        ],
                        "planned": [
                            code for code in codes
                            if code not in completed_codes and code in current_codes
                        ],
                        "gaps": [
                            code for code in codes
                            if code not in completed_codes and code not in current_codes
                        ],
                    }

                required_status = classify(required)
                recommended_status = classify(recommended)
                all_gaps = list(dict.fromkeys([
                    *required_status["gaps"],
                    *recommended_status["gaps"],
                ]))
                pdp_checks: list[dict[str, str]] = []
                if form["program_mode"] == "pdp":
                    completed_usc_units = 0.0
                    for course in transcript:
                        if not course.get("completed") or course.get("transfer"):
                            continue
                        try:
                            completed_usc_units += float(course.get("units") or 0)
                        except (TypeError, ValueError):
                            continue
                    pdp_checks.extend([
                        {
                            "state": "confirmed" if completed_usc_units >= 64 else "review",
                            "title": "At least 64 undergraduate college units",
                            "detail": (
                                f"STARS contains at least {_display_number(completed_usc_units)} "
                                "completed, non-transfer units CoursePilot can classify. In-progress "
                                "work is not counted here, and USC must determine whether any transfer "
                                "credit meets its timing rule."
                            ),
                        },
                        {
                            "state": "review",
                            "title": "3.0 USC GPA and participating program",
                            "detail": "CoursePilot has not verified GPA eligibility or whether this master's participates.",
                        },
                        {
                            "state": "review",
                            "title": "Advisor-approved degree plan",
                            "detail": "Both undergraduate and graduate program representatives must approve the official plan; graduate-level and time-limit rules still apply.",
                        },
                    ])
                _save_planning_goal(
                    app.storage,
                    user.id,
                    "graduate_goal",
                    {
                        **form,
                        "required_courses": ", ".join(required),
                        "recommended_courses": ", ".join(recommended),
                        "source_type": "student_entered_from_published_program",
                    },
                )
                result = {
                    "program_name": form["program_name"],
                    "institution": form["institution"],
                    "application_year": form["application_year"],
                    "required": required_status,
                    "recommended": recommended_status,
                    "gaps": all_gaps,
                    "status": (
                        "Potential prerequisite gaps"
                        if required_status["gaps"]
                        else "Required course codes are accounted for"
                    ),
                    "status_class": (
                        "review" if required_status["gaps"] else "predicted"
                    ),
                    "plan_provenance": (
                        f"Saved {selected_scenario.get('name') or 'plan'} scenario"
                        if selected_scenario else
                        "No current saved plan was used"
                    ),
                    "pdp_checks": pdp_checks,
                    "pdp_source_url": (
                        "https://academicprograms.usc.edu/services/curriculum/"
                        "progressive-degree-programs/"
                    ),
                    "input_feedback": {
                        "recognized": list(dict.fromkeys([*required, *recommended])),
                        "ignored": ignored,
                    },
                }
                if request.form.get("action") == "add_gaps":
                    if not all_gaps:
                        flash(
                            "No uncovered course codes need to be added.",
                            "success",
                        )
                    else:
                        added = _add_intended_courses(
                            app.storage, user.id, all_gaps
                        )
                        flash(
                            (
                                f"Added {added} readiness gap(s) as planning assumptions."
                                if added
                                else "Those readiness gaps are already in your planning assumptions."
                            ),
                            "success",
                        )
                    return redirect(url_for("plan_preferences"))
        return render_template(
            "plan_graduate.html",
            form=form,
            result=result,
            current_year=current_year,
        )
