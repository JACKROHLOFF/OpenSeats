"""One bad course must not slow the rest: stalls, vanished courses, outages,
and alerts that reach everyone quickly (from the Nov 2026 audit)."""

from __future__ import annotations

import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_usc_politeness import (  # noqa: E402
    ClientBase, Response, TERM, course_payload,
)

from usc_alarm import memory, poller as poller_module  # noqa: E402
from usc_alarm.notify import AlertDelivery, Notifier, NotifyResult  # noqa: E402
from usc_alarm.poller import (  # noqa: E402
    CONSECUTIVE_FAILURES_TO_STOP, FAILED_POLLS_BEFORE_BACKOFF, MIN_PAUSE_SECONDS, MISSING_CHECKS_TO_CONFIRM, MISSING_CONFIRM_SECONDS,
    MISSING_RECHECK_SECONDS, Poller,
)
from usc_alarm.rmp import RmpClient, RmpLookupError  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.usc_api import QUICK_TIMEOUT  # noqa: E402
from usc_alarm.web import create_app  # noqa: E402

GONE = Response(204, content=b"")


class Delivery:
    sent: list[tuple] = []
    fail: set[str] = set()
    barrier: threading.Barrier | None = None

    def __init__(self, storage):
        pass

    def watcher_has_channel(self, watcher):
        return bool(watcher.ntfy_topic)

    def _record(self, kind, watcher, what):
        if watcher.username in Delivery.fail:
            return NotifyResult(False, "ntfy down")
        Delivery.sent.append((kind, watcher.username, what))
        return NotifyResult(True, "ok")

    def notify_seat_open(self, watcher, section, term_code, reminder=False):
        if Delivery.barrier is not None:
            Delivery.barrier.wait(timeout=5)
        return self._record("open", watcher, section.section_id)

    def notify_no_longer_listed(self, watcher, course_code, ids, term_code):
        return self._record("gone", watcher, (course_code, *ids))


class Base(ClientBase):
    def setUp(self):
        import tempfile

        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.storage = Storage(Path(tmp.name) / "t.db")
        self.addCleanup(self.storage.close)
        self.alice = self.user("alice", is_admin=True)
        self.poller = self.new_poller()
        Delivery.sent, Delivery.fail, Delivery.barrier = [], set(), None

    def new_poller(self):
        return Poller(self.storage, self.client,
                      delivery_factory=lambda: Delivery(self.storage))

    def user(self, name, **kwargs):
        user = self.storage.create_user(name, "password123", **kwargs)
        self.storage.update_user_notify_settings(
            user.id, ntfy_topic=f"{name}-topic", alert_email="",
            reminder_interval_seconds=0,
        )
        return user

    def watch(self, code, *ids, registered=10, user=None):
        self.session.courses[code] = course_payload(
            code, *[(sid, registered, 10) for sid in ids])
        for sid in ids:
            self.storage.add_watch((user or self.alice).id, TERM, code, sid)

    def poll(self, times=1):
        self.session.requests.clear()
        for _ in range(times):
            self.poller.poll_once()
        return self.session.requests

    def age_missing(self, seconds):
        """Pretend everything missing has been missing this long."""
        at = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        with self.storage._connect() as conn:
            conn.execute("UPDATE missing_sections SET missing_since = ?", (at,))

    def average_wait(self):
        return sum(self.poller._poll_interval() for _ in range(500)) / 500

    def setting(self, seconds):
        self.storage.set_setting("poll_interval_seconds", str(seconds))


