"""Focused tests for conservative published-section conflict checks."""

from __future__ import annotations

import unittest

from usc_alarm.planner.conflicts import (
    MAX_SELECTED_SECTIONS,
    meetings_conflict,
    normalize_day_set,
    sections_conflict,
    selected_section_conflicts,
    selection_coverage,
)
from usc_alarm.usc_api import MeetingInfo, SectionInfo


def meeting(day_code: str, start: int, end: int) -> MeetingInfo:
    return MeetingInfo(day_code, start, end)


def section(
    section_id: str,
    *,
    course_code: str = "CSCI-103",
    meetings: tuple[MeetingInfo, ...] = (),
) -> SectionInfo:
    return SectionInfo(
        section_id=section_id,
        course_code=course_code,
        course_name="Published course",
        registered_seats=10,
        total_seats=30,
        is_cancelled=False,
        is_full=False,
        link_code=None,
        section_type="Lecture",
        schedule_text="Published schedule" if meetings else "TBA",
        units="4.0",
        instructors=[],
        has_d_clearance=False,
        meetings=meetings,
    )


class NormalizeDaySetTest(unittest.TestCase):
    def test_normalizes_codes_words_and_compact_combinations(self):
        cases = {
            "M": {"M"},
            "T": {"T"},
            "W": {"W"},
            "Th": {"Th"},
            "F": {"F"},
            "Sa": {"Sa"},
            "Su": {"Su"},
            "Monday / Wednesday, Friday": {"M", "W", "F"},
            "Mon-Wed-Fri": {"M", "W", "F"},
            "MWF": {"M", "W", "F"},
            "TTh": {"T", "Th"},
            "SaSu": {"Sa", "Su"},
            "t th": {"T", "Th"},
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_day_set(raw), frozenset(expected))

    def test_unknown_or_partially_unknown_codes_are_not_guessed(self):
        for raw in ("", "TBA", "ARR", "R", "S", "MWX", "M/TBA"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_day_set(raw), frozenset())
        with self.assertRaises(TypeError):
            normalize_day_set(None)  # type: ignore[arg-type]


class MeetingConflictTest(unittest.TestCase):
    def test_same_day_time_overlap_conflicts(self):
        self.assertTrue(
            meetings_conflict(
                meeting("MWF", 10 * 60, 11 * 60),
                meeting("W", 10 * 60 + 30, 12 * 60),
            )
        )

    def test_touching_ranges_and_different_days_do_not_conflict(self):
        morning = meeting("M", 9 * 60, 10 * 60)
        self.assertFalse(meetings_conflict(morning, meeting("M", 10 * 60, 11 * 60)))
        self.assertFalse(meetings_conflict(morning, meeting("T", 9 * 60, 11 * 60)))

    def test_unknown_day_does_not_invent_a_conflict(self):
        self.assertFalse(
            meetings_conflict(
                meeting("TBA", 9 * 60, 11 * 60),
                meeting("MWF", 9 * 60, 11 * 60),
            )
        )

    def test_malformed_times_are_rejected(self):
        for malformed in (
            meeting("M", -1, 60),
            meeting("M", 60, 60),
            meeting("M", 120, 60),
            meeting("M", 60, 1441),
        ):
            with self.subTest(malformed=malformed):
                with self.assertRaises(ValueError):
                    meetings_conflict(malformed, meeting("M", 60, 120))


class SectionConflictTest(unittest.TestCase):
    def test_checks_every_structured_meeting(self):
        first = section(
            "10001",
            meetings=(meeting("MW", 9 * 60, 10 * 60), meeting("F", 13 * 60, 14 * 60)),
        )
        second = section(
            "10002",
            course_code="MATH-125",
            meetings=(meeting("F", 13 * 60 + 30, 15 * 60),),
        )
        third = section("10003", meetings=(meeting("TTh", 9 * 60, 10 * 60),))

        self.assertTrue(sections_conflict(first, second))
        self.assertFalse(sections_conflict(first, third))

    def test_same_section_is_rejected(self):
        original = section("10001", meetings=(meeting("M", 9 * 60, 10 * 60),))
        with self.assertRaisesRegex(ValueError, "itself"):
            sections_conflict(original, original)


