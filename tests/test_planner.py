"""Focused correctness and safety tests for the bounded graduation planner."""

from __future__ import annotations

import unittest

from usc_alarm.planner import (
    build_graduation_plans,
    derive_remaining_items,
    terms_through,
)


def report_for(
    options: list[str] | None,
    *,
    needs: str = "1 COURSE",
    remaining_units: float = 4,
    courses: list[dict] | None = None,
) -> dict:
    return {
        "header": {"prepared": "07/15/2026 - 10:00:00"},
        "units": {"required": 128, "earned": 124, "needs": remaining_units},
        "sections": [
            {
                "status": "NO",
                "kind": "major",
                "title": "Major requirements",
                "needs": needs,
                "select_from": options or [],
                "courses": courses or [],
                "subrequirements": [],
            }
        ],
    }


def planned_courses(scenario: dict) -> list[dict]:
    return [course for term in scenario["terms"] for course in term["courses"]]


class TestPlannerRequirements(unittest.TestCase):
    def test_derives_only_unmet_and_canonicalizes_transcript(self):
        report = {
            "units": {"needs": 4},
            "sections": [
                {
                    "status": "NO",
                    "kind": "major",
                    "title": "Major",
                    "courses": [
                        {
                            "code": "ECON203",
                            "units": "4.0",
                            "completed": True,
                            "in_progress": False,
                        },
                        {
                            "code": "ECON 305",
                            "units": "4.0",
                            "completed": False,
                            "in_progress": True,
                        },
                    ],
                    "subrequirements": [
                        {
                            "title": "Finished",
                            "met": True,
                            "in_progress": False,
                            "select_from": ["ECON 303"],
                        },
                        {
                            "title": "Current",
                            "met": False,
                            "in_progress": True,
                            "select_from": ["ECON 305"],
                        },
                        {
                            "title": "Still needed",
                            "met": False,
                            "in_progress": False,
                            "needs": "1 COURSE",
                            "select_from": ["ECON203", "ECON 305", "ECON 351", "ECON 3**"],
                        },
                    ],
                }
            ],
        }
        items = derive_remaining_items(report)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["detail"], "Still needed")
        self.assertEqual(items[0]["concrete_options"], ["ECON 351"])
        self.assertEqual(items[0]["unresolved_options"], ["ECON 3**"])

        result = build_graduation_plans(report, "20263", start_term="20263")
        self.assertEqual(result["student_state"]["completed_courses"], ["ECON 203"])
        self.assertEqual(result["student_state"]["in_progress_courses"], ["ECON 305"])
        labels = [course["label"] for course in planned_courses(result["scenarios"][0])]
        self.assertNotIn("ECON 203", labels)
        self.assertNotIn("ECON 305", labels)

    def test_wildcard_becomes_explicit_placeholder_after_concrete_choice(self):
        report = report_for(
            ["ECON 351", "ECON 3**"], needs="2 COURSES", remaining_units=8
        )
        result = build_graduation_plans(
            report,
            "20271",
            start_term="20263",
            max_units=8,
            offering_records=[
                {
                    "course_code": "ECON 351",
                    "term": "20263",
                    "offered": True,
                    "units": 4,
                    "source": "USC schedule",
                }
            ],
        )
        courses = planned_courses(result["scenarios"][0])
        concrete = next(course for course in courses if course["course_code"])
        placeholder = next(course for course in courses if not course["course_code"])
        self.assertEqual(concrete["course_code"], "ECON 351")
        self.assertEqual(placeholder["label"], "ECON 3**")
        self.assertTrue(placeholder["is_placeholder"])
        self.assertTrue(placeholder["needs_verification"])
        self.assertFalse(result["scenarios"][0]["requirements_verified"])