class TestStalls(Base):
    def test_a_stalled_course_is_retried_after_the_others(self):
        for code in ("AAA-100", "BBB-100", "CCC-100"):
            self.watch(code, "1")
        good = self.session.courses["AAA-100"]
        answers = iter([requests.ReadTimeout("stuck"), Response(payload=good)])
        self.session.courses["AAA-100"] = lambda: next(answers)
        self.assertEqual(self.poll(), ["AAA-100", "BBB-100", "CCC-100", "AAA-100"])
        self.assertEqual(self.storage.stats_since(1)["api_errors"], 0)
        self.assertEqual(self.storage.count_events(level="error"), 0)

    def test_first_try_is_short_and_second_is_patient(self):
        self.watch("AAA-100", "1")
        seen = []
        real = self.session.get

        def get(url, *, params=None, timeout=None):
            seen.append(timeout)
            return real(url, params=params, timeout=timeout)

        self.session.get = get
        self.session.courses["AAA-100"] = requests.ReadTimeout("stuck")
        self.poll()
        self.assertEqual(seen, [QUICK_TIMEOUT, self.client.timeout])

    def test_one_failing_course_never_slows_the_schedule(self):
        self.setting(15)
        self.watch("AAA-100", "1")
        self.watch("BBB-100", "1")
        self.session.courses["AAA-100"] = Response(502)
        self.poll(8)
        self.assertLess(self.average_wait(), 17)

    def test_a_failing_course_is_logged_once_not_every_poll(self):
        self.watch("AAA-100", "1")
        self.watch("BBB-100", "1")
        self.session.courses["AAA-100"] = Response(502)
        self.poll(2)
        self.assertEqual(self.storage.count_events(level="error"), 0)
        self.poll(18)
        self.assertEqual(self.storage.count_events(level="error"), 1)
        self.assertEqual(self.storage.stats_since(1)["api_errors"], 20)

    def test_outage_slows_down_step_by_step_and_recovers_at_once(self):
        self.setting(15)
        for i in range(5):
            self.watch(f"SUBJ-10{i}", "1")
        good = dict(self.session.courses)
        for code in good:
            self.session.courses[code] = Response(502)
        self.poll()
        self.assertEqual(len(self.session.requests), CONSECUTIVE_FAILURES_TO_STOP)
        self.poll(FAILED_POLLS_BEFORE_BACKOFF - 1)
        self.assertLess(self.average_wait(), 17)  # a few bad polls: no penalty
        self.poll()
        self.assertGreater(self.average_wait(), 18)
        self.poll(9)
        self.assertGreater(self.average_wait(), 38)
        self.assertEqual(
            self.storage.count_events(level="warning", category="poll"), 1)
        self.session.courses.update(good)
        self.poll()
        self.assertLess(self.average_wait(), 17)

    def test_alert_recheck_that_stalls_costs_one_short_try(self):
        self.watch("AAA-100", "1")
        self.poll()
        opened = Response(payload=course_payload("AAA-100", ("1", 9, 10)))
        answers = iter([opened, requests.ReadTimeout("stuck")])
        self.session.courses["AAA-100"] = lambda: next(answers)
        self.assertEqual(self.poll(), ["AAA-100", "AAA-100"])
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])


class TestSchedule(Base):
    def test_time_spent_polling_counts_toward_the_interval(self):
        self.setting(15)
        with patch.object(poller_module.random, "uniform", return_value=0.0):
            self.assertEqual(self.poller._poll_interval(), 15)
            self.assertEqual(self.poller._poll_interval(2.5), 12.5)
            self.assertEqual(self.poller._poll_interval(60), MIN_PAUSE_SECONDS)

    def test_rate_limit_cooldown_is_never_shortened(self):
        self.setting(15)
        self.watch("AAA-100", "1")
        self.session.courses["AAA-100"] = Response(429, headers={"Retry-After": "300"})
        self.poll()
        self.assertGreater(self.poller._poll_interval(60), 295)


