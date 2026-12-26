"""Focused tests for endpoint-aware USC API absence handling."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import requests

from usc_alarm.usc_api import (
    MAX_RETRIES,
    USCAPIError,
    USCClient,
    USCCourseNotFound,
    USCRateLimited,
)


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        content: bytes,
        *,
        payload=None,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.payload = payload
        self.json_error = json_error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.headers: dict[str, str] = {}
        self.response = response
        self.calls = 0

    def get(self, _url, *, params=None, timeout=None):
        self.calls += 1
        return self.response


class USCClientAbsenceTest(unittest.TestCase):
    def test_course_404_204_and_empty_success_are_definitive_without_retry(self):
        cases = [
            FakeResponse(404, b"not found"),
            FakeResponse(204, b""),
            FakeResponse(200, b""),
        ]
        for response in cases:
            with self.subTest(status=response.status_code):
                session = FakeSession(response)
                client = USCClient(session=session)

                with self.assertRaises(USCCourseNotFound):
                    client.get_course(20263, "ECON 351")

                self.assertEqual(session.calls, 1)

    def test_malformed_json_remains_an_unknown_api_failure(self):
        response = FakeResponse(
            200,
            b"not-json",
            json_error=requests.exceptions.JSONDecodeError(
                "invalid JSON", "not-json", 0
            ),
        )
        session = FakeSession(response)
        client = USCClient(session=session)

        with patch("usc_alarm.usc_api.time.sleep"):
            with self.assertRaises(USCAPIError) as raised:
                client.get_course(20263, "ECON 351")

        self.assertNotIsInstance(raised.exception, USCCourseNotFound)
        self.assertEqual(session.calls, MAX_RETRIES)

    def test_a_stuck_request_gives_up_quickly(self):
        # Audit, Nov 2026: 20 s timeouts x 3 tries held polls for up to 85 s;
        # 10 s x 2 still held about 4 polls an hour past 10 s.
        class StuckSession:
            def __init__(self):
                self.timeouts = []
                self.headers = {}

            def get(self, url, params=None, timeout=None):
                self.timeouts.append(timeout)
                raise requests.exceptions.ReadTimeout("stuck")

        session = StuckSession()
        client = USCClient(session=session)
        client.min_request_gap = 0
        sleeps = []
        with patch("usc_alarm.usc_api.time.sleep", sleeps.append):
            with self.assertRaises(USCAPIError):
                client.get_course(20263, "ECON 351")
        self.assertEqual(len(session.timeouts), 2)
        connect, read = session.timeouts[0]
        worst = sum(read for _, read in session.timeouts) + sum(sleeps)
        self.assertLessEqual(connect, 5)
        self.assertLessEqual(worst, 11)

    def test_other_empty_http_errors_are_not_course_absence(self):
        # 403 is Cloudflare refusing us: not absence, and never retried.
        session = FakeSession(FakeResponse(403, b""))
        client = USCClient(session=session)

        with patch("usc_alarm.usc_api.time.sleep"):
            with self.assertRaises(USCAPIError) as raised:
                client.get_course(20263, "ECON 351")

        self.assertNotIsInstance(raised.exception, USCCourseNotFound)
        self.assertIsInstance(raised.exception, USCRateLimited)
        self.assertEqual(session.calls, 1)

    def test_generic_terms_endpoint_keeps_empty_response_behavior(self):
        session = FakeSession(FakeResponse(204, b""))
        client = USCClient(session=session)

        self.assertEqual(client.get_all_terms(), [])
        self.assertEqual(session.calls, 1)


if __name__ == "__main__":
    unittest.main()