class TestPlannerTermsAndConstraints(unittest.TestCase):
    def test_builds_every_season_through_inclusive_target(self):
        terms = terms_through("Fall 2026", "Spring 2028")
        self.assertEqual(
            [term.code for term in terms],
            ["20263", "20271", "20272", "20273", "20281"],
        )

    def test_repeated_fall_history_places_course_in_fall(self):
        report = report_for(["ECON 351"])
        offerings = [
            {"course": "ECON 351", "term": "20241", "offered": False},
            {"course": "ECON 351", "term": "20243", "offered": True},
            {"course": "ECON 351", "term": "20251", "offered": False},
            {"course": "ECON 351", "term": "20253", "offered": True, "units": 4},
        ]
        result = build_graduation_plans(
            report,
            "20273",
            start_term="20261",
            summer_preference="yes",
            offering_records=offerings,
        )
        for scenario in result["scenarios"]:
            course = planned_courses(scenario)[0]
            self.assertEqual(course["term"], "20263")
            self.assertEqual(course["confidence"], "likely")
            self.assertTrue(course["needs_verification"])
            self.assertIn("historical", course["source_summary"])

    def test_summer_exclusion_and_student_unavailable_terms_are_hard(self):
        report = report_for(["WRIT 340"])
        offerings = [
            {"course": "WRIT 340", "term": "20242", "offered": True, "units": 4},
            {"course": "WRIT 340", "term": "20252", "offered": True, "units": 4},
        ]
        excluded = build_graduation_plans(
            report,
            "20263",
            start_term="20261",
            summer_preference="no",
            unavailable_terms=["20261"],
            offering_records=offerings,
        )
        scenario = excluded["scenarios"][0]
        self.assertFalse(scenario["schedule_found"])
        self.assertEqual(next(t for t in scenario["terms"] if t["term"] == "20261")["status"], "unavailable")
        self.assertEqual(next(t for t in scenario["terms"] if t["term"] == "20262")["status"], "summer_skipped")
        self.assertEqual(planned_courses(scenario), [])

        included = build_graduation_plans(
            report,
            "20263",
            start_term="20261",
            summer_preference="yes",
            unavailable_terms=["20261"],
            offering_records=offerings,
        )
        self.assertEqual(planned_courses(included["scenarios"][0])[0]["term"], "20262")

    def test_maximum_units_never_exceeded_and_capacity_is_reported(self):
        report = report_for(
            ["ECON 351", "ECON 352", "ECON 353"],
            needs="3 COURSES",
            remaining_units=12,
        )
        offerings = [
            {"course": code, "term": "20263", "offered": True, "units": 4}
            for code in ("ECON 351", "ECON 352", "ECON 353")
        ]
        result = build_graduation_plans(
            report,
            "20263",
            start_term="20263",
            max_units=8,
            offering_records=offerings,
        )
        for scenario in result["scenarios"]:
            self.assertLessEqual(scenario["peak_term_units"], 8)
            self.assertFalse(scenario["schedule_found"])
            self.assertTrue(any(item["type"] == "capacity" for item in scenario["bottlenecks"]))

    def test_minimum_load_is_respected_when_possible(self):
        report = report_for(
            ["ECON 351", "ECON 352", "ECON 353", "ECON 354"],
            needs="4 COURSES",
            remaining_units=16,
        )
        result = build_graduation_plans(
            report,
            "20271",
            start_term="20263",
            min_units=8,
            max_units=8,
            offering_records=[
                {"course": code, "term": term, "offered": True, "units": 4}
                for code in ("ECON 351", "ECON 352", "ECON 353", "ECON 354")
                for term in ("20263", "20271")
            ],
        )
        for scenario in result["scenarios"]:
            nonempty = [term for term in scenario["terms"] if term["planned_units"]]
            self.assertEqual([term["planned_units"] for term in nonempty], [8, 8])
            self.assertTrue(scenario["placement_found"])
            self.assertFalse(scenario["schedule_found"])
            self.assertEqual(scenario["target_status"], "draft_placement")
            self.assertTrue(
                any(
                    item["type"] == "prerequisite_coverage"
                    for item in scenario["bottlenecks"]
                )
            )

    def test_final_planned_term_is_exempt_from_minimum_load_warning(self):
        result = build_graduation_plans(
            report_for(
                ["ECON 351", "ECON 352"],
                needs="2 COURSES",
                remaining_units=8,
            ),
            "20281",
            start_term="20281",
            min_units=12,
            max_units=16,
            offering_records=[
                {"course": code, "term": "20281", "offered": True, "units": 4}
                for code in ("ECON 351", "ECON 352")
            ],
            prerequisite_records=[
                {
                    "course": code,
                    "prerequisites": [],
                    "verified": True,
                    "source": "official catalogue",
                }
                for code in ("ECON 351", "ECON 352")
            ],
        )

        for scenario in result["scenarios"]:
            final_term = scenario["terms"][-1]
            self.assertEqual(final_term["planned_units"], 8)
            self.assertFalse(final_term["minimum_units_applies"])
            self.assertTrue(final_term["within_unit_limits"])
            self.assertFalse(
                any(
                    item["type"] == "minimum_units"
                    for item in scenario["bottlenecks"]
                )
            )
            self.assertFalse(
                any("below the 12-unit minimum" in warning for warning in scenario["warnings"])
            )

    def test_underfilled_nonfinal_term_still_warns(self):
        courses = ("ECON 351", "ECON 352", "ECON 353", "ECON 354")
        offering_records = []
        for code in courses:
            first_term_only = code == "ECON 351"
            offering_records.extend(
                [
                    {
                        "course": code,
                        "term": "20263",
                        "offered": first_term_only,
                        "units": 4,
                    },
                    {
                        "course": code,
                        "term": "20271",
                        "offered": not first_term_only,
                        "units": 4,
                    },
                ]
            )
        result = build_graduation_plans(
            report_for(list(courses), needs="4 COURSES", remaining_units=16),
            "20271",
            start_term="20263",
            min_units=12,
            max_units=12,
            offering_records=offering_records,
            prerequisite_records=[
                {
                    "course": code,
                    "prerequisites": [],
                    "verified": True,
                    "source": "official catalogue",
                }
                for code in courses
            ],
        )

        for scenario in result["scenarios"]:
            fall, spring = scenario["terms"]
            self.assertEqual((fall["planned_units"], spring["planned_units"]), (4, 12))
            self.assertTrue(fall["minimum_units_applies"])
            self.assertFalse(fall["within_unit_limits"])
            self.assertFalse(spring["minimum_units_applies"])
            self.assertTrue(
                any(
                    item["type"] == "minimum_units" and item["term"] == "20263"
                    for item in scenario["bottlenecks"]
                )
            )