class TestVanishedCourse(Base):
    """Nov 25, 2026: one watched course left the schedule and every course
    went from a check every 17 s to one every 42 s, for days."""

    def setUp(self):
        super().setUp()
        self.setting(15)
        self.watch("AAA-100", "1", "2")
        self.watch("BBB-100", "1")
        self.poll()
        self.session.courses["AAA-100"] = GONE

    def confirm(self):
        self.poll(MISSING_CHECKS_TO_CONFIRM)
        self.age_missing(MISSING_CONFIRM_SECONDS + 1)
        self.poll()

    def test_it_does_not_slow_the_others(self):
        self.poll(10)
        self.assertLess(self.average_wait(), 17)
        self.assertEqual(self.poller._error_backoff, 0)
        self.assertEqual(self.storage.stats_since(1)["api_errors"], 0)

    def test_it_is_logged_once(self):
        self.poll(10)
        events = self.storage.list_events(limit=50)
        self.assertEqual([e.message for e in events if e.category == "poll"],
                         ["AAA-100 (term 20271) is no longer listed by USC."])

    def test_a_reload_alerts_nobody(self):
        self.poll(5)
        self.session.courses["AAA-100"] = course_payload(
            "AAA-100", ("1", 10, 10), ("2", 10, 10))
        self.poll()
        self.assertEqual(Delivery.sent, [])
        self.assertEqual(self.storage.missing_sections(), {})

    def test_watchers_hear_once_with_every_section(self):
        bob = self.user("bobby")
        self.storage.add_watch(bob.id, TERM, "AAA-100", "2")
        self.confirm()
        self.poller = self.new_poller()  # a restart must not repeat it
        self.poll(5)
        self.assertEqual(sorted(Delivery.sent), [
            ("gone", "alice", ("AAA-100", "1", "2")),
            ("gone", "bobby", ("AAA-100", "2")),
        ])
        self.assertTrue(all(
            w.unlisted == (w.course_code == "AAA-100")
            for w in self.storage.list_watches_for_user(self.alice.id)))

    def test_failed_delivery_is_retried_for_that_person_only(self):
        bob = self.user("bobby")
        self.storage.add_watch(bob.id, TERM, "AAA-100", "2")
        Delivery.fail = {"bobby"}
        self.confirm()
        Delivery.fail = set()
        self.poller._missing_recheck_at.clear()
        self.poll()
        self.poller._missing_recheck_at.clear()
        self.poll()
        self.assertEqual([s[1] for s in Delivery.sent], ["alice", "bobby"])

    def test_paused_watch_is_not_told(self):
        for w in self.storage.list_watches_for_user(self.alice.id):
            self.storage.set_watch_paused(w.id, self.alice.id, True)
        self.confirm()
        self.assertEqual(Delivery.sent, [])

    def test_confirmed_missing_course_is_checked_less_often(self):
        self.confirm()
        self.assertEqual(self.poll(3), ["BBB-100"] * 3)
        self.poller._missing_recheck_at = {
            k: v - MISSING_RECHECK_SECONDS
            for k, v in self.poller._missing_recheck_at.items()}
        self.assertEqual(self.poll(), ["AAA-100", "BBB-100"])

    def test_new_section_watch_keeps_it_on_the_fast_schedule(self):
        self.storage.add_course_watch(
            self.alice.id, TERM, "AAA-100", current_section_ids=["1", "2"])
        self.confirm()
        self.assertEqual(self.poll(2), ["AAA-100", "BBB-100"] * 2)

    def test_back_with_a_seat_alerts_even_if_it_had_before(self):
        self.session.courses["AAA-100"] = course_payload(
            "AAA-100", ("1", 9, 10), ("2", 10, 10))
        self.poll()
        self.session.courses["AAA-100"] = GONE
        self.confirm()
        self.poller._missing_recheck_at.clear()
        self.session.courses["AAA-100"] = course_payload(
            "AAA-100", ("1", 9, 10), ("2", 10, 10))
        self.poll()
        self.assertEqual([s for s in Delivery.sent if s[0] == "open"],
                         [("open", "alice", "1")] * 2)
        self.assertFalse(any(
            w.unlisted for w in self.storage.list_watches_for_user(self.alice.id)))

    def test_long_gone_course_does_not_block_unposted_ones(self):
        """It used to look like a USC reload forever, so a new-section watch
        on a course not posted yet could never be confirmed."""
        self.confirm()
        self.storage.add_course_watch(self.alice.id, TERM, "ZZZ-999")
        for _ in range(4):
            self.poller._missing_recheck_at.clear()
            self.poll()
        self.assertTrue(self.storage.course_baselined(TERM, "ZZZ-999"))

    def test_one_section_dropped_from_a_listed_course(self):
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 10, 10))
        self.confirm()
        self.assertEqual(Delivery.sent, [("gone", "alice", ("AAA-100", "2"))])
        self.assertEqual(self.poll(), ["AAA-100", "BBB-100"])  # still every time

    def test_unwatching_forgets_it(self):
        self.confirm()
        self.storage.remove_watches_for_course(self.alice.id, TERM, "AAA-100")
        self.poll()
        self.assertEqual(self.storage.missing_sections(), {})
        self.assertEqual(self.poller._missing_recheck_at, {})


