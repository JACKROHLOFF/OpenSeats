"""Private Rate My Professors GraphQL client and SQLite cache."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from usc_alarm.rmp import (
    RmpClient,
    RmpLookupError,
    normalize_rmp_name,
)
from usc_alarm.storage import Storage


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def json(self) -> dict:
        return self._payload


class RmpClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tempdir.name) / "rmp.db")
        self.session = MagicMock()
        self.client = RmpClient(self.storage, session=self.session, cache_days=14)
        # Bypass live throttle sleeps in unit tests.
        self.client._throttle = lambda: None  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_normalize_strips_titles(self) -> None:
        self.assertEqual(normalize_rmp_name("Dr. Lee Example"), "lee example")

    def test_lookup_fetches_and_caches(self) -> None:
        self.session.post.return_value = FakeResponse(
            {
                "data": {
                    "newSearch": {
                        "teachers": {
                            "edges": [
                                {
                                    "node": {
                                        "legacyId": 12345,
                                        "firstName": "Lee",
                                        "lastName": "Example",
                                        "avgRating": 4.2,
                                        "numRatings": 18,
                                        "avgDifficulty": 3.1,
                                        "wouldTakeAgainPercent": 80.0,
                                        "department": "Computer Science",
                                        "school": {
                                            "name": "University of Southern California",
                                        },
                                    }
                                }
                            ]
                        }
                    }
                }
            }
        )
        first = self.client.lookup_professor("Lee Example")
        self.assertEqual(first.name, "Lee Example")
        self.assertEqual(first.overall_rating, 4.2)
        self.assertEqual(first.legacy_id, 12345)
        self.assertFalse(first.cached)
        self.assertIn("professor/12345", first.profile_url)
        self.assertEqual(self.session.post.call_count, 1)

        payload = first.to_json()
        self.assertEqual(payload["professor"]["overall_rating"], 4.2)
        self.assertEqual(payload["professor"]["total_ratings"], 18)

        second = self.client.lookup_professor("Lee Example")
        self.assertTrue(second.cached)
        self.assertEqual(second.overall_rating, 4.2)
        self.assertEqual(self.session.post.call_count, 1)

    def test_rejects_weak_name_matches(self) -> None:
        self.session.post.return_value = FakeResponse(
            {
                "data": {
                    "newSearch": {
                        "teachers": {
                            "edges": [
                                {
                                    "node": {
                                        "legacyId": 99,
                                        "firstName": "Totally",
                                        "lastName": "Unrelated",
                                        "avgRating": 5.0,
                                        "numRatings": 200,
                                        "department": "Math",
                                        "school": {"name": "University of Southern California"},
                                    }
                                }
                            ]
                        }
                    }
                }
            }
        )
        with self.assertRaises(RmpLookupError):
            self.client.lookup_professor("Lee Example")

    def test_empty_results_raise(self) -> None:
        self.session.post.return_value = FakeResponse(
            {"data": {"newSearch": {"teachers": {"edges": []}}}}
        )
        with self.assertRaises(RmpLookupError):
            self.client.lookup_professor("Nobody Here")


class RmpInstructorRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tempdir.name) / "rmp-web.db")
        self.user = self.storage.create_user("alice", "password123")
        from usc_alarm.web import create_app

        self.app = create_app(storage=self.storage, start_poller=False)
        self.app.config.update(TESTING=True)
        # Replace the live client with a stub.
        self.fake = MagicMock()
        self.app.rmp_client = self.fake
        self.client = self.app.test_client()
        with self.client.session_transaction() as session_data:
            session_data["user_id"] = self.user.id
            session_data["csrf_token"] = "token"

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _rating(self) -> "ProfessorRating":
        from usc_alarm.rmp import ProfessorRating

        return ProfessorRating(
            name="Lee Example",
            department="Computer Science",
            overall_rating=4.2,
            difficulty_rating=3.0,
            would_take_again_pct=75.0,
            total_ratings=12,
            profile_url="https://www.ratemyprofessors.com/professor/12345",
            school="University of Southern California",
            legacy_id=12345,
            cached=False,
            fetched_at="2026-07-23T00:00:00+00:00",
        )

    def test_instructor_api_returns_structured_payload(self) -> None:
        self.fake.lookup_professor.return_value = self._rating()
        response = self.client.get("/api/rmp/instructor?name=Lee%20Example")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["professor"]["name"], "Lee Example")
        self.assertEqual(payload["professor"]["overall_rating"], 4.2)
        self.assertEqual(
            payload["professor"]["profile_url"],
            "https://www.ratemyprofessors.com/professor/12345",
        )
        self.fake.lookup_professor.assert_called_once_with("Lee Example")

    def test_instructor_api_rejects_blank_and_no_match(self) -> None:
        response = self.client.get("/api/rmp/instructor?name=")
        self.assertEqual(response.status_code, 400)

        self.fake.lookup_professor.side_effect = RmpLookupError("no match")
        response = self.client.get("/api/rmp/instructor?name=Nobody%20Here")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.get_json()["ok"])

    def test_instructor_api_requires_login(self) -> None:
        with self.client.session_transaction() as session_data:
            session_data.clear()
        response = self.client.get(
            "/api/rmp/instructor?name=Lee%20Example",
            follow_redirects=False,
        )
        self.assertIn(response.status_code, (302, 401))
        self.fake.lookup_professor.assert_not_called()

    def test_old_instructor_preferences_page_is_gone(self) -> None:
        self.assertEqual(self.client.get("/plan/instructors").status_code, 404)


if __name__ == "__main__":
    unittest.main()
