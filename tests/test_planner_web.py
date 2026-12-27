"""Persistence and route tests for the guided academic-planning experience."""

from __future__ import annotations

import copy
import tempfile
import unittest
import hashlib
from pathlib import Path
from unittest.mock import patch

from tests.test_degree import HOMEPAGE_HTML, STARS_TEXT
from usc_alarm import catalogue, stars_parser
from usc_alarm.planner.routes import (
    _input_hash,
    _planned_codes,
    _planner_offerings,
    _program_overlap_view,
    _scenario_view,
    _warning_views,
)
from usc_alarm.storage import Storage
from usc_alarm.web import create_app


class PlannerStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "planner.db")
        self.uid = self.storage.create_user("planner", "password123").id

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_scenario_staleness_and_offering_roundtrip(self):
        self.storage.save_plan_profile(
            self.uid,
            target_term=20273,
            priority="balanced",
            max_units=16,
            min_units=12,
            summer_preference="maybe",
            preferences={"avoid_friday": True},
        )
        profile = self.storage.get_plan_profile(self.uid)
        self.assertEqual(profile["target_term"], 20273)
        self.assertTrue(profile["preferences"]["avoid_friday"])

        scenario_id = self.storage.save_plan_scenario(
            self.uid,
            name="Graduation plan",
            input_hash="abc",
            status="complete",
            result={"planner_version": 1, "scenarios": []},
            warnings=["Verify with an advisor."],
            data_versions={"stars": "one"},
        )
        self.assertIsNotNone(
            self.storage.find_plan_scenario_by_hash(self.uid, "abc")
        )
        data = stars_parser.parse_stars(STARS_TEXT)
        self.storage.save_stars_report(
            self.uid,
            filename="stars.pdf",
            catalog_year="2026-2027",
            summary=stars_parser.summarize(data),
            data=data,
        )
        stale = self.storage.get_plan_scenario(scenario_id, self.uid)
        self.assertIsNotNone(stale["stale_at"])
        self.assertIsNone(
            self.storage.find_plan_scenario_by_hash(self.uid, "abc")
        )

        self.storage.save_course_offering(
            course_code="ECON-351",
            term_code=20263,
            season="Fall",
            year=2026,
            offered=True,
            section_count=2,
            instructors=["A Professor"],
            units="4",
            source_url="https://classes.usc.edu/term-20263/course/econ-351/",
            import_complete=True,
        )
        offering = self.storage.get_course_offerings(["ECON 351"])[0]
        self.assertEqual(offering["course_code"], "ECON 351")
        self.assertEqual(offering["instructors"], ["A Professor"])
        self.assertTrue(offering["import_complete"])
        self.assertTrue(_planner_offerings(self.storage, ["ECON 351"])[0]["fresh"])

        with self.storage._connect() as conn:
            conn.execute(
                "UPDATE course_offerings SET captured_at = ? WHERE course_code = ?",
                ("2000-01-01T00:00:00Z", "ECON 351"),
            )
        stale = _planner_offerings(self.storage, ["ECON 351"])[0]
        self.assertFalse(stale["fresh"])
        self.assertRegex(stale["freshness_as_of"], r"^\d{4}-\d{2}-\d{2}$")

    def test_plan_hash_ignores_profile_identity_and_update_timestamp(self):
        report = {"uploaded_at": "2026-07-16T12:00:00Z", "data": {"units": {"needs": 8}}}
        profile = {
            "user_id": self.uid,
            "target_term": 20273,
            "priority": "balanced",
            "max_units": 16,
            "min_units": 12,
            "summer_preference": "maybe",
            "preferences": {"avoid_friday": True},
            "updated_at": "2026-07-16T12:00:00Z",
        }
        same_semantics = {
            **profile,
            "user_id": self.uid + 99,
            "updated_at": "2026-07-17T12:00:00Z",
        }
        first = _input_hash(report, profile, [])
        self.assertEqual(first, _input_hash(report, same_semantics, []))
        self.assertNotEqual(
            first,
            _input_hash(report, {**same_semantics, "max_units": 12}, []),
        )
        section_only = {
            **same_semantics,
            "preferences": {
                "avoid_friday": False,
                "avoid_early": True,
                "preferred_instructors": "Jane Professor",
            },
        }
        self.assertEqual(first, _input_hash(report, section_only, []))

    def test_scenario_view_distinguishes_verified_draft_and_incomplete(self):
        result = {
            "target_term": {"code": "20273", "label": "Fall 2027"},
            "constraints": {"max_units": 16},
            "warnings": [],
        }
        base = {
            "name": "Recommended",
            "terms": [],
            "completion_term": {"code": "20273", "label": "Fall 2027"},
            "warnings": [],
            "bottlenecks": [],
            "verification_count": 0,
            "unplaced_item_count": 0,
        }
        verified = _scenario_view(
            result,
            {
                **base,
                "placement_found": True,
                "schedule_found": True,
                "target_status": "verified_schedule",
            },
        )
        draft = _scenario_view(
            result,
            {
                **base,
                "placement_found": True,
                "schedule_found": False,
                "target_status": "draft_placement",
                "verification_count": 1,
            },
        )
        incomplete = _scenario_view(
            result,
            {
                **base,
                "placement_found": False,
                "schedule_found": False,
                "target_status": "may_not_work",
                "unplaced_item_count": 2,
            },
        )
        self.assertEqual(verified["status_label"], "Published-term draft")
        self.assertEqual(draft["status_label"], "Planning draft")
        self.assertEqual(incomplete["status_label"], "Target not reached")
        self.assertEqual(draft["label"], "Balanced")
        self.assertIn("does not reach Fall 2027", incomplete["summary"])
        self.assertIn("2 planning items", incomplete["summary"])

    def test_missing_prerequisite_coverage_is_a_risk_not_a_blocker(self):
        warnings = _warning_views(
            [],
            {
                "bottlenecks": [{
                    "type": "prerequisite_coverage",
                    "item": "ECON 351",
                    "message": "No verified prerequisite coverage was supplied.",
                }]
            },
        )
        self.assertEqual(warnings[0]["severity"], "risk")
        self.assertEqual(warnings[0]["label"], "Verify")
        self.assertEqual(warnings[0]["title"], "Check prerequisites for 1 course")
        self.assertIsNone(warnings[0]["action_url"])

    def test_warning_views_group_repeated_prerequisite_gaps_and_extra_notes(self):
        warnings = _warning_views(
            [f"Uncategorized planner note {index}." for index in range(10)],
            {
                "bottlenecks": [
                    {
                        "type": "prerequisite_coverage",
                        "item": "ECON 351",
                        "message": "No prerequisite coverage was supplied for ECON 351.",
                    },
                    {
                        "type": "prerequisite_coverage",
                        "item": "MATH 225",
                        "message": "No prerequisite coverage was supplied for MATH 225.",
                    },
                ]
            },
        )
        self.assertEqual(warnings[0]["title"], "Check prerequisites for 2 courses")
        self.assertEqual(sum(row["severity"] == "note" for row in warnings), 1)
        self.assertEqual(warnings[-1]["title"], "Review 10 additional planner notes")
        self.assertEqual(len(warnings[-1]["details"]), 10)

    def test_estimated_course_units_qualify_the_term_total(self):
        view = _scenario_view(
            {
                "target_term": {"code": "20271", "label": "Spring 2027"},
                "constraints": {"max_units": 16},
                "warnings": [],
            },
            {
                "name": "Recommended",
                "slug": "recommended",
                "terms": [{
                    "term": "20271",
                    "label": "Spring 2027",
                    "season": "Spring",
                    "planned_units": 8,
                    "courses": [
                        {
                            "label": "Flexible course choice",
                            "detail": "Remaining degree units",
                            "units": 4,
                            "units_estimated": True,
                            "is_placeholder": True,
                            "needs_verification": True,
                        },
                        {
                            "label": "Flexible course choice",
                            "detail": "Remaining degree units",
                            "units": 4,
                            "units_estimated": True,
                            "is_placeholder": True,
                            "needs_verification": True,
                        },
                    ],
                }],
                "completion_term": {"code": "20271", "label": "Spring 2027"},
                "placement_found": True,
                "schedule_found": False,
                "target_status": "draft_placement",
                "unplaced_item_count": 0,
                "total_planned_units": 8,
                "warnings": [],
                "bottlenecks": [],
            },
        )
        self.assertTrue(view["terms"][0]["units_estimated"])
        self.assertEqual(view["terms"][0]["load_label"], "Estimated light load")
        self.assertEqual(len(view["terms"][0]["courses"]), 1)
        self.assertEqual(view["terms"][0]["courses"][0]["code"], "Choose 2 courses")
        self.assertEqual(view["terms"][0]["courses"][0]["units"], "8")

    def test_planned_codes_uses_selected_scenario_and_rejects_stale_plan(self):
        plan = {
            "status": "complete",
            "stale_at": None,
            "selected_scenario_key": "lighter",
            "result": {"scenarios": [
                {
                    "slug": "recommended",
                    "terms": [{"courses": [{"course_code": "ECON 351"}]}],
                },
                {
                    "slug": "lighter",
                    "terms": [{"courses": [{"course_code": "MATH 225"}]}],
                },
            ]},
        }
        self.assertEqual(_planned_codes(plan), {"MATH 225"})
        self.assertEqual(_planned_codes({**plan, "stale_at": "now"}), set())

    def test_program_comparison_never_claims_flattened_units_or_terms(self):
        view = _program_overlap_view(
            {"title": "Example Minor", "poid": 9},
            {
                "title": "Example Minor",
                "data": {
                    "title": "Example Minor",
                    "courses": [
                        {"code": "ECON 351", "units": 4},
                        {"code": "ECON 352", "units": 4},
                        {"code": "ECON 401", "units": 4},
                    ],
                    "requirements": [
                        {
                            "heading": "Choose one",
                            "courses": [
                                {"code": "ECON 351", "units": 4},
                                {"code": "ECON 352", "units": 4},
                            ],
                            "notes": ["Choose one course."],
                        },
                        {
                            "heading": "Required coursework",
                            "courses": [{"code": "ECON 401", "units": 4}],
                            "notes": [],
                        },
                    ],
                },
            },
            transcript_codes=set(),
            catalogue_label="2026-2027",
            catalogue_id=22,
        )
        # The view must never emit a flattened unit or term estimate.
        self.assertNotIn("new_units", view)
        self.assertNotIn("estimated_terms", view)
        prose_group, plain_group = view["requirement_groups"][:2]
        self.assertFalse(prose_group["structured"])
        self.assertFalse(plain_group["structured"])
        self.assertEqual(
            prose_group["badge_label"], "Includes prose rules — review"
        )
        self.assertEqual(prose_group["badge_class"], "review")
        self.assertEqual(
            plain_group["badge_label"], "Course list from official page"
        )
        self.assertEqual(plain_group["badge_class"], "listed")
        # Only the group carrying prose rules counts as needing review.
        self.assertEqual(view["needs_review"], 1)

    def test_program_comparison_without_import_stays_a_normal_state(self):
        view = _program_overlap_view(
            {"title": "Example Minor", "poid": 9, "url": "https://catalogue.usc.edu/x"},
            None,
            transcript_codes=set(),
            catalogue_label="2026-2027",
            catalogue_id=22,
        )
        self.assertTrue(view["requires_import"])
        self.assertEqual(view["status"], "Official page not imported")
        self.assertEqual(view["source_class"], "listed")
        self.assertNotIn("new_units", view)
        self.assertNotIn("estimated_terms", view)