class TestAlerts(Base):
    def test_people_waiting_on_one_seat_are_told_side_by_side(self):
        names = ["alice", "bobby", "carol"]
        for name in names:
            user = self.alice if name == "alice" else self.user(name)
            self.watch("AAA-100", "1", user=user)
        self.poll()
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        Delivery.barrier = threading.Barrier(3)  # passes only if all overlap
        self.poll()
        self.assertEqual(sorted(s[1] for s in Delivery.sent), names)
        Delivery.barrier = None
        self.poll()
        self.assertEqual(len(Delivery.sent), 3)  # nobody told twice

    def deliver(self, results):
        """notify_seat_open with ntfy + email scripted as {channel: [ok, ...]}"""
        self.storage.set_smtp_config(host="h", port=1, user="u", from_addr="f",
                                     password="p")
        self.storage.set_user_alert_email(self.alice.id, "a@example.com")
        self.storage.mark_email_verified(self.alice.id)
        self.storage.add_watch(self.alice.id, TERM, "AAA-100", "1")
        ref = self.storage.sections_for_course(TERM, "AAA-100")[0].id
        watcher = self.storage.watchers_for_section(ref)[0]
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        section = self.client.get_sections(TERM, "AAA-100")[0]
        calls = []

        def play(name):
            def send(*args, **kwargs):
                calls.append(name)
                ok = results[name].pop(0)
                return NotifyResult(ok, "ok" if ok else "down")
            return send

        with patch.object(Notifier, "_publish", play("ntfy")), \
                patch("usc_alarm.notify.EmailNotifier._send", play("email")):
            result = AlertDelivery(self.storage).notify_seat_open(
                watcher, section, TERM)
        return result, calls

    def test_channel_that_failed_alone_gets_a_second_try(self):
        result, calls = self.deliver({"ntfy": [False, True], "email": [True]})
        self.assertTrue(result.success)
        self.assertEqual(result.problem, "")
        self.assertEqual(calls, ["ntfy", "email", "ntfy"])

    def test_lasting_failure_of_one_channel_is_reported(self):
        result, calls = self.deliver({"ntfy": [True], "email": [False, False]})
        self.assertTrue(result.success)
        self.assertEqual(result.problem, "email failed: down")
        self.assertEqual(calls, ["ntfy", "email", "email"])

    def test_total_failure_is_left_to_the_poller(self):
        result, calls = self.deliver({"ntfy": [False], "email": [False]})
        self.assertFalse(result.success)
        self.assertEqual(calls, ["ntfy", "email"])

    def test_first_push_is_as_loud_as_a_reminder_and_opens_registration(self):
        posted = []

        class Http:
            def post(self, url, *, data, headers, timeout):
                posted.append(headers)
                return Response()

        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        section = self.client.get_sections(TERM, "AAA-100")[0]
        push = Notifier("t", session=Http())
        push.notify_seat_open(section, TERM)
        push.notify_seat_open(section, TERM, reminder=True)
        push.notify_seat_open(section, TERM, priority=True)
        push.notify_no_longer_listed("AAA-100", ["1"], TERM)
        self.assertEqual([h["Priority"] for h in posted],
                         ["high", "high", "max", "default"])
        self.assertEqual(posted[0]["Click"], "https://webreg.usc.edu")
        self.assertNotIn("Click", posted[3])


