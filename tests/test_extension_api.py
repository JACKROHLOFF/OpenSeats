"""Authenticated JSON API used by the CoursePilot browser extension."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usc_alarm.storage import Storage
from usc_alarm.usc_api import SectionInfo, USCAPIError
from usc_alarm.web import create_app


def section(section_id: str = "26028") -> SectionInfo:
    return SectionInfo(
        section_id=section_id,
        course_code="ECON-203",
        course_name="Microeconomics",
        registered_seats=24,
        total_seats=26,
        is_cancelled=False,
        is_full=False,
        link_code="A",
        section_type="Lecture",
        schedule_text="MW 10:00am–11:50am",
        units="4.0",
        instructors=["Test Instructor"],
        has_d_clearance=True,
    )


class FakeUSCClient:
    def __init__(self) -> None:
        self.current = section()
        self.fail = False

    def get_section(self, term_code, course_code, section_id):
        if self.fail:
            raise USCAPIError("temporary outage")
        if (
            term_code == 20263
            and course_code == "ECON-203"
            and section_id == self.current.section_id
        ):
            return self.current
        return None

    def get_active_terms(self):
        return []


class ExtensionAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tempdir.name) / "extension-api.db")
        self.user = self.storage.create_user("alice", "password123")
        self.usc = FakeUSCClient()
        self.app = create_app(
            storage=self.storage,
            usc_client=self.usc,
            start_poller=False,
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def connect(self, user_id: int | None = None) -> str:
        token = "extension-csrf-token"
        with self.client.session_transaction() as session_data:
            session_data.clear()
            session_data["user_id"] = user_id or self.user.id
            session_data["csrf_token"] = token
        return token

    def post_watch(self, token: str, **overrides):
        payload = {
            "term_code": "20263",
            "course_code": "ECON 203",
            "section_id": "26028",
            **overrides,
        }
        return self.client.post(
            "/api/extension/watches",
            json=payload,
            headers={"X-CSRF-Token": token},
        )

    def test_session_requires_a_website_login(self) -> None:
        response = self.client.get("/api/extension/session")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json["connected"], False)
        self.assertIn("/login", response.json["login_url"])
        self.assertEqual(response.headers["Cache-Control"], "no-store, private")
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_session_returns_connection_and_csrf_state(self) -> None:
        token = self.connect()
        response = self.client.get("/api/extension/session")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["connected"], True)
        self.assertEqual(response.json["csrf_token"], token)
        self.assertEqual(response.json["user"]["username"], "alice")
        self.assertEqual(response.json["api_version"], 1)
        self.assertEqual(response.json["watch_count"], 0)
        self.assertEqual(response.json["features"]["d_clearance_alerts"], True)

    def test_watch_requires_matching_session_csrf(self) -> None:
        self.connect()
        response = self.post_watch("wrong-token")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "invalid_csrf")
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

    def test_watch_requires_authentication_before_csrf(self) -> None:
        response = self.post_watch("unused")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json["error"], "authentication_required")

    def test_adds_watch_with_optional_priority_and_d_clearance_alert(self) -> None:
        token = self.connect()
        response = self.post_watch(
            token,
            priority=True,
            alert_on_d_clearance_removal=True,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["ok"], True)
        self.assertEqual(response.json["watch"]["course_code"], "ECON-203")
        self.assertEqual(response.json["watch"]["registered_seats"], 24)

        watch = self.storage.list_watches_for_user(self.user.id)[0]
        self.assertEqual(watch.section_id, "26028")
        self.assertTrue(watch.priority)
        self.assertTrue(watch.alert_on_d_clearance_removal)

        status = self.client.get("/api/extension/session")
        self.assertEqual(status.json["watch_count"], 1)
        self.assertEqual(status.json["open_count"], 1)

    def test_duplicate_request_is_idempotent(self) -> None:
        token = self.connect()
        first = self.post_watch(token)
        second = self.post_watch(token)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json["already_watching"], True)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 1)

    def test_invalid_and_missing_sections_return_json_errors(self) -> None:
        token = self.connect()
        invalid = self.post_watch(token, course_code="not-a-course")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json["error"], "invalid_course")

        missing = self.post_watch(token, section_id="99999")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json["error"], "section_not_found")

    def test_usc_outage_is_reported_without_creating_a_watch(self) -> None:
        token = self.connect()
        self.usc.fail = True
        response = self.post_watch(token)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json["error"], "usc_unavailable")
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

    def test_watch_lists_remain_user_scoped(self) -> None:
        token = self.connect()
        self.post_watch(token)
        bob = self.storage.create_user("bob", "password123")
        self.connect(bob.id)
        response = self.client.get("/api/extension/session")
        self.assertEqual(response.json["watch_count"], 0)

    def post_remove(self, token: str, **overrides):
        payload = {
            "term_code": "20263",
            "section_id": "26028",
            **overrides,
        }
        return self.client.post(
            "/api/extension/watches/remove",
            json=payload,
            headers={"X-CSRF-Token": token},
        )

    def test_list_requires_a_website_login(self) -> None:
        response = self.client.get("/api/extension/watches")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json["error"], "authentication_required")

    def test_list_returns_watches_scoped_to_term_and_user(self) -> None:
        token = self.connect()
        self.post_watch(token)

        everything = self.client.get("/api/extension/watches")
        self.assertEqual(everything.status_code, 200)
        self.assertEqual(len(everything.json["watches"]), 1)
        entry = everything.json["watches"][0]
        self.assertEqual(entry["term_code"], "20263")
        self.assertEqual(entry["course_code"], "ECON-203")
        self.assertEqual(entry["section_id"], "26028")
        self.assertEqual(everything.headers["Cache-Control"], "no-store, private")

        same_term = self.client.get("/api/extension/watches?term_code=20263")
        self.assertEqual(len(same_term.json["watches"]), 1)
        other_term = self.client.get("/api/extension/watches?term_code=20271")
        self.assertEqual(other_term.json["watches"], [])

        invalid = self.client.get("/api/extension/watches?term_code=fall")
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.json["error"], "invalid_term")

        bob = self.storage.create_user("bob", "password123")
        self.connect(bob.id)
        bobs = self.client.get("/api/extension/watches")
        self.assertEqual(bobs.json["watches"], [])

    def test_remove_requires_authentication_before_csrf(self) -> None:
        response = self.post_remove("unused")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json["error"], "authentication_required")

    def test_remove_requires_matching_session_csrf(self) -> None:
        token = self.connect()
        self.post_watch(token)
        response = self.post_remove("wrong-token")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "invalid_csrf")
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 1)

    def test_remove_deletes_the_watch_and_is_idempotent(self) -> None:
        token = self.connect()
        self.post_watch(token)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 1)

        removed = self.post_remove(token)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json["removed"], True)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 0)

        again = self.post_remove(token)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json["ok"], True)
        self.assertEqual(again.json["removed"], False)

    def test_remove_cannot_touch_another_users_watch(self) -> None:
        token = self.connect()
        self.post_watch(token)

        bob = self.storage.create_user("bob", "password123")
        bob_token = self.connect(bob.id)
        response = self.post_remove(bob_token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["removed"], False)
        self.assertEqual(self.storage.count_watched_sections(self.user.id), 1)

    def test_remove_validates_identifiers(self) -> None:
        token = self.connect()
        bad_term = self.post_remove(token, term_code="fall")
        self.assertEqual(bad_term.status_code, 400)
        self.assertEqual(bad_term.json["error"], "invalid_term")

        bad_section = self.post_remove(token, section_id="12")
        self.assertEqual(bad_section.status_code, 400)
        self.assertEqual(bad_section.json["error"], "invalid_section")


if __name__ == "__main__":
    unittest.main()
