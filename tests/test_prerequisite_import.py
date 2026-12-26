"""Tests for exact-only parsing of saved USC course-detail HTML."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.planner.prerequisites import MAX_HTML_CHARS, parse_saved_course_html


SOURCE_URL = (
    "https://catalogue.usc.edu/preview_course_nopop.php?catoid=21&coid=319999"
)


def course_page(
    prerequisite_html: str | None,
    *,
    heading: str = "ECON 352 - Macroeconomics",
    terms_offered: str | None = "FaSp",
) -> str:
    prerequisite = (
        ""
        if prerequisite_html is None
        else f"<p><strong>Prerequisite(s):</strong> {prerequisite_html}</p>"
    )
    terms = (
        ""
        if terms_offered is None
        else f"<p>Terms Offered: {terms_offered}</p>"
    )
    return f"""
    <!doctype html>
    <html><head><title>USC Catalogue</title></head><body>
      <h1 id="course_preview_title">{heading}</h1>
      <p>Units: 4</p>
      {terms}
      {prerequisite}
      <p>Registration Restriction: none listed in this fixture</p>
    </body></html>
    """


def parse(html: str, **overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "catoid": 21,
        "catalogue_label": "2025-2026",
        "source_url": SOURCE_URL,
    }
    kwargs.update(overrides)
    return parse_saved_course_html(html, **kwargs)  # type: ignore[arg-type]


class TestVerifiedSavedCoursePrerequisites(unittest.TestCase):
    def test_simple_conjunction_is_a_json_serializable_solver_record(self) -> None:
        record = parse(
            course_page(
                '<a href="preview_course_nopop.php?coid=1">ECON 203</a>, '
                '<a href="preview_course_nopop.php?coid=2">ECON 205</a>, and '
                '<a href="preview_course_nopop.php?coid=3">MATH 118x</a>.'
            ),
            verified_at="2026-07-16T12:30:00-07:00",
        )

        self.assertEqual(record["course_code"], "ECON 352")
        self.assertEqual(record["title"], "Macroeconomics")
        self.assertEqual(record["units"], 4.0)
        self.assertEqual(record["terms_offered"], "Fall,Spring")
        self.assertEqual(
            record["prerequisites"], ["ECON 203", "ECON 205", "MATH 118X"]
        )
        self.assertTrue(record["verified"])
        self.assertFalse(record["needs_review"])
        self.assertIsNone(record["issue"])
        self.assertIn("catoid 21", str(record["source"]))
        self.assertIn("checked 2026-07-16", str(record["source"]))

    def test_noncanonical_source_url_cannot_be_verified(self) -> None:
        for source_url in (
            SOURCE_URL + "&extra=1",
            SOURCE_URL + "#saved",
            SOURCE_URL.replace(
                "catalogue.usc.edu", "user@catalogue.usc.edu"
            ),
        ):
            with self.subTest(source_url=source_url):
                record = parse(
                    course_page("ECON 203"), source_url=source_url
                )
                self.assertFalse(record["verified"])
                self.assertTrue(record["needs_review"])
                self.assertIn("source URL", str(record["issue"]))
        json.dumps(record)

    def test_terms_offered_are_parsed_from_compact_and_inline_labels(self) -> None:
        compact = parse(course_page("No prerequisites.", terms_offered="FaSpSm"))
        self.assertEqual(compact["terms_offered"], "Fall,Spring,Summer")

        inline = parse(
            course_page(None, terms_offered=None).replace(
                "<p>Units: 4</p>",
                "<p>Units: 4. Terms Offered: Fall, Spring</p>",
            )
        )
        self.assertEqual(inline["terms_offered"], "Fall,Spring")
        self.assertFalse(inline["verified"])

        missing = parse(course_page("No prerequisites.", terms_offered=None))
        self.assertIsNone(missing["terms_offered"])

    def test_only_explicit_none_verifies_an_empty_list(self) -> None:
        record = parse(course_page("No prerequisites."))

        self.assertTrue(record["verified"])
        self.assertEqual(record["prerequisites"], [])
        self.assertEqual(record["raw_prerequisite_text"], "No prerequisites.")

        missing = parse(course_page(None))
        self.assertFalse(missing["verified"])
        self.assertTrue(missing["needs_review"])
        self.assertIsNone(missing["raw_prerequisite_text"])
        self.assertIn("absence does not prove", str(missing["issue"]))


class TestUnverifiedSavedCoursePrerequisites(unittest.TestCase):
    def test_ambiguous_or_non_course_rules_retain_raw_text(self) -> None:
        cases = {
            "ECON 203 or ECON 205": "Alternative",
            "ECON 203 and concurrent enrollment in ECON 205": "concurrent",
            "ECON 203 and permission of instructor": "Permission",
            "ECON 203 and junior standing": "standing",
            "ECON 203 with a minimum grade of C": "grade",
            "ECON 203 or placement examination": "Alternative",
            "ECON 203; economics majors only": "restrictions",
            "completion of introductory economics": "simple explicit",
        }
        for raw, issue_fragment in cases.items():
            with self.subTest(raw=raw):
                record = parse(course_page(raw))
                self.assertFalse(record["verified"])
                self.assertTrue(record["needs_review"])
                self.assertEqual(record["raw_prerequisite_text"], raw)
                self.assertEqual(record["prerequisites"], [])
                self.assertIn(issue_fragment.casefold(), str(record["issue"]).casefold())

    def test_wrong_source_multiple_courses_and_truncation_never_verify(self) -> None:
        wrong_catalogue = parse(
            course_page("ECON 203"),
            source_url=(
                "https://catalogue.usc.edu/preview_course_nopop.php?"
                "catoid=22&coid=319999"
            ),
        )
        self.assertFalse(wrong_catalogue["verified"])
        self.assertIn("does not match", str(wrong_catalogue["issue"]))

        multiple = course_page("ECON 203").replace(
            "</body>", "<h2>ECON 353 - Advanced Macroeconomics</h2></body>"
        )
        multiple_record = parse(multiple)
        self.assertFalse(multiple_record["verified"])
        self.assertIsNone(multiple_record["course_code"])
        self.assertIn("multiple", str(multiple_record["issue"]))

        truncated = course_page("ECON 203").replace("</body></html>", "")
        truncated_record = parse(truncated)
        self.assertFalse(truncated_record["verified"])
        self.assertIn("closing html", str(truncated_record["issue"]))

    def test_malformed_empty_and_oversized_inputs_are_bounded(self) -> None:
        empty_value = parse(course_page(""))
        self.assertFalse(empty_value["verified"])
        self.assertEqual(empty_value["raw_prerequisite_text"], "")
        self.assertIn("no value", str(empty_value["issue"]))

        with self.assertRaisesRegex(ValueError, "at most"):
            parse("x" * (MAX_HTML_CHARS + 1))


if __name__ == "__main__":
    unittest.main()