class SelectedSectionConflictsTest(unittest.TestCase):
    def test_returns_deterministic_explainable_pair_records(self):
        first = section(
            "10001",
            course_code="CSCI-103",
            meetings=(meeting("MW", 9 * 60, 11 * 60),),
        )
        second = section(
            "10002",
            course_code="MATH-125",
            meetings=(meeting("W", 10 * 60 + 30, 12 * 60),),
        )
        third = section(
            "10003",
            course_code="WRIT-150",
            meetings=(meeting("W", 12 * 60, 13 * 60),),
        )

        conflicts = selected_section_conflicts([first, second, third])

        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual((conflict.first_index, conflict.second_index), (0, 1))
        self.assertEqual((conflict.first_section_id, conflict.second_section_id), ("10001", "10002"))
        self.assertEqual(conflict.meeting_conflicts[0].days, ("W",))
        self.assertEqual(conflict.meeting_conflicts[0].overlap_start_minutes, 10 * 60 + 30)
        self.assertEqual(conflict.meeting_conflicts[0].overlap_end_minutes, 11 * 60)
        self.assertEqual(conflict.meeting_conflicts[0].overlap_minutes, 30)
        self.assertIn("Wednesday from 10:30am to 11:00am", conflict.reason)

    def test_pair_order_follows_selection_order(self):
        rows = [
            section("a", meetings=(meeting("M", 9 * 60, 12 * 60),)),
            section("b", meetings=(meeting("M", 9 * 60, 12 * 60),)),
            section("c", meetings=(meeting("M", 9 * 60, 12 * 60),)),
        ]
        self.assertEqual(
            [(row.first_index, row.second_index) for row in selected_section_conflicts(rows)],
            [(0, 1), (0, 2), (1, 2)],
        )

    def test_selection_rejects_duplicates_oversize_and_malformed_objects(self):
        duplicate = [section("12345"), section(" 12345 ")]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            selected_section_conflicts(duplicate)

        too_many = [section(str(index)) for index in range(MAX_SELECTED_SECTIONS + 1)]
        with self.assertRaisesRegex(ValueError, "at most"):
            selected_section_conflicts(too_many)

        with self.assertRaises(TypeError):
            selected_section_conflicts([section("good"), object()])  # type: ignore[list-item]

        malformed_meetings = section("bad")
        object.__setattr__(malformed_meetings, "meetings", [meeting("M", 0, 60)])
        with self.assertRaisesRegex(TypeError, "meetings must be a tuple"):
            selected_section_conflicts([malformed_meetings])


class SelectionCoverageTest(unittest.TestCase):
    def test_counts_known_unknown_and_missing_meetings(self):
        coverage = selection_coverage(
            [
                section("known", meetings=(meeting("TTh", 9 * 60, 10 * 60),)),
                section("unknown", meetings=(meeting("TBA", 9 * 60, 10 * 60),)),
                section("missing"),
            ]
        )

        self.assertEqual(coverage.section_count, 3)
        self.assertEqual(coverage.meeting_count, 2)
        self.assertEqual(coverage.known_meeting_count, 1)
        self.assertEqual(coverage.unknown_meeting_count, 1)
        self.assertEqual(coverage.sections_without_meetings, ("missing",))
        self.assertEqual(coverage.sections_without_meeting_count, 1)
        self.assertTrue(coverage.has_unknown_meetings)
        self.assertFalse(coverage.is_complete)
        self.assertEqual(len(coverage.warnings), 2)

    def test_empty_selection_has_complete_zero_coverage(self):
        coverage = selection_coverage([])
        self.assertEqual(coverage.section_count, 0)
        self.assertEqual(coverage.unknown_meeting_count, 0)
        self.assertTrue(coverage.is_complete)
        self.assertEqual(coverage.warnings, ())


if __name__ == "__main__":
    unittest.main()