class TestPlannerPrerequisites(unittest.TestCase):
    def test_verified_linear_chain_is_placed_in_strict_term_order(self):
        courses = ("ECON 351", "ECON 352", "ECON 353")
        result = build_graduation_plans(
            report_for(list(courses), needs="3 COURSES", remaining_units=12),
            "20272",
            start_term="20263",
            min_units=4,
            max_units=4,
            offering_records=[
                {"course": code, "term": term, "offered": True, "units": 4}
                for code in courses
                for term in ("20263", "20271", "20272")
            ],
            prerequisite_records=[
                {
                    "course": "ECON 351",
                    "prerequisites": [],
                    "verified": True,
                    "source": "official catalogue",
                },
                {
                    "course": "ECON 352",
                    "prerequisites": ["ECON 351"],
                    "verified": True,
                    "source": "official catalogue",
                },
                {
                    "course": "ECON 353",
                    "prerequisites": ["ECON 352"],
                    "verified": True,
                    "source": "official catalogue",
                },
            ],
        )
        for scenario in result["scenarios"]:
            planned = planned_courses(scenario)
            by_code = {course["course_code"]: course for course in planned}
            self.assertLess(
                by_code["ECON 351"]["term"], by_code["ECON 352"]["term"]
            )
            self.assertLess(
                by_code["ECON 352"]["term"], by_code["ECON 353"]["term"]
            )
            self.assertTrue(scenario["placement_found"])
            self.assertTrue(scenario["schedule_found"])
            self.assertEqual(scenario["target_status"], "verified_schedule")
            self.assertTrue(
                all(course["prerequisites_verified"] for course in planned)
            )

    def test_completed_and_in_progress_prerequisites_are_accepted(self):
        report = report_for(
            ["ECON 352"],
            courses=[
                {
                    "code": "ECON 203",
                    "units": 4,
                    "completed": True,
                    "in_progress": False,
                },
                {
                    "code": "ECON 351",
                    "units": 4,
                    "completed": False,
                    "in_progress": True,
                },
            ],
        )
        result = build_graduation_plans(
            report,
            "20263",
            start_term="20263",
            offering_records=[
                {"course": "ECON 352", "term": "20263", "offered": True, "units": 4}
            ],
            prerequisite_records=[
                {
                    "course": "ECON 352",
                    "prerequisites": ["ECON 203", "ECON 351"],
                    "verified": True,
                }
            ],
        )
        scenario = result["scenarios"][0]
        course = planned_courses(scenario)[0]
        self.assertTrue(scenario["schedule_found"])
        self.assertEqual(
            [item["status"] for item in course["prerequisites"]],
            ["completed", "in_progress_before_plan"],
        )

    def test_missing_prerequisite_keeps_a_slot_as_an_unverified_draft(self):
        result = build_graduation_plans(
            report_for(["ECON 352"]),
            "20263",
            start_term="20263",
            offering_records=[
                {"course": "ECON 352", "term": "20263", "offered": True, "units": 4}
            ],
            prerequisite_records=[
                {
                    "course": "ECON 352",
                    "prerequisites": ["ECON 351"],
                    "verified": True,
                }
            ],
        )
        scenario = result["scenarios"][0]
        course = planned_courses(scenario)[0]
        self.assertTrue(scenario["placement_found"])
        self.assertFalse(scenario["schedule_found"])
        self.assertEqual(course["prerequisites"][0]["status"], "missing")
        self.assertTrue(
            any(
                item["type"] == "prerequisite_missing"
                for item in scenario["bottlenecks"]
            )
        )

    def test_verified_cycle_is_not_rendered_as_a_possible_order(self):
        result = build_graduation_plans(
            report_for(
                ["ECON 351", "ECON 352"], needs="2 COURSES", remaining_units=8
            ),
            "20271",
            start_term="20263",
            max_units=4,
            offering_records=[
                {"course": code, "term": term, "offered": True, "units": 4}
                for code in ("ECON 351", "ECON 352")
                for term in ("20263", "20271")
            ],
            prerequisite_records=[
                {
                    "course": "ECON 351",
                    "prerequisites": ["ECON 352"],
                    "verified": True,
                },
                {
                    "course": "ECON 352",
                    "prerequisites": ["ECON 351"],
                    "verified": True,
                },
            ],
        )
        scenario = result["scenarios"][0]
        self.assertFalse(scenario["placement_found"])
        self.assertFalse(scenario["schedule_found"])
        self.assertEqual(planned_courses(scenario), [])
        self.assertEqual(
            sum(
                item["type"] == "prerequisite_cycle"
                for item in scenario["bottlenecks"]
            ),
            2,
        )


