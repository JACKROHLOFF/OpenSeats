"""Acceptance tests for planned-term published section selection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usc_alarm.storage import Storage, utc_now
from usc_alarm.usc_api import MeetingInfo, SectionInfo, TermInfo, USCAPIError
from usc_alarm.web import create_app


TERM_CODE = 20263


def section(
    section_id: str,
    course_code: str,
    instructor: str,
    *,
    day_code: str = "M",
    start: int = 10 * 60,
    end: int = 11 * 60,
    meetings_known: bool = True,
    registered: int = 10,
    total: int = 30,
    cancelled: bool = False,
) -> SectionInfo:
    meetings = (
        (MeetingInfo(day_code, start, end),) if meetings_known else ()
    )
    return SectionInfo(
        section_id=section_id,
        course_code=course_code,
        course_name=f"{course_code} published course",
        registered_seats=registered,
        total_seats=total,
        is_cancelled=cancelled,
        is_full=registered >= total,
        link_code="A",
        section_type="Lecture",
        schedule_text=(
            f"{day_code} published time" if meetings_known else "TBA"
        ),
        units="4.0",
        instructors=[instructor],
        has_d_clearance=False,
        meetings=meetings,
    )


class PublishedUSCClient:
    """Small keyed USC fake that preserves live revalidation semantics."""

    def __init__(self) -> None:
        self.active_terms = [TermInfo(TERM_CODE, "Fall", 2026, "active")]
        self.fail_terms = False
        self.fail_courses: set[str] = set()
        self.calls: list[tuple[int, str]] = []
        self.sections = {
            "ECON-351": [
                section(
                    "30001",
                    "ECON-351",
                    "Neutral Professor",
                    day_code="T",
                    registered=30,
                    total=30,
                ),
                section(
                    "30002",
                    "ECON-351",
                    "Preferred Professor",
                    day_code="M",
                    start=10 * 60,
                    end=11 * 60,
                ),
                section(
                    "30003",
                    "ECON-351",
                    "Cancelled Professor",
                    day_code="W",
                    cancelled=True,
                ),
            ],
            "MATH-125": [
                section(
                    "40001",
                    "MATH-125",
                    "Math Professor",
                    day_code="W",
                    start=12 * 60,
                    end=13 * 60,
                ),
                section(
                    "40002",
                    "MATH-125",
                    "Conflict Professor",
                    day_code="M",
                    start=10 * 60 + 30,
                    end=11 * 60 + 30,
                ),
                section(
                    "40003",
                    "MATH-125",
                    "TBA Professor",
                    meetings_known=False,
                ),
            ],
        }

    def get_active_terms(self):
        if self.fail_terms:
            raise USCAPIError("simulated term-list outage")
        return list(self.active_terms)

    def get_sections(self, term_code, course_code):
        key = str(course_code)
        self.calls.append((int(term_code), key))
        if key in self.fail_courses:
            raise USCAPIError(f"simulated {key} outage")
        return list(self.sections.get(key, ()))


def plan_result() -> dict:
    def planned_term(courses: tuple[str, ...]) -> dict:
        return {
            "term": str(TERM_CODE),
            "label": "Fall 2026",
            "season": "Fall",
            "status": "planned",
            "planned_units": len(courses) * 4,
            "courses": [
                {
                    "course_code": code,
                    "label": code,
                    "units": 4,
                    "requirement": "Test requirement",
                    "detail": "Test requirement",
                    "reason": ["Placed for a deterministic web test."],
                    "confidence": "confirmed",
                    "offering_status": "confirmed",
                    "source": [],
                    "needs_verification": False,
                }
                for code in courses
            ],
        }

    return {
        "planner_version": 2,
        "target_term": {"code": str(TERM_CODE), "label": "Fall 2026"},
        "constraints": {"max_units": 16},
        "warnings": [],
        "scenarios": [
            {
                "name": "Recommended",
                "slug": "recommended",
                "terms": [planned_term(("ECON 351", "MATH 125"))],
                "warnings": [],
                "bottlenecks": [],
            },
            {
                "name": "Lighter",
                "slug": "lighter",
                "terms": [planned_term(("ECON 351",))],
                "warnings": [],
                "bottlenecks": [],
            },
        ],
    }


class PlanSectionsWebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "web.db")
        self.user = self.storage.create_user("planner", "password123")
        self.other = self.storage.create_user("other", "password123")
        self.usc = PublishedUSCClient()
        self.app = create_app(
            storage=self.storage,
            usc_client=self.usc,
            start_poller=False,
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        self._sign_in_as(self.user.id)
        self.plan_id = self.storage.save_plan_scenario(
            self.user.id,
            name="Published section plan",
            input_hash="published-sections-fixture",
            status="complete",
            result=plan_result(),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @property
    def sections_url(self) -> str:
        return (
            f"/plan/result/{self.plan_id}/term/{TERM_CODE}/sections"
            "?scenario=recommended"
        )

    @property
    def watch_url(self) -> str:
        return f"/plan/result/{self.plan_id}/term/{TERM_CODE}/sections/watch"

    def _sign_in_as(self, user_id: int) -> None:
        with self.client.session_transaction() as session:
            session["user_id"] = user_id
        self.client.get("/login")

    def _csrf(self) -> str:
        with self.client.session_transaction() as session:
            return session.get("csrf_token", "")

    def _post_watch(
        self,
        selections: list[str],
        *,
        accept_unknown: bool = False,
        follow_redirects: bool = True,
    ):
        data: dict[str, str | list[str]] = {
            "csrf_token": self._csrf(),
            "scenario": "recommended",
            "selection": selections,
        }
        if accept_unknown:
            data["accept_unknown"] = "1"
        return self.client.post(
            self.watch_url,
            data=data,
            follow_redirects=follow_redirects,
        )

    def test_next_term_bridge_opens_published_selected_scenario(self) -> None:
        self.storage.set_setting("hide_plan", "0")
        self.assertTrue(
            self.storage.select_plan_scenario(
                self.plan_id, self.user.id, "lighter"
            )
        )

        response = self.client.get("/plan/next-term")

        self.assertEqual(response.status_code, 302)
        self.assertIn(
            f"/plan/result/{self.plan_id}/term/{TERM_CODE}/sections",
            response.headers["Location"],
        )
        self.assertIn("scenario=lighter", response.headers["Location"])

    def test_next_term_bridge_never_invents_an_unpublished_term(self) -> None:
        self.storage.set_setting("hide_plan", "0")
        self.usc.active_terms = []

        response = self.client.get("/plan/next-term", follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"has not published sections", response.data)
        self.assertIn(b"historical placements remain estimates", response.data)

    def test_owned_foreign_and_invalid_plan_contexts(self) -> None:
        owned = self.client.get(self.sections_url)
        self.assertEqual(owned.status_code, 200)
        self.assertIn(b"Build your Fall 2026 watch list", owned.data)

        bad_scenario = self.client.get(
            f"/plan/result/{self.plan_id}/term/{TERM_CODE}/sections"
            "?scenario=does-not-exist"
        )
        self.assertEqual(bad_scenario.status_code, 404)
        bad_term = self.client.get(
            f"/plan/result/{self.plan_id}/term/20262/sections"
            "?scenario=recommended"
        )
        self.assertEqual(bad_term.status_code, 404)

        self._sign_in_as(self.other.id)
        foreign_get = self.client.get(self.sections_url)
        self.assertEqual(foreign_get.status_code, 404)
        foreign_post = self.client.post(
            self.watch_url,
            data={
                "csrf_token": self._csrf(),
                "scenario": "recommended",
                "selection": "ECON-351|30002",
            },
        )
        self.assertEqual(foreign_post.status_code, 404)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)
        self.assertEqual(self.storage.count_watched_sections(self.other.id), 0)

    def test_ranking_keeps_every_published_row_visible(self) -> None:
        from usc_alarm.rmp import ProfessorRating

        def cached_professor(name: str) -> ProfessorRating | None:
            if name != "Preferred Professor":
                return None
            return ProfessorRating(
                name=name,
                department="Economics",
                overall_rating=4.8,
                difficulty_rating=3.0,
                would_take_again_pct=90.0,
                total_ratings=17,
                profile_url="https://www.ratemyprofessors.com/professor/123",
                school="University of Southern California",
                legacy_id=123,
                cached=True,
                fetched_at=utc_now(),
            )

        self.app.rmp_client.cached_professor = cached_professor

        page = self.client.get(self.sections_url)

        self.assertEqual(page.status_code, 200)
        for section_id in (b"30001", b"30002", b"30003"):
            self.assertIn(section_id, page.data)
        # Full and cancelled sections move lower but stay visible.
        self.assertLess(page.data.index(b"30002"), page.data.index(b"30001"))
        self.assertIn(b"Cancelled", page.data)
        self.assertIn(b"30/30 filled", page.data)
        # Cached RMP ratings render automatically, with async-fill markers
        # for the instructors that were not cached yet.
        self.assertIn(b"RMP 4.8/5", page.data)
        self.assertIn(
            b"https://www.ratemyprofessors.com/professor/123",
            page.data,
        )
        self.assertIn(b'data-rmp-instructor="Neutral Professor"', page.data)

    def test_atomic_multi_course_add_and_idempotent_repeat(self) -> None:
        selections = ["ECON-351|30002", "MATH-125|40001"]

        added = self._post_watch(selections)

        self.assertEqual(added.status_code, 200)
        self.assertIn(b"Added 2 section watches", added.data)
        watches = self.storage.list_watches_for_user(self.user.id)
        self.assertEqual(
            {(watch.course_code, watch.section_id) for watch in watches},
            {("ECON-351", "30002"), ("MATH-125", "40001")},
        )
        self.assertTrue(all(watch.last_checked for watch in watches))

        repeated = self._post_watch(selections)
        self.assertIn(b"Every selected section was already being watched", repeated.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 2)

    def test_known_conflict_rolls_back_whole_batch(self) -> None:
        response = self._post_watch(
            ["ECON-351|30002", "MATH-125|40002"]
        )

        self.assertIn(b"conflicts with", response.data)
        self.assertIn(b"Monday from 10:30am to 11:00am", response.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_unknown_meeting_requires_explicit_acknowledgement(self) -> None:
        blocked = self._post_watch(["MATH-125|40003"])
        self.assertIn(b"structurally unknown", blocked.data)
        self.assertIn(b"Confirm the uncertainty", blocked.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

        accepted = self._post_watch(
            ["MATH-125|40003"], accept_unknown=True
        )
        self.assertIn(b"Added 1 section watch", accepted.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 1)

    def test_stale_tampered_and_inactive_inputs_never_write(self) -> None:
        tampered = self._post_watch(["BUAD-310|99999"])
        self.assertIn(b"not part of this plan term", tampered.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

        self.usc.active_terms = []
        inactive = self._post_watch(["ECON-351|30002"])
        self.assertIn(b"not currently publishing that term", inactive.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

        self.usc.active_terms = [
            TermInfo(TERM_CODE, "Fall", 2026, "active")
        ]
        with self.storage._connect() as connection:
            connection.execute(
                "UPDATE plan_scenarios SET stale_at = ? WHERE id = ?",
                (utc_now(), self.plan_id),
            )
        stale = self._post_watch(["ECON-351|30002"])
        self.assertIn(b"Rebuild this stale plan", stale.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

    def test_capacity_failure_rolls_back_every_selection(self) -> None:
        self.storage.set_user_section_limit(self.user.id, 1)

        response = self._post_watch(
            ["ECON-351|30002", "MATH-125|40001"]
        )

        self.assertIn(b"account can watch 1 sections", response.data)
        self.assertIn(b"this would add 2 more", response.data)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)
        self.assertEqual(self.storage.count_tracked_sections(), 0)


if __name__ == "__main__":
    unittest.main()
