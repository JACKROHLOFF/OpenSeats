"""Traffic to classes.usc.edu (behind Cloudflare) stays polite: no retries
into a rate limit, a shared cooldown, request spacing, and no duplicate
fetches for page views or pre-alert re-checks."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.notify import NotifyResult  # noqa: E402
from usc_alarm.poller import CONSECUTIVE_FAILURES_TO_STOP, Poller  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.usc_api import (  # noqa: E402
    MAX_RETRIES,
    MIN_REQUEST_GAP_SECONDS,
    RATE_LIMIT_DEFAULT_SECONDS,
    RATE_LIMIT_MAX_SECONDS,
    SECTIONS_CACHE_ENTRIES,
    USCAPIError,
    USCClient,
    USCClientError,
    USCCourseNotFound,
    USCRateLimited,
    page_section,
    page_sections,
)

TERM = 20271


def course_payload(code: str, *sections: tuple[str, int, int]) -> dict:
    return {
        "fullCourseName": f"{code} Test",
        "sections": [
            {"sisSectionId": sid, "registeredSeats": reg, "totalSeats": total}
            for sid, reg, total in sections
        ],
    }


class Response:
    def __init__(self, status=200, payload=None, headers=None, content=b"{}"):
        self.status_code = status
        self.payload = payload
        self.headers = headers or {}
        self.content = content if payload is None else b"x"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


class ScriptedSession:
    """Answers by course code; records every request."""

    def __init__(self):
        self.headers: dict[str, str] = {}
        self.courses: dict[str, object] = {}
        self.terms = [{"termCode": TERM}]
        self.requests: list[str] = []

    def get(self, url, *, params=None, timeout=None):
        params = params or {}
        if url.endswith("/api/Terms/Active") or url.endswith("/api/Terms/All"):
            self.requests.append("terms")
            return Response(payload=self.terms)
        code = params.get("courseCode")
        self.requests.append(code)
        answer = self.courses.get(code, Response(204, content=b""))
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, Response):
            return answer
        return Response(payload=answer)


class ClientBase(unittest.TestCase):
    def setUp(self):
        self.session = ScriptedSession()
        self.client = USCClient(session=self.session)
        self.client.min_request_gap = 0  # spacing has its own test
        self.sleep = patch("usc_alarm.usc_api.time.sleep").start()
        self.addCleanup(patch.stopall)


class TestRateLimits(ClientBase):
    def test_429_is_not_retried_and_honors_retry_after(self):
        self.session.courses["ECON-203"] = Response(429, headers={"Retry-After": "300"})
        with self.assertRaises(USCRateLimited) as raised:
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(self.session.requests, ["ECON-203"])
        self.assertGreaterEqual(raised.exception.retry_after, 300)
        self.assertGreater(self.client.cooldown_remaining(), 290)

    def test_cooldown_blocks_every_caller_without_sending(self):
        self.session.courses["ECON-203"] = Response(403)
        with self.assertRaises(USCRateLimited):
            self.client.get_sections(TERM, "ECON-203")
        for _ in range(5):
            with self.assertRaises(USCRateLimited):
                self.client.get_sections(TERM, "MATH-125")
        with self.assertRaises(USCRateLimited):
            self.client.get_active_terms()
        self.assertEqual(self.session.requests, ["ECON-203"])

    def test_repeated_blocks_back_off_exponentially_to_a_cap(self):
        self.session.courses["ECON-203"] = Response(429)
        delays = []
        for _ in range(8):
            self.client._blocked_until = 0  # cooldown elapsed
            with self.assertRaises(USCRateLimited) as raised:
                self.client.get_sections(TERM, "ECON-203")
            delays.append(raised.exception.retry_after)
        self.assertEqual(delays[0], RATE_LIMIT_DEFAULT_SECONDS)
        self.assertEqual(delays[1], RATE_LIMIT_DEFAULT_SECONDS * 2)
        self.assertEqual(delays[-1], RATE_LIMIT_MAX_SECONDS)
        # A normal answer resets the ladder.
        self.client._blocked_until = 0
        self.session.courses["ECON-203"] = course_payload("ECON-203", ("1", 0, 10))
        self.client.get_sections(TERM, "ECON-203")
        self.session.courses["ECON-203"] = Response(429)
        with self.assertRaises(USCRateLimited) as raised:
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(raised.exception.retry_after, RATE_LIMIT_DEFAULT_SECONDS)

    def test_503_with_retry_after_is_a_rate_limit(self):
        self.session.courses["ECON-203"] = Response(503, headers={"Retry-After": "60"})
        with self.assertRaises(USCRateLimited):
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(len(self.session.requests), 1)

    def test_plain_503_and_timeouts_get_limited_retries(self):
        self.session.courses["ECON-203"] = Response(503)
        with self.assertRaises(USCAPIError) as raised:
            self.client.get_sections(TERM, "ECON-203")
        self.assertNotIsInstance(raised.exception, USCRateLimited)
        self.assertEqual(len(self.session.requests), MAX_RETRIES)
        self.session.requests.clear()
        self.session.courses["ECON-203"] = requests.Timeout("slow")
        with self.assertRaises(USCAPIError):
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(len(self.session.requests), MAX_RETRIES)

    def test_other_client_errors_are_not_retried(self):
        self.session.courses["ECON-203"] = Response(400)
        with self.assertRaises(USCClientError):
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(len(self.session.requests), 1)
        self.assertEqual(self.client.cooldown_remaining(), 0)

    def test_http_date_retry_after(self):
        self.session.courses["ECON-203"] = Response(
            429, headers={"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"}
        )
        with self.assertRaises(USCRateLimited) as raised:
            self.client.get_sections(TERM, "ECON-203")
        self.assertEqual(raised.exception.retry_after, RATE_LIMIT_MAX_SECONDS)


class TestSpacingAndCaching(ClientBase):
    def test_requests_are_spaced(self):
        clock = [1000.0]
        starts: list[float] = []
        self.sleep.side_effect = lambda s: clock.__setitem__(0, clock[0] + s)
        patch("usc_alarm.usc_api.time.monotonic", lambda: clock[0]).start()
        real_get = self.session.get

        def get(*args, **kwargs):
            starts.append(clock[0])
            clock[0] += 0.05  # each request takes 50 ms
            return real_get(*args, **kwargs)

        self.session.get = get
        self.client.min_request_gap = MIN_REQUEST_GAP_SECONDS
        self.session.courses["ABC-101"] = course_payload("ABC-101")
        for _ in range(4):
            self.client.get_sections(TERM, "ABC-101")
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertEqual(len(gaps), 3)
        for gap in gaps:
            self.assertAlmostEqual(gap, MIN_REQUEST_GAP_SECONDS)

    def test_terms_are_fetched_once_for_many_pages(self):
        for _ in range(10):
            self.assertEqual(self.client.get_active_terms()[0].term_code, TERM)
        self.assertEqual(self.session.requests.count("terms"), 1)

    def test_page_views_reuse_recent_listing_but_poller_never_does(self):
        self.session.courses["ECON-203"] = course_payload("ECON-203", ("1", 0, 10))
        self.client.get_sections(TERM, "ECON-203")  # the poller's fetch
        page_sections(self.client, TERM, "econ 203")  # lookup page
        page_section(self.client, TERM, "ECON-203", "1")  # watch button
        self.assertEqual(self.session.requests, ["ECON-203"])
        self.client.get_sections(TERM, "ECON-203")  # next poll: always fresh
        self.assertEqual(self.session.requests, ["ECON-203", "ECON-203"])

    def test_page_cache_expires(self):
        self.session.courses["ECON-203"] = course_payload("ECON-203", ("1", 0, 10))
        page_sections(self.client, TERM, "ECON-203", max_age=20)
        page_sections(self.client, TERM, "ECON-203", max_age=0)
        self.assertEqual(len(self.session.requests), 2)

    def test_unposted_course_is_cached_for_pages(self):
        with self.assertRaises(USCCourseNotFound):
            page_sections(self.client, TERM, "CSCI-999")
        with self.assertRaises(USCCourseNotFound):
            page_sections(self.client, TERM, "CSCI-999")
        self.assertEqual(self.session.requests, ["CSCI-999"])

    def test_cache_is_bounded(self):
        for i in range(SECTIONS_CACHE_ENTRIES + 50):
            code = f"SUBJ-{100 + i}"
            self.session.courses[code] = course_payload(code)
            self.client.get_sections(TERM, code)
        self.assertEqual(len(self.client._sections_cache), SECTIONS_CACHE_ENTRIES)

    def test_cached_lists_are_copies(self):
        self.session.courses["ABC-101"] = course_payload("ABC-101", ("1", 0, 10))
        first = page_sections(self.client, TERM, "ABC-101")
        first.clear()
        self.assertEqual(len(page_sections(self.client, TERM, "ABC-101")), 1)


class Delivery:
    sent: list = []

    def __init__(self, storage):
        pass

    def watcher_has_channel(self, w):
        return True

    def notify_seat_open(self, watcher, section, term_code, reminder=False):
        Delivery.sent.append(section.section_id)
        return NotifyResult(True, "ok")


class TestPollerTraffic(ClientBase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.storage.close)
        self.user = self.storage.create_user("alice", "password123", is_admin=True)
        self.storage.update_user_notify_settings(
            self.user.id, ntfy_topic="t", alert_email="",
            reminder_interval_seconds=0,
        )
        self.poller = Poller(
            self.storage, self.client, delivery_factory=lambda: Delivery(self.storage)
        )
        Delivery.sent = []

    def watch(self, code, *section_ids, registered=10):
        self.session.courses[code] = course_payload(
            code, *[(sid, registered, 10) for sid in section_ids]
        )
        for sid in section_ids:
            self.storage.add_watch(self.user.id, TERM, code, sid)

    def test_one_recheck_fetch_serves_every_section_in_a_course(self):
        self.watch("ECON-203", "1", "2", "3", "4", "5")
        self.poller.poll_once()  # first check: all full
        self.session.requests.clear()
        self.session.courses["ECON-203"] = course_payload(
            "ECON-203", *[(str(i), 5, 10) for i in range(1, 6)]
        )
        self.poller.poll_once()
        self.assertEqual(sorted(Delivery.sent), ["1", "2", "3", "4", "5"])
        # One poll fetch + one shared re-check, not one re-check per section.
        self.assertEqual(self.session.requests, ["ECON-203", "ECON-203"])

    def test_rate_limit_stops_the_poll_and_next_poll_resumes_there(self):
        for code in ("AAA-100", "BBB-100", "CCC-100", "DDD-100"):
            self.watch(code, "1")
        self.session.courses["BBB-100"] = Response(429, headers={"Retry-After": "90"})
        self.poller.poll_once()
        self.assertEqual(self.session.requests, ["AAA-100", "BBB-100"])
        self.assertGreaterEqual(self.poller._poll_interval(), 90)

        # Cooldown over, USC fine again: start with the course that was refused.
        self.client._blocked_until = 0
        self.session.courses["BBB-100"] = course_payload("BBB-100", ("1", 10, 10))
        self.session.requests.clear()
        self.poller.poll_once()
        self.assertEqual(
            self.session.requests, ["BBB-100", "CCC-100", "DDD-100", "AAA-100"]
        )

    def test_outage_stops_after_consecutive_failures(self):
        codes = [f"SUBJ-{100 + i}" for i in range(10)]
        for code in codes:
            self.watch(code, "1")
        for code in codes:
            self.session.courses[code] = Response(502)
        self.poller.poll_once()
        self.assertEqual(
            len(self.session.requests), CONSECUTIVE_FAILURES_TO_STOP * MAX_RETRIES
        )

    def test_one_flaky_course_does_not_stop_the_poll(self):
        codes = ["AAA-100", "BBB-100", "CCC-100", "DDD-100"]
        for code in codes:
            self.watch(code, "1")
        self.session.courses["BBB-100"] = Response(502)
        self.poller.poll_once()
        self.assertEqual(
            [r for r in dict.fromkeys(self.session.requests)], codes
        )

    def test_quiet_poll_sends_one_request_per_course(self):
        for code in ("AAA-100", "BBB-100", "CCC-100"):
            self.watch(code, "1", "2", "3")
        self.storage.add_course_watch(
            self.user.id, TERM, "AAA-100", current_section_ids=["1", "2", "3"]
        )
        self.poller.poll_once()
        self.session.requests.clear()
        self.poller.poll_once()
        self.assertEqual(self.session.requests, ["AAA-100", "BBB-100", "CCC-100"])


if __name__ == "__main__":
    unittest.main()