class _OfflineUSC:
    """USC is unreachable in tests: lookups fail fast, nothing is sent."""

    def __init__(self):
        self.requests = 0

    def get_active_terms(self):
        from usc_alarm.usc_api import TermInfo

        return [TermInfo(20263, "Fall", 2026, "active")]

    def get_all_terms(self):
        return self.get_active_terms()

    def get_sections(self, term_code, course_code):
        from usc_alarm.usc_api import USCAPIError

        self.requests += 1
        raise USCAPIError("offline in tests")

    def get_section(self, term_code, course_code, section_id):
        return None


class PlannerWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "web.db")
        self.storage.save_catalogue_meta(
            current_catoid=22,
            current_label="2026-2027",
            catalogues=catalogue.parse_catalogues(HOMEPAGE_HTML),
        )
        self.app = create_app(
            storage=self.storage, usc_client=_OfflineUSC(), start_poller=False
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        self.register()
        self.uid = self.storage.get_user_by_username("jane").id
        self.data = stars_parser.parse_stars(STARS_TEXT)
        self.storage.save_stars_report(
            self.uid,
            filename="stars.pdf",
            catalog_year=self.data["header"]["catalog_year_label"],
            summary=stars_parser.summarize(self.data),
            data=self.data,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def csrf(self):
        with self.client.session_transaction() as session:
            return session.get("csrf_token", "")

    def post(self, url, data=None, **kwargs):
        values = dict(data or {})
        if "csrf_token" not in values:
            self.client.get("/login")
            values["csrf_token"] = self.csrf()
        return self.client.post(url, data=values, **kwargs)

    def register(self):
        return self.post(
            "/register",
            data={
                "username": "jane",
                "email": "jane@example.com",
                "password": "password123",
                "confirm_password": "password123",
            },
            follow_redirects=True,
        )

    def _build_plan(self):
        self.post(
            "/plan/goal",
            data={"target_term": "20273", "priority": "balanced"},
        )
        self.post(
            "/plan/preferences",
            data={
                "min_units": "0",
                "max_units": "16",
                "summer_preference": "no",
                "unavailable_terms": "",
                "intended_courses": "ECON 351",
            },
        )
        return self.post("/plan/assumptions", follow_redirects=True)

    def test_plan_home_and_guided_flow(self):
        self.storage.set_setting("hide_explore", "0")
        self.storage.set_setting("hide_sub_graduate", "0")
        home = self.client.get("/plan")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"Explore your report", home.data)
        self.assertIn(b'id="requirements"', home.data)
        self.assertIn(b'id="catalogue-verification"', home.data)
        self.assertIn(b'id="build-course-plan"', home.data)
        self.assertIn(b"Build course plan", home.data)
        self.assertIn(b"Find published classes", home.data)
        self.assertIn(b"Graduate preparation", home.data)
        self.assertNotIn(b"One plan, three connected stages", home.data)
        self.assertNotIn(b"Plan at a glance", home.data)

        start = self.client.get("/plan/start")
        self.assertIn(b"Is this still where you are", start.data)
        self.assertIn(b"Outstanding requirements", start.data)
        result = self._build_plan()
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"A possible path to Fall 2027", result.data)
        self.assertIn(b"Planning draft", result.data)
        self.assertIn(b"Last planned term", result.data)
        self.assertIn(b"Courses by term", result.data)
        self.assertIn(b"Balanced", result.data)
        self.assertNotIn(b"Every represented planning item fits", result.data)
        self.assertNotIn(b"items need review", result.data)
        self.assertLess(
            result.data.index(b"Courses by term"),
            result.data.index(b"Checks and assumptions"),
        )
        self.assertLess(result.data.count(b'<details class="plan-check'), 9)
        self.assertLessEqual(result.data.count(b'<details class="course-why'), 8)
        # Print rules live in the shared, cached stylesheet the page links.
        self.assertIn(b'href="/static/app.css?v=', result.data)
        stylesheet = self.client.get("/static/app.css")
        self.assertEqual(stylesheet.status_code, 200)
        css = stylesheet.get_data()
        stylesheet.close()
        self.assertIn(
            b"details.plan-check:not([open]) > .plan-check-body { display: block !important; }",
            css,
        )
        self.assertIn(b":not(.plan-stale-notice):not(.plan-blocker-notice)", css)
        self.assertTrue(
            b"Published term" in result.data or b"Needs review" in result.data
        )
        latest = self.storage.latest_plan_scenario(self.uid)
        self.assertEqual(latest["status"], "complete")
        self.assertEqual(len(latest["result"]["scenarios"]), 3)
        refreshed_home = self.client.get("/plan")
        self.assertIn(
            f'href="/plan/result/{latest["id"]}"'.encode(),
            refreshed_home.data,
        )
        self.assertIn(b"Open course plan", refreshed_home.data)
        self.assertIn(b"Explore your report", refreshed_home.data)

    def test_minimum_load_violation_does_not_claim_the_target_was_missed(self):
        with self.app.test_request_context():
            view = _scenario_view(
                {
                    "target_term": {"code": "20271", "label": "Spring 2027"},
                    "constraints": {"max_units": 16},
                    "warnings": [],
                },
                {
                    "name": "Recommended",
                    "slug": "recommended",
                    "terms": [],
                    "completion_term": {
                        "code": "20271",
                        "label": "Spring 2027",
                    },
                    "placement_found": False,
                    "schedule_found": False,
                    "target_status": "may_not_work",
                    "unplaced_item_count": 0,
                    "total_planned_units": 16,
                    "warnings": [],
                    "bottlenecks": [{
                        "type": "minimum_units",
                        "term_label": "Fall 2026",
                        "message": "Fall 2026 is below the 12-unit minimum.",
                    }],
                },
            )
        self.assertTrue(view["reaches_target"])
        self.assertEqual(view["status_label"], "Workload needs changes")
        self.assertIn("All plan items are placed by Spring 2027", view["summary"])
        self.assertNotIn("0 planning items", view["summary"])

    def test_missing_prerequisite_gets_a_distinct_action_title(self):
        with self.app.test_request_context():
            warnings = _warning_views(
                [],
                {
                    "bottlenecks": [{
                        "type": "prerequisite_missing",
                        "item": "ECON 352",
                        "message": "ECON 351 is not completed or in this plan.",
                    }]
                },
            )
        self.assertEqual(warnings[0]["title"], "Add a prerequisite for ECON 352")

    def test_assumptions_review_renders_before_building(self):
        self.post(
            "/plan/goal",
            data={"target_term": "20273", "priority": "balanced"},
        )
        response = self.post(
            "/plan/preferences",
            data={
                "min_units": "0",
                "max_units": "16",
                "summer_preference": "no",
                "unavailable_terms": "",
                "intended_courses": "ECON 351",
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Here is what OpenSeats can", response.data)
        self.assertIn(b"Build my plan", response.data)

    def test_web_planner_uses_only_matching_imported_prerequisite_records(self):
        self.storage.save_course_catalog_record(
            22,
            "2026-2027",
            {
                "course_code": "ECON 351",
                "title": "Microeconomics for Business",
                "units": 4,
                "raw_prerequisite_text": "None",
                "prerequisites": [],
                "verified": True,
                "needs_review": False,
                "issue": None,
                "source": (
                    "USC Catalogue 2026-2027 (catoid 22); "
                    "https://catalogue.usc.edu/preview_course_nopop.php?"
                    "catoid=22&coid=999"
                ),
            },
            "https://catalogue.usc.edu/preview_course_nopop.php?catoid=22&coid=999",
            hashlib.sha256(b"official saved html").hexdigest(),
            "2026-07-16T12:00:00+00:00",
        )
        result = self._build_plan()
        latest = self.storage.latest_plan_scenario(self.uid)
        planned = [
            course
            for scenario in latest["result"]["scenarios"]
            for term in scenario["terms"]
            for course in term["courses"]
            if course.get("course_code") == "ECON 351"
        ]
        self.assertTrue(planned)
        self.assertTrue(all(row["prerequisite_coverage"] == "verified" for row in planned))
        self.assertIn(b"USC Catalogue 2026-2027", result.data)
        self.assertEqual(
            latest["data_versions"]["course_catalog"]["catoid"], 22
        )

    def test_intended_program_course_uses_the_same_offering_evidence(self):
        for term_code, season, year, offered in (
            (20253, "Fall", 2025, True),
            (20263, "Fall", 2026, True),
            (20261, "Spring", 2026, False),
            (20271, "Spring", 2027, False),
        ):
            self.storage.save_course_offering(
                course_code="ECON 351",
                term_code=term_code,
                season=season,
                year=year,
                offered=offered,
                section_count=1 if offered else 0,
                instructors=[],
                units="4",
                source_url=(
                    f"https://classes.usc.edu/term/{term_code}/course/ECON-351"
                ),
                import_complete=True,
            )

        self._build_plan()

        latest = self.storage.latest_plan_scenario(self.uid)
        placements = [
            term["season"]
            for scenario in latest["result"]["scenarios"]
            for term in scenario["terms"]
            for course in term["courses"]
            if course.get("course_code") == "ECON 351"
        ]
        self.assertTrue(placements)
        self.assertNotIn("Spring", placements)

    def test_assumptions_page_integrates_evidence_gathering(self):
        self.post(
            "/plan/goal",
            data={"target_term": "20273", "priority": "balanced"},
        )
        self.post(
            "/plan/preferences",
            data={
                "min_units": "0",
                "max_units": "16",
                "summer_preference": "no",
                "unavailable_terms": "",
                "intended_courses": "",
            },
        )
        page = self.client.get("/plan/assumptions")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Refresh schedule evidence", page.data)
        self.assertIn(b"Add USC catalogue evidence", page.data)
        self.assertIn(b'name="form_action" value="import_catalogue"', page.data)
        self.assertIn(b"Import into this plan", page.data)

    def test_planner_rejects_current_year_prerequisites_for_unmatched_stars_year(self):
        mismatched = copy.deepcopy(self.data)
        mismatched["header"]["catalog_year_label"] = "2030-2031"
        self.storage.save_stars_report(
            self.uid,
            filename="stars.pdf",
            catalog_year="2030-2031",
            summary=stars_parser.summarize(mismatched),
            data=mismatched,
        )
        self.storage.save_course_catalog_record(
            22,
            "2026-2027",
            {
                "course_code": "ECON 351",
                "title": "Microeconomics for Business",
                "units": 4,
                "raw_prerequisite_text": "None",
                "prerequisites": [],
                "verified": True,
                "needs_review": False,
                "issue": None,
                "source": (
                    "USC Catalogue 2026-2027 (catoid 22); "
                    "https://catalogue.usc.edu/preview_course_nopop.php?"
                    "catoid=22&coid=999"
                ),
            },
            "https://catalogue.usc.edu/preview_course_nopop.php?catoid=22&coid=999",
            hashlib.sha256(b"wrong catalogue year").hexdigest(),
            "2026-07-16T12:00:00+00:00",
        )

        self._build_plan()

        latest = self.storage.latest_plan_scenario(self.uid)
        planned = [
            course
            for scenario in latest["result"]["scenarios"]
            for term in scenario["terms"]
            for course in term["courses"]
            if course.get("course_code") == "ECON 351"
        ]
        self.assertTrue(planned)
        self.assertTrue(
            all(course["prerequisite_coverage"] == "absent" for course in planned)
        )
        self.assertIsNone(latest["data_versions"]["course_catalog"])

    def test_result_is_scoped_to_signed_in_user(self):
        self._build_plan()
        latest = self.storage.latest_plan_scenario(self.uid)
        second = self.storage.create_user("other", "password123")
        with self.client.session_transaction() as session:
            session["user_id"] = second.id
        response = self.client.get(f"/plan/result/{latest['id']}")
        self.assertEqual(response.status_code, 404)

    def test_saved_inner_scenario_becomes_the_default_result(self):
        self._build_plan()
        latest = self.storage.latest_plan_scenario(self.uid)
        response = self.post(
            f"/plan/result/{latest['id']}/select",
            data={"scenario": "lighter"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Lighter terms first is now your current plan version", response.data)
        self.assertIn(b"<title>Lighter terms first draft", response.data)
        self.assertEqual(
            self.storage.get_plan_scenario(latest["id"], self.uid)[
                "selected_scenario_key"
            ],
            "lighter",
        )

        reopened = self.client.get(f"/plan/result/{latest['id']}")
        self.assertIn(b"<title>Lighter terms first draft", reopened.data)
        self.assertIn(b"Current version", reopened.data)

        invalid = self.post(
            f"/plan/result/{latest['id']}/select",
            data={"scenario": "does-not-exist"},
        )
        self.assertEqual(invalid.status_code, 400)

    def _save_placeholder_plan(self):
        """Persist a complete plan whose one slot still needs a course choice."""
        self.storage.save_plan_profile(
            self.uid,
            target_term=20273,
            priority="balanced",
            max_units=16,
            min_units=12,
            summer_preference="maybe",
            preferences={},
        )
        return self.storage.save_plan_scenario(
            self.uid,
            name="Graduation plan",
            input_hash="placeholder-plan",
            status="complete",
            result={
                "planner_version": 1,
                "target_term": {"code": "20273", "label": "Fall 2027"},
                "constraints": {"max_units": 16},
                "warnings": [],
                "scenarios": [{
                    "name": "Recommended",
                    "slug": "recommended",
                    "terms": [{
                        "term": "20263",
                        "label": "Fall 2026",
                        "season": "Fall",
                        "planned_units": 4,
                        "courses": [{
                            "label": "Flexible course choice",
                            "detail": "Upper-division economics elective",
                            "units": 4,
                            "units_estimated": True,
                            "is_placeholder": True,
                            "needs_verification": True,
                            "source_options": ["ECON 351", "ECON 352"],
                        }],
                    }],
                    "completion_term": {"code": "20273", "label": "Fall 2027"},
                    "placement_found": True,
                    "schedule_found": False,
                    "target_status": "draft_placement",
                    "unplaced_item_count": 0,
                    "total_planned_units": 4,
                    "warnings": [],
                    "bottlenecks": [],
                }],
            },
            warnings=[],
            data_versions={},
        )

    def test_choose_course_records_choice_and_marks_plan_stale(self):
        scenario_id = self._save_placeholder_plan()
        page = self.client.get(f"/plan/result/{scenario_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Use this course", page.data)
        self.assertIn(b'<option value="ECON 352">', page.data)

        response = self.post(
            "/plan/choose-course",
            data={
                "scenario_id": str(scenario_id),
                "scenario": "recommended",
                "course_code": "econ 352",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"Added ECON 352 to your planning assumptions", response.data
        )
        intended = self.storage.get_plan_profile(self.uid)["preferences"][
            "intended_course_codes"
        ]
        self.assertIn("ECON 352", intended)
        # The intended-course change makes the saved draft stale, so the
        # result page now offers its rebuild path.
        plan = self.storage.get_plan_scenario(scenario_id, self.uid)
        self.assertIsNotNone(plan["stale_at"])
        self.assertIn(b"This draft is out of date", response.data)

        repeated = self.post(
            "/plan/choose-course",
            data={
                "scenario_id": str(scenario_id),
                "scenario": "recommended",
                "course_code": "ECON 352",
            },
            follow_redirects=True,
        )
        self.assertIn(
            b"ECON 352 is already in your planning assumptions",
            repeated.data,
        )

    def test_choose_course_is_scoped_to_signed_in_user(self):
        scenario_id = self._save_placeholder_plan()
        second = self.storage.create_user("other", "password123")
        with self.client.session_transaction() as session:
            session["user_id"] = second.id
        self.client.get("/login")
        response = self.post(
            "/plan/choose-course",
            data={
                "scenario_id": str(scenario_id),
                "scenario": "recommended",
                "course_code": "ECON 352",
            },
        )
        self.assertEqual(response.status_code, 404)
        profile = self.storage.get_plan_profile(second.id)
        self.assertIsNone(profile)

    def test_choose_course_rejects_codes_outside_the_stored_options(self):
        scenario_id = self._save_placeholder_plan()
        response = self.post(
            "/plan/choose-course",
            data={
                "scenario_id": str(scenario_id),
                "scenario": "recommended",
                "course_code": "MATH 999",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"Choose one of the course options listed for this plan slot",
            response.data,
        )
        preferences = self.storage.get_plan_profile(self.uid)["preferences"]
        self.assertNotIn("intended_course_codes", preferences)
        plan = self.storage.get_plan_scenario(scenario_id, self.uid)
        self.assertIsNone(plan["stale_at"])

        unknown_scenario = self.post(
            "/plan/choose-course",
            data={
                "scenario_id": str(scenario_id),
                "scenario": "does-not-exist",
                "course_code": "ECON 352",
            },
        )
        self.assertEqual(unknown_scenario.status_code, 404)

    def test_graduate_codes_are_normalized_with_ignored_feedback(self):
        response = self.post(
            "/plan/graduate",
            data={
                "institution": "USC",
                "program_name": "MS Economics",
                "application_year": "2028",
                "program_mode": "readiness",
                "required_courses": "econ351\nnot a course!!",
                "recommended_courses": "math225",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b"Not recognized as USC course codes and ignored:", response.data
        )
        self.assertIn(b"not a course!!", response.data)
        goal = self.storage.get_plan_profile(self.uid)["preferences"][
            "graduate_goal"
        ]
        self.assertEqual(goal["required_courses"], "ECON 351")
        self.assertEqual(goal["recommended_courses"], "MATH 225")

        all_invalid = self.post(
            "/plan/graduate",
            data={
                "institution": "USC",
                "program_name": "MS Economics",
                "application_year": "2028",
                "program_mode": "readiness",
                "required_courses": "nonsense entry",
                "recommended_courses": "",
            },
            follow_redirects=True,
        )
        self.assertIn(
            b"None of those entries look like USC course codes",
            all_invalid.data,
        )

    def test_overlap_and_graduate_readiness_routes(self):
        overlap = self.client.get("/plan/programs?q=Business+Finance&kind=minor")
        self.assertEqual(overlap.status_code, 200)
        self.assertIn(b"Business Finance Minor", overlap.data)
        self.assertIn(
            b"requirement details live on the official USC page",
            overlap.data,
        )
        self.assertIn(b"Official page not imported", overlap.data)

        readiness = self.post(
            "/plan/graduate",
            data={
                "institution": "USC",
                "program_name": "MS Economics",
                "application_year": "2028",
                "program_mode": "pdp",
                "required_courses": "ECON 203, MATH 225",
                "recommended_courses": "ECON 351",
            },
            follow_redirects=True,
        )
        self.assertEqual(readiness.status_code, 200)
        self.assertIn(b"Readiness preview", readiness.data)
        self.assertIn(b"Not an admissions decision", readiness.data)
        self.assertIn(b"progressive-degree checks", readiness.data.lower())

        added = self.post(
            "/plan/graduate",
            data={
                "action": "add_gaps",
                "institution": "USC",
                "program_name": "MS Economics",
                "application_year": "2028",
                "program_mode": "readiness",
                "required_courses": "MATH 225",
                "recommended_courses": "ECON 351",
            },
        )
        self.assertEqual(added.status_code, 302)
        self.assertIn("/plan/preferences", added.headers["Location"])
        intended = self.storage.get_plan_profile(self.uid)["preferences"][
            "intended_course_codes"
        ]
        self.assertIn("MATH 225", intended)
        goal = self.storage.get_plan_profile(self.uid)["preferences"][
            "graduate_goal"
        ]
        self.assertEqual(goal["program_name"], "MS Economics")

    def test_program_page_never_auto_fetches_and_uses_offline_cache(self):
        hits = self.app.catalogue.resolve_program(
            22, "Business Finance", kind="minor"
        )
        self.assertTrue(hits)
        poid = int(hits[0]["poid"])
        program = {
            "title": hits[0]["title"],
            "url": hits[0].get("url"),
            "courses": [{"code": "BUAD 310", "units": 4}],
        }
        with patch.object(
            self.app.catalogue, "fetch_program", return_value=program,
            create=True,
        ) as fetch:
            ignored_get = self.client.get(
                f"/plan/programs?q=Business+Finance&kind=minor&load={poid}"
            )
            self.assertEqual(ignored_get.status_code, 200)
            fetch.assert_not_called()

            loaded = self.post(
                "/plan/programs",
                data={
                    "q": "Business Finance",
                    "kind": "minor",
                    "load": str(poid),
                },
            )
            self.assertEqual(loaded.status_code, 302)
            self.assertIn("/plan/programs?", loaded.headers["Location"])
            fetch.assert_not_called()

        cached = self.storage.get_cached_program(22, poid)
        self.assertIsNone(cached)
        program["courses"].append({"code": "BUAD 425", "units": 4})
        program["requirements"] = [
            {
                "heading": "Required coursework",
                "courses": [{"code": "BUAD 310", "units": 4}],
                "notes": [],
            },
            {
                "heading": "Electives",
                "courses": [{"code": "BUAD 425", "units": 4}],
                "notes": ["Choose additional electives with your advisor."],
            },
        ]
        self.storage.save_cached_program(
            22, poid, title=program["title"], data=program
        )
        comparison = self.client.get(
            "/plan/programs?q=Business+Finance&kind=minor"
        )
        self.assertIn(b"Catalogue comparison", comparison.data)
        self.assertIn(b"Course list from official page", comparison.data)
        self.assertIn(
            "Includes prose rules — review".encode("utf-8"),
            comparison.data,
        )
        # One warn-free provenance line replaces the repeated warn notice,
        # and no flattened unit/term estimate is shown anywhere.
        self.assertNotIn(b"Not calculated", comparison.data)
        self.assertNotIn(b'class="notice warn"', comparison.data)
        self.assertIn(
            b"Added units and terms are not computed", comparison.data
        )
        self.assertIn(
            b"STARS and your advisor remain authoritative", comparison.data
        )
        # Only the prose-rule group counts toward review.
        self.assertIn(
            b"rule group with prose to review", comparison.data
        )

        add_to_plan = self.post(
            "/plan/programs",
            data={
                "q": "Business Finance",
                "kind": "minor",
                "action": "add_courses",
                "poid": str(poid),
                "course_code": "BUAD 310",
            },
        )
        self.assertEqual(add_to_plan.status_code, 302)
        intended = self.storage.get_plan_profile(self.uid)["preferences"][
            "intended_course_codes"
        ]
        self.assertIn("BUAD 310", intended)
        goal = self.storage.get_plan_profile(self.uid)["preferences"][
            "program_goal"
        ]
        self.assertEqual(goal["poid"], poid)


if __name__ == "__main__":
    unittest.main()
