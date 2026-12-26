"""Truthfulness checks for planner offering evidence."""

from __future__ import annotations

import unittest

from usc_alarm.planner.offerings import (
    OfferingIndex,
    parse_catalogue_seasons,
    summarize_offering_pattern,
)
from usc_alarm.planner.solver import build_graduation_plans

from tests.test_planner import planned_courses, report_for


class OfferingEvidenceTest(unittest.TestCase):
    def test_stale_exact_positive_is_not_confirmed(self):
        assessment = OfferingIndex([
            {
                "course_code": "ECON 351",
                "term_code": 20263,
                "offered": True,
                "fresh": False,
                "source": "USC schedule snapshot",
            }
        ]).assess("ECON 351", 20263)

        self.assertEqual(assessment.status, "stale")
        self.assertEqual(assessment.confidence, "needs_verification")
        self.assertTrue(assessment.schedulable)
        self.assertTrue(assessment.needs_verification)
        self.assertIn("outside the refresh window", assessment.reason)

    def test_completed_negative_observation_blocks_exact_term(self):
        assessment = OfferingIndex([
            {
                "course_code": "ECON 351",
                "term_code": 20263,
                "offered": False,
                "source": "USC schedule snapshot",
            }
        ]).assess("ECON 351", 20263)

        self.assertEqual(assessment.status, "unavailable")
        self.assertFalse(assessment.schedulable)
        self.assertFalse(assessment.needs_verification)

    def test_stale_negative_observation_no_longer_blocks_exact_term(self):
        assessment = OfferingIndex([
            {
                "course_code": "ECON 351",
                "term_code": 20263,
                "offered": False,
                "fresh": False,
                "source": "old USC schedule snapshot",
            }
        ]).assess("ECON 351", 20263)

        self.assertEqual(assessment.status, "stale")
        self.assertTrue(assessment.schedulable)
        self.assertTrue(assessment.needs_verification)
        self.assertIn("listed no active section", assessment.reason)

    def test_positive_only_history_does_not_claim_a_complete_denominator(self):
        assessment = OfferingIndex([
            {"course": "ECON 351", "term": 20243, "offered": True},
            {"course": "ECON 351", "term": 20253, "offered": True},
        ]).assess("ECON 351", 20263)

        self.assertEqual(assessment.confidence, "likely")
        self.assertIn("2 supplied Fall terms", assessment.reason)
        self.assertNotIn("2 of 2", assessment.reason)

    def test_summarizes_strong_fall_history_without_confirming_future(self):
        pattern = summarize_offering_pattern([
            {"course": "ECON 351", "term": 20233, "offered": True},
            {"course": "ECON 351", "term": 20243, "offered": True},
            {"course": "ECON 351", "term": 20253, "offered": False},
            {"course": "ECON 351", "term": 20263, "offered": True},
        ])

        self.assertEqual(pattern["state"], "fall")
        self.assertEqual(pattern["label"], "Usually fall")
        self.assertEqual(pattern["likely_seasons"], ["Fall"])
        self.assertEqual(
            pattern["season_counts"]["fall"],
            {"offered": 3, "observations": 4, "rate_percent": 75.0},
        )
        self.assertTrue(pattern["historical_only"])
        self.assertTrue(pattern["needs_verification"])
        self.assertIn("future offerings are not confirmed", pattern["detail"])

    def test_summarizes_spring_and_fall_only_when_both_clear_threshold(self):
        pattern = summarize_offering_pattern([
            {"course": "ECON 351", "term": 20231, "offered": True},
            {"course": "ECON 351", "term": 20241, "offered": True},
            {"course": "ECON 351", "term": 20233, "offered": True},
            {"course": "ECON 351", "term": 20243, "offered": True},
        ])

        self.assertEqual(pattern["state"], "fall_spring")
        self.assertEqual(pattern["label"], "Fall and spring")
        self.assertEqual(pattern["likely_seasons"], ["Fall", "Spring"])

    def test_two_of_three_is_below_the_67_percent_threshold(self):
        pattern = summarize_offering_pattern([
            {"term": 20231, "offered": True},
            {"term": 20241, "offered": True},
            {"term": 20251, "offered": False},
        ])

        self.assertEqual(pattern["state"], "irregular")
        self.assertEqual(pattern["label"], "Irregular")
        self.assertEqual(pattern["season_counts"]["spring"]["rate_percent"], 66.7)

    def test_duplicate_term_does_not_inflate_pattern_and_negative_wins(self):
        pattern = summarize_offering_pattern([
            {"term": 20243, "offered": True},
            {"term": 20243, "offered": True},
            {"term": 20243, "offered": False},
            {"term": 20253, "offered": True},
        ])

        self.assertEqual(pattern["label"], "Irregular")
        self.assertEqual(
            pattern["season_counts"]["fall"],
            {"offered": 1, "observations": 2, "rate_percent": 50.0},
        )

    def test_no_positive_or_mixed_course_history_is_not_summarized(self):
        no_positive = summarize_offering_pattern([
            {"course": "ECON 351", "term": 20243, "offered": False}
        ])
        mixed = summarize_offering_pattern([
            {"course": "ECON 351", "term": 20243, "offered": True},
            {"course": "ECON 352", "term": 20253, "offered": True},
        ])

        self.assertEqual(no_positive["label"], "No useful history")
        self.assertEqual(mixed["state"], "unknown")
        self.assertIn("multiple courses", mixed["detail"])

    def test_catalogue_seasons_outrank_history_but_never_confirm(self):
        self.assertEqual(parse_catalogue_seasons("FaSp"), ("Fall", "Spring"))
        index = OfferingIndex(
            [
                {
                    "course": "ECON 351",
                    "term": 20241,
                    "offered": True,
                },
                {
                    "course": "ECON 351",
                    "term": 20251,
                    "offered": True,
                },
            ],
            catalogue_terms={"ECON 351": "Fall"},
        )

        fall = index.assess("ECON 351", 20263)
        self.assertEqual(fall.status, "likely")
        self.assertEqual(fall.confidence, "likely")
        self.assertTrue(fall.needs_verification)
        self.assertIn("catalogue lists", fall.reason.lower())
        self.assertIn("not a confirmed published section", fall.reason)

        spring = index.assess("ECON 351", 20271)
        self.assertEqual(spring.status, "unlikely")
        self.assertFalse(spring.schedulable)
        self.assertIn("not Spring", spring.reason)

    def test_exact_schedule_still_beats_catalogue_seasons(self):
        assessment = OfferingIndex(
            [
                {
                    "course_code": "ECON 351",
                    "term_code": 20263,
                    "offered": True,
                    "fresh": True,
                    "source": "USC schedule snapshot",
                }
            ],
            catalogue_terms={"ECON 351": "Spring"},
        ).assess("ECON 351", 20263)

        self.assertEqual(assessment.status, "confirmed")
        self.assertEqual(assessment.confidence, "confirmed")
        self.assertFalse(assessment.needs_verification)

    def test_solver_uses_catalogue_terms_offered_from_prerequisite_records(self):
        result = build_graduation_plans(
            report_for(["ECON 351"]),
            "20271",
            start_term="20263",
            summer_preference="no",
            offering_records=[],
            prerequisite_records=[
                {
                    "course_code": "ECON 351",
                    "prerequisites": [],
                    "verified": True,
                    "source": "USC Catalogue fixture",
                    "terms_offered": "Fall",
                }
            ],
        )
        courses = planned_courses(result["scenarios"][0])
        self.assertEqual(len(courses), 1)
        course = courses[0]
        self.assertEqual(course["course_code"], "ECON 351")
        self.assertEqual(course["term"], "20263")
        self.assertEqual(course["offering_status"], "likely")
        self.assertIn("Catalogue terms offered", course["source_summary"])


if __name__ == "__main__":
    unittest.main()
