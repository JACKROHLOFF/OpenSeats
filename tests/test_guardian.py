"""When alerts break, they break for as little and as few as possible, and
somebody is told."""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_poll_resilience import Base, Delivery  # noqa: E402
from test_usc_politeness import Response, TERM, course_payload  # noqa: E402

from usc_alarm.guardian import (  # noqa: E402
    BLIND_SECONDS, DAY_SECONDS, STUCK_SECONDS, Guardian,
)
from usc_alarm.notify import AlertDelivery, EmailNotifier, NotifyResult  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.web import create_app  # noqa: E402


def payload(*rows):
    return {"fullCourseName": "X", "sections": [
        {"sisSectionId": sid, "registeredSeats": reg, "totalSeats": 10, **extra}
        for sid, reg, extra in rows]}


class TestOneBadCourse(Base):
    """A reply nobody planned for used to end the poll, and every course after
    it in the list went unchecked for as long as it lasted."""

    def setUp(self):
        super().setUp()
        for code in ("AAA-100", "BBB-100"):
            self.watch(code, "1")
        self.poll(2)
        self.session.courses["BBB-100"] = course_payload("BBB-100", ("1", 9, 10))

    def test_any_malformed_reply_stays_that_courses_problem(self):
        for bad in (
            {"sections": "none"}, {"sections": [None]}, {"sections": 5}, [1], "x",
            payload(("1", "TBA", {})), {"sections": [{"sisSectionId": {}}, 3]},
        ):
            with self.subTest(bad=bad):
                Delivery.sent = []
                self.storage.clear_notified_for_section(
                    self.storage.sections_for_course(TERM, "BBB-100")[0].id)
                self.session.courses["AAA-100"] = Response(payload=bad)
                self.poll()
                self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_malformed_extras_do_not_cost_the_seat_alert(self):
        self.session.courses["AAA-100"] = Response(payload=payload(("1", 9, {
            "units": [4], "instructors": "A B", "schedule": [7, {"days": 3}]})))
        self.poll()
        self.assertEqual(len(Delivery.sent), 2)

    def test_one_garbled_section_is_not_dropped_and_not_hidden(self):
        self.watch("AAA-100", "2")
        self.session.courses["AAA-100"] = course_payload(
            "AAA-100", ("1", 10, 10), ("2", 10, 10))
        self.poll(2)
        Delivery.sent = []
        self.session.courses["AAA-100"] = Response(payload=payload(
            ("1", "TBA", {}), ("2", 9, {})))
        self.poll(2)
        self.assertEqual(Delivery.sent, [("open", "alice", "2")])
        self.assertEqual(self.storage.missing_sections(), {})
        self.assertEqual(self.poller.courses_unanswered(0), ["AAA-100 (term 20271)"])
        self.session.courses["AAA-100"] = course_payload(
            "AAA-100", ("1", 10, 10), ("2", 9, 10))
        self.poll()
        self.assertEqual(self.poller.courses_unanswered(0), [])

    def test_processing_error_is_contained_and_retried(self):
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        real = self.poller._process_course

        def broken(key, *args):
            if key[1] == "AAA-100":
                raise sqlite3.OperationalError("database is locked")
            return real(key, *args)

        with patch.object(self.poller, "_process_course", broken):
            self.poll()
        self.assertEqual(len(Delivery.sent), 1)
        self.poll()
        self.assertEqual(len(Delivery.sent), 2)

    def test_unwritable_event_log_costs_no_alert(self):
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        with patch.object(Storage, "log_event",
                          side_effect=sqlite3.OperationalError("full")):
            self.poll(2)
        self.assertEqual(len(Delivery.sent), 2)

    def test_unreadable_watch_list_falls_back_to_the_last_one(self):
        with patch.object(Storage, "data_version",
                          side_effect=sqlite3.OperationalError("busy")):
            self.poll()
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])