class TestLighter(Base):
    def test_settings_are_remembered_but_writes_show_at_once(self):
        self.storage.get_setting("x")
        with patch.object(Storage, "_connect", side_effect=AssertionError):
            self.assertIsNone(self.storage.get_setting("x"))
        self.storage.set_setting("x", "1")
        self.assertEqual(self.storage.get_setting("x"), "1")
        self.assertEqual(self.storage.get_settings()["x"], "1")
        self.storage.get_settings()["x"] = "changed by a caller"
        self.assertEqual(self.storage.get_setting("x"), "1")

    def test_settings_changed_by_another_process_show_soon(self):
        other = Storage(self.storage.db_path)
        self.addCleanup(other.close)
        self.assertIsNone(self.storage.get_setting("x"))
        other.set_setting("x", "1")
        self.storage._settings_read_at -= 10
        self.assertEqual(self.storage.get_setting("x"), "1")

    def test_smtp_settings_show_at_once(self):
        self.assertFalse(self.storage.smtp_configured())
        self.storage.set_smtp_config(host="h", port=1, user="u", from_addr="f",
                                     password="p")
        self.assertTrue(self.storage.smtp_configured())

    def test_unknown_professor_is_asked_about_once(self):
        client = RmpClient(self.storage)
        with patch.object(client, "_fetch_teachers", return_value={}) as fetch:
            for _ in range(3):
                with self.assertRaises(RmpLookupError):
                    client.lookup_professor("Nobody Here")
        self.assertEqual(fetch.call_count, 1)

    def test_unreachable_ratings_site_is_not_remembered(self):
        client = RmpClient(self.storage)
        with patch.object(client, "_fetch_teachers",
                          side_effect=RmpLookupError("down")) as fetch:
            for _ in range(2):
                with self.assertRaises(RmpLookupError):
                    client.lookup_professor("Somebody Here")
        self.assertEqual(fetch.call_count, 2)

    def test_release_free_memory_is_safe_anywhere(self):
        memory.release_free_memory()
        with patch.object(memory.ctypes, "CDLL", side_effect=OSError):
            memory.release_free_memory()


class TestPages(Base):
    def setUp(self):
        super().setUp()
        self.app = create_app(self.storage, self.poller, self.client,
                              start_poller=False)
        self.web = self.app.test_client()
        with self.web.session_transaction() as sess:
            sess["user_id"] = self.alice.id

    def test_unlisted_section_is_not_shown_as_open(self):
        self.watch("AAA-100", "1", registered=9)
        self.poll()
        self.assertIn('<span class="badge open">Open</span>',
                      self.web.get("/").get_data(as_text=True))
        ref = self.storage.sections_for_course(TERM, "AAA-100")[0].id
        self.storage.note_sections_missing([ref])
        self.storage.mark_missing_alerted([ref])
        html = self.web.get("/").get_data(as_text=True)
        self.assertIn("Not listed</span>", html)
        self.assertNotIn('<span class="badge open">Open</span>', html)
        self.assertIn('id="open-count">0<', html)
        self.assertTrue(self.web.get("/api/status").json["watches"][0]["unlisted"])

    def test_health_says_when_the_last_check_was(self):
        self.assertIsNone(self.web.get("/healthz").json["seconds_since_check"])
        self.poll()
        self.assertLess(self.web.get("/healthz").json["seconds_since_check"], 5)

    def test_stylesheet_is_compressed_once(self):
        url = "/static/app.css"
        gz = {"Accept-Encoding": "gzip"}
        first = self.web.get(url, headers=gz)
        with patch("usc_alarm.web.gzip.compress", side_effect=AssertionError):
            second = self.web.get(url, headers=gz)
        self.assertEqual(first.data, second.data)
        self.assertEqual(second.headers["Content-Encoding"], "gzip")


if __name__ == "__main__":
    unittest.main()
