"""Focused tests for the explicit USC offering-history importer."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from usc_alarm.planner import offering_import as import_offerings
from usc_alarm.storage import Storage
from usc_alarm.usc_api import (
    SectionInfo,
    TermInfo,
    USCAPIError,
    USCCourseNotFound,
)


def section(
    section_id: str,
    *,
    cancelled: bool = False,
    instructor: str = "Ada Advisor",
    schedule: str = "MW 10:00am–11:50am",
    units: str = "4.0",
    d_clearance: bool = False,
) -> SectionInfo:
    return SectionInfo(
        section_id=section_id,
        course_code="ECON-351",
        course_name="Microeconomics for Business",
        registered_seats=10,
        total_seats=30,
        is_cancelled=cancelled,
        is_full=False,
        link_code=None,
        section_type="Lecture",
        schedule_text=schedule,
        units=units,
        instructors=[instructor],
        has_d_clearance=d_clearance,
    )


class FakeClient:
    base_url = "https://classes.example.test"

    def __init__(self, responses, *, terms=None, term_error=None):
        self.responses = responses
        self.calls = []
        self.term_calls = 0
        self.terms = (
            terms
            if terms is not None
            else [
                TermInfo(
                    term_code=20263,
                    season="Fall",
                    year=2026,
                    status="active",
                )
            ]
        )
        self.term_error = term_error

    def get_sections(self, term_code, course_code):
        self.calls.append((term_code, course_code))
        response = self.responses[(term_code, course_code)]
        if isinstance(response, Exception):
            raise response
        return response

    def get_all_terms(self):
        self.term_calls += 1
        if self.term_error is not None:
            raise self.term_error
        return self.terms


class ImportOfferingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "offerings.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_saves_only_active_positive_sections_with_provenance(self):
        client = FakeClient({
            (20263, "ECON-351"): [
                section("1", d_clearance=True),
                section("2", instructor="Grace Guide"),
                section("3", cancelled=True, instructor="Cancelled Person"),
            ]
        })
        output = io.StringIO()

        summary = import_offerings.import_observed_offerings(
            storage=self.storage,
            client=client,
            terms=["Fall 2026"],
            courses=["econ 351"],
            stdout=output,
            stderr=io.StringIO(),
        )

        self.assertEqual(
            (summary.requested, summary.available, summary.unavailable),
            (1, 1, 0),
        )
        row = self.storage.get_course_offerings(["ECON 351"])[0]
        self.assertTrue(row["offered"])
        self.assertTrue(row["import_complete"])
        self.assertEqual(row["section_count"], 2)
        self.assertEqual(row["instructors"], ["Ada Advisor", "Grace Guide"])
        self.assertNotIn("Cancelled Person", row["instructors"])
        self.assertTrue(row["has_d_clearance"])
        self.assertEqual(row["units"], "4.0")
        self.assertEqual(
            row["source_url"],
            "https://classes.example.test/api/Courses/Course?"
            "termCode=20263&courseCode=ECON-351",
        )
        self.assertIn("IMPORTED Fall 2026 ECON 351", output.getvalue())

    def test_successful_empty_and_cancelled_replace_stale_positive_but_failure_does_not(self):
        self.storage.save_course_offering(
            course_code="ECON-351",
            term_code=20263,
            season="Fall",
            year=2026,
            offered=True,
            section_count=1,
            source_url="existing-positive",
            import_complete=True,
        )
        client = FakeClient({
            (20263, "ECON-351"): USCAPIError("temporary outage"),
            (20263, "MATH-125"): [],
            (20263, "WRIT-150"): [section("9", cancelled=True)],
        })
        output = io.StringIO()
        errors = io.StringIO()

        summary = import_offerings.import_observed_offerings(
            storage=self.storage,
            client=client,
            terms=["20263"],
            courses=["ECON 351", "MATH 125", "WRIT 150"],
            stdout=output,
            stderr=errors,
        )

        self.assertEqual(
            (summary.available, summary.unavailable, summary.failed),
            (0, 2, 1),
        )
        rows = {
            row["course_code"]: row
            for row in self.storage.get_course_offerings()
        }
        # The failed ECON refresh preserves the last known observation.
        self.assertTrue(rows["ECON 351"]["offered"])
        self.assertEqual(rows["ECON 351"]["source_url"], "existing-positive")
        # Successful empty/cancelled results are completed negative evidence.
        self.assertFalse(rows["MATH 125"]["offered"])
        self.assertFalse(rows["WRIT 150"]["offered"])
        self.assertTrue(rows["MATH 125"]["import_complete"])
        self.assertIn("UNAVAILABLE Fall 2026", output.getvalue())
        self.assertIn("no offering record was written", errors.getvalue())
        self.assertEqual(client.term_calls, 1)

    def test_definitive_absence_is_negative_only_for_a_recognized_term(self):
        client = FakeClient({
            (20263, "ECON-351"): USCCourseNotFound("absent"),
            (20263, "MATH-125"): USCCourseNotFound("absent"),
        })
        output = io.StringIO()

        summary = import_offerings.import_observed_offerings(
            storage=self.storage,
            client=client,
            terms=["20263"],
            courses=["ECON 351", "MATH 125"],
            stdout=output,
            stderr=io.StringIO(),
        )

        self.assertEqual((summary.unavailable, summary.failed), (2, 0))
        self.assertEqual(client.term_calls, 1)
        rows = self.storage.get_course_offerings()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not row["offered"] for row in rows))
        self.assertTrue(all(row["import_complete"] for row in rows))
        self.assertIn("course was not found", output.getvalue())

    def test_unrecognized_term_and_term_list_failure_never_write_negatives(self):
        cases = [
            (
                FakeClient(
                    {(20263, "ECON-351"): USCCourseNotFound("absent")},
                    terms=[
                        TermInfo(
                            term_code=20262,
                            season="Summer",
                            year=2026,
                            status="active",
                        )
                    ],
                ),
                "not present",
            ),
            (
                FakeClient(
                    {(20263, "ECON-351"): []},
                    term_error=USCAPIError("term endpoint outage"),
                ),
                "could not be fetched",
            ),
        ]
        for client, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                db_name = f"{client.term_calls}-{expected_error}.db"
                storage = Storage(Path(self.tmp.name) / db_name)
                errors = io.StringIO()
                summary = import_offerings.import_observed_offerings(
                    storage=storage,
                    client=client,
                    terms=["20263"],
                    courses=["ECON 351"],
                    stdout=io.StringIO(),
                    stderr=errors,
                )

                self.assertEqual((summary.unavailable, summary.failed), (0, 1))
                self.assertEqual(client.term_calls, 1)
                self.assertEqual(storage.get_course_offerings(), [])
                self.assertIn(expected_error, errors.getvalue())
                self.assertIn("no negative offering record", errors.getvalue())

    def test_request_is_normalized_deduplicated_and_bounded(self):
        terms, courses = import_offerings.validate_request(
            ["20263", "Fall 2026"], ["ECON 351", "econ-351"]
        )
        self.assertEqual([term.code for term in terms], ["20263"])
        self.assertEqual(courses, ["ECON 351"])

        with self.assertRaisesRegex(
            import_offerings.ImportInputError, "limit is 256"
        ):
            import_offerings.validate_request(
                [f"{year}{season}" for year in range(2024, 2028) for season in (1, 2, 3)],
                [f"CSCI {number}" for number in range(100, 122)],
            )
        with self.assertRaises(import_offerings.ImportInputError):
            import_offerings.validate_request(["Winter 2026"], ["ECON 351"])


if __name__ == "__main__":
    unittest.main()


class SettledEvidenceTest(unittest.TestCase):
    """Archived terms never change, so a recorded answer is never re-fetched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(Path(self.tmp.name) / "offerings.db")
        self.addCleanup(self.storage.close)

    def client(self, active_terms):
        terms = import_offerings.evidence_terms_for_target("20271")
        client = FakeClient(
            {(int(t), "ECON-351"): [section("1")] for t in terms},
            terms=[TermInfo(int(t), "x", 2000, "active") for t in terms],
        )
        client.get_active_terms = lambda: [
            TermInfo(code, "x", 2000, "active") for code in active_terms
        ]
        return client, terms

    def test_force_refresh_skips_recorded_archived_terms(self):
        client, terms = self.client(active_terms=[20271, 20263])
        first, _ = import_offerings.refresh_plan_offering_evidence(
            storage=self.storage, client=client, target_term="20271",
            course_codes=["ECON 351"], force=True,
        )
        self.assertEqual(len(client.calls), len(terms))
        client.calls.clear()
        again, _ = import_offerings.refresh_plan_offering_evidence(
            storage=self.storage, client=client, target_term="20271",
            course_codes=["ECON 351"], force=True,
        )
        # Only the terms USC still publishes are asked again.
        self.assertEqual(sorted(c[0] for c in client.calls), [20263, 20271])
        self.assertEqual(again.requested, 2)

    def test_unknown_active_terms_settle_nothing(self):
        client, terms = self.client(active_terms=[])
        for _ in range(2):
            import_offerings.refresh_plan_offering_evidence(
                storage=self.storage, client=client, target_term="20271",
                course_codes=["ECON 351"], force=True,
            )
        self.assertEqual(len(client.calls), 2 * len(terms))

    def test_rate_limit_stops_the_import(self):
        from usc_alarm.usc_api import USCRateLimited

        terms = import_offerings.evidence_terms_for_target("20271")
        client = FakeClient(
            {(int(t), "ECON-351"): USCRateLimited("slow down", 120) for t in terms}
        )
        client.get_active_terms = lambda: []
        summary, _ = import_offerings.refresh_plan_offering_evidence(
            storage=self.storage, client=client, target_term="20271",
            course_codes=["ECON 351"], force=True,
        )
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(summary.failed, len(terms))