class TestThread(Base):
    def test_loop_survives_an_unreadable_setting(self):
        done = threading.Event()
        waits = []

        class Stop(threading.Event):
            def wait(self, timeout=None):
                waits.append(timeout)
                if len(waits) == 3:
                    done.set()
                    self.set()
                return self.is_set()

        with patch.object(self.poller, "_poll_interval",
                          side_effect=sqlite3.OperationalError("busy")):
            self.poller._run_loop(Stop())
        self.assertEqual(len(waits), 3)

    def test_stop_then_start_never_leaves_two_running(self):
        """An old thread stuck in a slow request used to come back to life."""
        self.watch("AAA-100", "1")
        release, entered = threading.Event(), threading.Event()
        real = self.poller._fetch

        def slow(key, *, quick):
            entered.set()
            release.wait(10)
            return real(key, quick=quick)

        with patch.object(self.poller, "_fetch", slow), \
                patch.object(threading.Thread, "join"):
            self.poller.start()
            old = self.poller._thread
            entered.wait(5)
            self.poller.stop()
            self.assertTrue(old.is_alive())
            self.poller.start()
            release.set()
            patch.stopall()  # real sleep again
            for _ in range(100):
                if not old.is_alive():
                    break
                time.sleep(0.05)
        self.assertFalse(old.is_alive())
        self.assertTrue(self.poller.running)
        self.poller.stop()


class GuardianBase(Base):
    def setUp(self):
        super().setUp()
        with self.storage._connect() as conn:
            conn.execute("UPDATE users SET is_root_admin = 1 WHERE id = ?",
                         (self.alice.id,))
        self.told: list[str] = []
        self.reachable = True
        self.restarts = 0
        test = self

        class Owner:
            def notify_owner(self, title, body):
                if test.reachable:
                    test.told.append(title)
                return NotifyResult(test.reachable, "")

        def restart():
            self.restarts += 1

        self.guardian = Guardian(self.storage, self.poller, lambda: True,
                                 restart, delivery_factory=Owner)
        self.guardian._email_check_at = self.guardian._backup_at = float("inf")
        self.running = patch.object(type(self.poller), "running", True)
        self.running.start()
        self.poller._expected_by = time.monotonic() + 60

    def tick(self, times=1):
        for _ in range(times):
            self.guardian.tick()


