"""Web-flow tests for automatic instructor ratings on section pages."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usc_alarm.rmp import ProfessorRating
from usc_alarm.storage import Storage
from usc_alarm.usc_api import MeetingInfo, SectionInfo, TermInfo
from usc_alarm.web import create_app


def _section(
    section_id: str,
    instructor: str,
    *,
    start: int = 10 * 60,
) -> SectionInfo:
    return SectionInfo(
        section_id=section_id,
        course_code="ECON-351",
        course_name="Microeconomics for Business",
        registered_seats=10,
        total_seats=30,
        is_cancelled=False,
        is_full=False,
        link_code=None,
        section_type="Lecture",
        schedule_text="MW 10:00am–11:20am",
        units="4.0",
        instructors=[instructor],
        has_d_clearance=False,
        meetings=(MeetingInfo("MW", start, start + 80),),
    )


def _rating(name: str, score: float) -> ProfessorRating:
    return ProfessorRating(
        name=name,
        department="Economics",
        overall_rating=score,
        difficulty_rating=3.1,
        would_take_again_pct=80.0,
        total_ratings=21,
        profile_url="https://www.ratemyprofessors.com/professor/424242",
        school="University of Southern California",
        legacy_id=424242,
        cached=True,
        fetched_at="2026-07-23T00:00:00+00:00",
    )


class _USCClient:
    def __init__(self) -> None:
        self.sections = [
            _section("30001", "Cached Professor"),
            _section("30002", "Uncached Professor"),
            _section("30003", "TBA"),
        ]

    def get_active_terms(self):
        return [TermInfo(20263, "Fall", 2026, "active")]

    def get_sections(self, term_code, course_code):
        self.last_request = (term_code, course_code)
        return list(self.sections)

    def get_section(self, term_code, course_code, section_id):
        return next(
            (row for row in self.sections if row.section_id == str(section_id)),
            None,
        )


class _CacheOnlyRmp:
    """Stub client: one cached professor, everything else is a miss."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def cached_professor(self, name: str) -> ProfessorRating | None:
        self.calls.append(name)
        if name == "Cached Professor":
            return _rating(name, 4.7)
        return None


class InstructorWebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "web.db")
        self.usc = _USCClient()
        self.app = create_app(
            storage=self.storage,
            usc_client=self.usc,
            start_poller=False,
        )
        self.app.config.update(TESTING=True)
        self.rmp = _CacheOnlyRmp()
        self.app.rmp_client = self.rmp
        self.client = self.app.test_client()
        self._post(
            "/register",
            {
                "username": "jane",
                "email": "jane@example.com",
                "password": "password123",
                "confirm_password": "password123",
            },
            follow_redirects=True,
        )
        self.user_id = self.storage.get_user_by_username("jane").id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _csrf(self) -> str:
        with self.client.session_transaction() as session:
            return session.get("csrf_token", "")

    def _post(self, url: str, data: dict | None = None, **kwargs):
        self.client.get("/login")
        values = dict(data or {})
        values.setdefault("csrf_token", self._csrf())
        return self.client.post(url, data=values, **kwargs)

    def test_lookup_shows_cached_ratings_automatically(self) -> None:
        self.storage.set_setting("hide_ratings", "0")
        response = self.client.get(
            "/lookup?term_code=20263&course_code=ECON-351"
        )
        self.assertEqual(response.status_code, 200)
        # Cached rating renders inline with the profile link.
        self.assertIn(b"RMP 4.7/5", response.data)
        self.assertIn(
            b"https://www.ratemyprofessors.com/professor/424242",
            response.data,
        )
        # Uncached names get a search link plus an async-fill marker.
        self.assertIn(
            b'data-rmp-instructor="Uncached Professor"', response.data
        )
        self.assertIn(
            b"https://www.ratemyprofessors.com/search/professors?q=Uncached+Professor",
            response.data,
        )
        # Ratings never trigger live lookups during page render.
        self.assertEqual(
            self.rmp.calls, ["Cached Professor", "Uncached Professor"]
        )
        # TBA rows stay plain and every section remains visible.
        self.assertIn(b"30001", response.data)
        self.assertIn(b"30002", response.data)
        self.assertIn(b"30003", response.data)
        self.assertNotIn(b'data-rmp-instructor="TBA"', response.data)

    def test_manual_preference_pages_are_retired(self) -> None:
        self.assertEqual(
            self.client.get("/plan/instructors").status_code, 404
        )
        response = self.client.get(
            "/lookup?term_code=20263&course_code=ECON-351"
        )
        self.assertNotIn(b"Set preference", response.data)
        self.assertNotIn(b"Instructor preferences", response.data)


if __name__ == "__main__":
    unittest.main()