class TestPlannerOutput(unittest.TestCase):
    def test_three_scenarios_are_deterministic_and_explain_every_course(self):
        report = report_for(
            ["ECON 351", "ECON 352"], needs="2 COURSES", remaining_units=8
        )
        kwargs = {
            "start_term": "20263",
            "max_units": 8,
            "summer_preference": "maybe",
            "offering_records": [
                {
                    "course": code,
                    "term": term,
                    "offered": True,
                    "units": 4,
                    "source": "USC schedule",
                }
                for code in ("ECON 351", "ECON 352")
                for term in ("20263", "20271")
            ],
        }
        first = build_graduation_plans(report, "20271", **kwargs)
        second = build_graduation_plans(report, "20271", **kwargs)
        self.assertEqual(first, second)
        self.assertEqual(
            [scenario["name"] for scenario in first["scenarios"]],
            ["Recommended", "Faster", "Lighter"],
        )
        for scenario in first["scenarios"]:
            for course in planned_courses(scenario):
                self.assertTrue(course["reason"])
                self.assertTrue(course["confidence"])
                self.assertTrue(course["source"])
                self.assertIn("needs_verification", course)
        self.assertTrue(any("Prerequisite" in warning for warning in first["warnings"]))
        self.assertIn("not an official degree audit", first["disclaimer"])

    def test_invalid_or_unbounded_constraints_fail_early(self):
        report = report_for(["ECON 351"])
        with self.assertRaises(ValueError):
            build_graduation_plans(report, "20263", min_units=16, max_units=12)
        with self.assertRaises(ValueError):
            build_graduation_plans(report, "20403", start_term="20261")


if __name__ == "__main__":
    unittest.main()