class TestGuardian(GuardianBase):
    def test_all_well_is_silent(self):
        self.watch("AAA-100", "1")
        self.poll(3)
        self.tick(5)
        self.assertEqual((self.told, self.restarts), ([], 0))
        self.assertTrue(self.guardian.healthy())

    def test_dead_thread_is_started_again(self):
        self.running.stop()
        with patch.object(self.poller, "start") as start:
            self.assertFalse(self.guardian.healthy())
            self.tick()
            start.assert_called_once()

    def test_stuck_thread_restarts_the_app_once(self):
        self.poller._expected_by = time.monotonic() - STUCK_SECONDS + 5
        self.tick()
        self.assertEqual(self.restarts, 0)
        self.poller._expected_by = time.monotonic() - STUCK_SECONDS - 1
        self.assertFalse(self.guardian.healthy())
        self.tick(3)
        self.assertEqual(self.restarts, 1)

    def test_a_long_rate_limit_is_not_stuck(self):
        self.poller._expected_by = time.monotonic() + 1800
        self.tick()
        self.assertEqual(self.restarts, 0)

    def test_switched_off_alerts_are_left_alone(self):
        self.guardian.should_run = lambda: False
        self.running.stop()
        self.tick()
        self.assertTrue(self.guardian.healthy())
        self.assertFalse(self.poller.running)

    def test_usc_outage_is_told_once_and_so_is_the_end(self):
        self.watch("AAA-100", "1")
        good = self.session.courses["AAA-100"]
        self.session.courses["AAA-100"] = requests.ConnectionError("down")
        self.poll(3)
        self.tick()
        self.assertEqual(self.told, [])
        self.poller._silent_since -= BLIND_SECONDS
        self.reachable = False
        self.tick(2)  # couldn't be delivered yet: keep trying
        self.reachable = True
        self.tick(4)
        self.assertEqual(self.told, ["OpenSeats can't reach USC"])
        self.session.courses["AAA-100"] = good
        self.poll()
        self.tick(3)
        self.assertEqual(self.told[1:], ["OpenSeats can reach USC again"])

    def test_one_unreadable_course_is_named(self):
        self.watch("AAA-100", "1")
        self.watch("BBB-100", "1")
        self.session.courses["AAA-100"] = Response(payload={"sections": 5})
        self.poll(2)
        self.poller._failing[(TERM, "AAA-100")].since -= BLIND_SECONDS
        self.tick(3)
        self.assertEqual(self.told, ["AAA-100 (term 20271): can't read seats"])
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 10, 10))
        self.poll()
        self.tick(2)
        self.assertEqual(self.told[1:], ["AAA-100 (term 20271): seats readable again"])

    def test_undelivered_alert_reaches_the_owner_once(self):
        self.watch("AAA-100", "1")
        self.poll()
        Delivery.fail = {"alice"}
        self.session.courses["AAA-100"] = course_payload("AAA-100", ("1", 9, 10))
        for _ in range(4):
            self.poll()
            self.tick()
        self.assertEqual(self.told, ["OpenSeats: an alert didn't get through"])

    def test_dead_email_password_is_found_before_it_matters(self):
        self.storage.set_smtp_config(host="h", port=1, user="u", from_addr="f",
                                     password="p")
        results = iter([NotifyResult(False, "rejected")] * 2 + [NotifyResult(True, "")])
        with patch.object(EmailNotifier, "check_sign_in",
                          side_effect=lambda smtp: next(results)):
            for expected in (0, 1, 2):
                self.guardian._email_check_at = 0
                self.tick(2)
                self.assertEqual(len(self.told), expected)
        self.assertEqual(self.told, ["OpenSeats email isn't working",
                                     "OpenSeats email works again"])
        self.assertGreater(self.guardian._email_check_at,
                           time.monotonic() + DAY_SECONDS - 60)

    def test_one_broken_step_does_not_stop_the_others(self):
        self.poller._expected_by = time.monotonic() - STUCK_SECONDS - 1
        with patch.object(self.guardian, "should_run", side_effect=[
                RuntimeError("x"), True, True, True, True]):
            self.tick()
        self.tick()
        self.assertEqual(self.restarts, 1)

    def test_owner_notice_uses_the_root_admins_channels(self):
        with patch("usc_alarm.notify.Notifier._publish",
                   return_value=NotifyResult(True, "ok")) as publish:
            result = AlertDelivery(self.storage).notify_owner("T", "B")
        self.assertTrue(result.success)
        self.assertEqual(publish.call_args.args[:2], ("T", "B"))


class TestBackup(GuardianBase):
    def test_backup_is_complete_private_and_rotated(self):
        self.watch("AAA-100", "1")
        folder = self.storage.db_path.parent / "backups"
        folder.mkdir()
        for day in range(1, 6):
            (folder / f"alarm-2026-01-0{day}.db").write_bytes(b"old")
        self.assertIsNone(self.storage.back_up())
        files = sorted(p.name for p in folder.iterdir())
        self.assertEqual(len(files), 3)
        self.assertEqual((folder / files[-1]).stat().st_mode & 0o777, 0o600)
        copy = Storage(folder / files[-1])
        self.addCleanup(copy.close)
        self.assertEqual(len(copy.list_watches_for_user(self.alice.id)), 1)

    def test_failed_backup_keeps_the_old_ones_and_is_told(self):
        self.assertIsNone(self.storage.back_up())
        folder = self.storage.db_path.parent / "backups"
        kept = [p.name for p in folder.glob("alarm-*.db")]
        self.guardian._backup_at = 0
        with patch("usc_alarm.storage.sqlite3.connect",
                   side_effect=sqlite3.DatabaseError("malformed")):
            self.guardian._back_up()
        self.assertEqual([p.name for p in folder.glob("alarm-*.db")], kept)
        self.assertEqual(self.told, ["OpenSeats database problem"])


class TestHealth(Base):
    def test_health_turns_503_when_checks_should_run_but_do_not(self):
        app = create_app(self.storage, self.poller, self.client, start_poller=False)
        web = app.test_client()
        self.assertEqual(web.get("/healthz").status_code, 200)
        app.guardian.should_run = lambda: True
        reply = web.get("/healthz")
        self.assertEqual((reply.status_code, reply.json["ok"]), (503, False))


if __name__ == "__main__":
    unittest.main()
