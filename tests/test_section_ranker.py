"""Focused tests for explainable published-section ranking."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from usc_alarm.planner.sections import (
    build_rmp_search_url,
    rank_published_sections,
)
from usc_alarm.usc_api import MeetingInfo, SectionInfo, USCClient


def section(
    section_id: str,
    *,
    instructors: list[str] | None = None,
    meetings: tuple[MeetingInfo, ...] = (),
    cancelled: bool = False,
    full: bool = False,
    total_seats: int = 30,
    d_clearance: bool = False,
) -> SectionInfo:
    registered = total_seats if full and total_seats > 0 else 10
    return SectionInfo(
        section_id=section_id,
        course_code="CSCI-103",
        course_name="Introduction to Programming",
        registered_seats=registered,
        total_seats=total_seats,
        is_cancelled=cancelled,
        is_full=full,
        link_code=None,
        section_type="Lecture",
        schedule_text="TBA" if not meetings else "Published schedule",
        units="4.0",
        instructors=instructors or [],
        has_d_clearance=d_clearance,
        meetings=meetings,
    )


def ids(rows):
    return [row.section.section_id for row in rows]


class StructuredMeetingParsingTest(unittest.TestCase):
    def test_get_sections_preserves_text_and_only_valid_structured_meetings(self):
        client = USCClient()
        course = {
            "fullCourseName": "Introduction to Programming",
            "sections": [
                {
                    "sisSectionId": "30201",
                    "registeredSeats": 10,
                    "totalSeats": 30,
                    "schedule": [
                        {
                            "dayCode": "MW",
                            "startTime": "08:30",
                            "endTime": "09:50",
                        },
                        {
                            "days": ["Friday"],
                            "startTime": "17:00",
                            "endTime": "18:20",
                        },
                        {
                            "dayCode": "TTh",
                            "startTime": "11:00",
                            "endTime": "10:00",
                        },
                        {
                            "dayCode": "F",
                            "startTime": "not-a-time",
                            "endTime": "12:00",
                        },
                        {
                            "dayCode": "TBA",
                            "startTime": "12:00",
                            "endTime": "13:00",
                        },
                    ],
                }
            ],
        }
        reply = SimpleNamespace(
            status_code=200, headers={}, content=b"x",
            raise_for_status=lambda: None, json=lambda: course,
        )
        client.session = SimpleNamespace(get=lambda *a, **k: reply)

        parsed = client.get_sections(20263, "CSCI 103")[0]

        self.assertEqual(
            parsed.meetings,
            (
                MeetingInfo("MW", 8 * 60 + 30, 9 * 60 + 50),
                MeetingInfo("Friday", 17 * 60, 18 * 60 + 20),
            ),
        )
        self.assertIn("MW 8:30am–9:50am", parsed.schedule_text)
        self.assertIn("Friday 5:00pm–6:20pm", parsed.schedule_text)


class PublishedSectionRankingTest(unittest.TestCase):
    def test_preferred_neutral_and_avoid_bands_use_name_tokens(self):
        rows = [
            section("neutral", instructors=["Anna Guide"]),
            section("avoid", instructors=["Smith John"]),
            section("preferred", instructors=["Dr Lee Example"]),
        ]

        ranked = rank_published_sections(
            rows,
            {
                "preferred_instructors": "Lee Example; Grace Hopper",
                "avoid_instructors": "John Smith, Ann",
            },
        )

        self.assertEqual(ids(ranked), ["preferred", "neutral", "avoid"])
        self.assertEqual(ranked[0].instructor_preference, "preferred")
        self.assertEqual(ranked[1].instructor_preference, "neutral")
        # Token matching does not treat "Ann" as a substring of "Anna".
        self.assertNotIn("avoid_instructor", ranked[1].flags)
        self.assertEqual(ranked[2].matched_instructors, ("Smith John",))
        self.assertEqual(
            ranked[2].rmp_search_urls,
            (
                "https://www.ratemyprofessors.com/search/professors?"
                "q=Smith+John",
            ),
        )

    def test_any_avoid_match_wins_for_a_co_taught_section(self):
        co_taught = section(
            "co-taught", instructors=["Preferred Person", "Avoid Person"]
        )
        neutral = section("neutral", instructors=["Neutral Person"])

        ranked = rank_published_sections(
            [co_taught, neutral],
            {
                "preferred_instructors": "Preferred Person",
                "avoid_instructors": "Avoid Person",
            },
        )

        self.assertEqual(ids(ranked), ["neutral", "co-taught"])
        self.assertEqual(ranked[1].instructor_preference, "avoid")
        self.assertEqual(ranked[1].matched_instructors, ("Avoid Person",))

    def test_enabled_time_preferences_are_applied_without_guessing_tba(self):
        early = section("early", meetings=(MeetingInfo("MW", 8 * 60, 9 * 60),))
        evening = section(
            "evening", meetings=(MeetingInfo("TTh", 17 * 60, 18 * 60),)
        )
        friday = section("friday", meetings=(MeetingInfo("MWF", 12 * 60, 13 * 60),))
        tba = section("tba")
        normal = section("normal", meetings=(MeetingInfo("TTh", 10 * 60, 11 * 60),))

        ranked = rank_published_sections(
            [early, evening, friday, tba, normal],
            {"avoid_early": True, "avoid_evening": True, "avoid_friday": True},
        )

        by_id = {row.section.section_id: row for row in ranked}
        self.assertIn("early", by_id["early"].flags)
        self.assertIn("evening", by_id["evening"].flags)
        self.assertIn("friday", by_id["friday"].flags)
        self.assertIn("meeting_time_unknown", by_id["tba"].flags)
        self.assertNotIn("early", by_id["tba"].flags)
        self.assertLess(ids(ranked).index("tba"), ids(ranked).index("early"))
        self.assertLess(ids(ranked).index("normal"), ids(ranked).index("evening"))

    def test_cancelled_is_last_and_clearance_and_seats_are_explained(self):
        rows = [
            section("cancelled", cancelled=True, instructors=["Favorite Faculty"]),
            section("d-clearance", d_clearance=True),
            section("full", full=True),
            section("open"),
            section("no-capacity", total_seats=0),
        ]

        ranked = rank_published_sections(
            rows, {"preferred_instructors": "Favorite Faculty"}
        )

        self.assertEqual(ids(ranked)[-1], "cancelled")
        by_id = {row.section.section_id: row for row in ranked}
        self.assertIn("d_clearance", by_id["d-clearance"].flags)
        self.assertIn("full", by_id["full"].flags)
        self.assertIn("no_seat_capacity", by_id["no-capacity"].flags)
        self.assertIn("cancelled", by_id["cancelled"].flags)

    def test_stable_order_and_every_section_is_retained(self):
        rows = [section("first"), section("second"), section("third")]

        ranked = rank_published_sections(rows, {})

        self.assertEqual(ids(ranked), ["first", "second", "third"])
        self.assertEqual(len(ranked), len(rows))
        self.assertEqual({id(row.section) for row in ranked}, {id(row) for row in rows})


class RMPOutboundLinkTest(unittest.TestCase):
    def test_search_link_only_encodes_the_name(self):
        self.assertEqual(
            build_rmp_search_url(" Lee Example "),
            "https://www.ratemyprofessors.com/search/professors?q=Lee+Example",
        )


if __name__ == "__main__":
    unittest.main()
