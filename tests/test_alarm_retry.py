"""Alarm state that has to survive failures: cancellation retries, re-arming
after a section is reinstated, and confirming an unposted course."""

from __future__ import annotations

import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_new_sections import COURSE, TERM, Base, FakeDelivery, section  # noqa: E402

from usc_alarm.notify import NotifyResult  # noqa: E402
from usc_alarm.poller import (  # noqa: E402
    ABSENT_CONFIRM_SECONDS,
    ABSENT_POLLS_TO_CONFIRM,
    Poller,
)
from usc_alarm.storage import CANCEL_ALERT_TTL_DAYS  # noqa: E402


class SeatDelivery(FakeDelivery):
    events: list[tuple] = []
    cancel_fail = False
    cancel_crash = False

    def notify_seat_open(self, watcher, sec, term_code, reminder=False):
        SeatDelivery.events.append(("open", watcher.username, sec.section_id))
        return NotifyResult(True, "ok")

    def notify_cancelled(self, watcher, sec, term_code):
        SeatDelivery.events.append(("cancel-try", watcher.username, sec.section_id))
        if SeatDelivery.cancel_crash:
            raise RuntimeError("boom")
        if SeatDelivery.cancel_fail:
            return NotifyResult(False, "ntfy down")
        SeatDelivery.events.append(("cancel", watcher.username, sec.section_id))
        return NotifyResult(True, "ok")


class SeatBase(Base):
    def setUp(self):
        super().setUp()
        self.poller._delivery_factory = lambda: SeatDelivery(self.storage)
        SeatDelivery.events = []
        SeatDelivery.cancel_fail = False
        SeatDelivery.cancel_crash = False

    def quiet_user(self, name="alice", topic="alice-topic"):
        """A user with reminders off, so every open alert is a real arming."""
        user = self.user(name, topic)
        self.storage.update_user_notify_settings(
            user.id, ntfy_topic=topic, alert_email="",
            reminder_interval_seconds=0,
        )
        return user

    def listing(self, **kwargs):
        self.usc.listing[(TERM, COURSE)] = [section("1", **kwargs)]

    def kinds(self, kind):
        return [e for e in SeatDelivery.events if e[0] == kind]


class TestCancellationRetry(SeatBase):
    def test_failed_cancel_alert_is_logged_and_retried_once_fixed(self):
        alice = self.quiet_user()
        self.listing(registered=40)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()

        SeatDelivery.cancel_fail = True
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        self.poller.poll_once()
        self.assertEqual(len(self.kinds("cancel-try")), 2)
        errors = self.storage.list_events(level="error", limit=20)
        self.assertTrue(any("will retry" in e.message for e in errors))

        SeatDelivery.cancel_fail = False
        self.poller.poll_once()
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [("cancel", "alice", "1")])
        self.assertEqual(len(self.kinds("cancel-try")), 3)

    def test_crashing_sender_is_retried(self):
        alice = self.quiet_user()
        self.listing(registered=40)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()
        SeatDelivery.cancel_crash = True
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        SeatDelivery.cancel_crash = False
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [("cancel", "alice", "1")])

    def test_each_watcher_retried_independently(self):
        alice = self.quiet_user("alice", "a-topic")
        bob = self.quiet_user("bobby", "")  # no channel yet
        self.listing(registered=40)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.storage.add_watch(bob.id, TERM, COURSE, "1")
        self.poller.poll_once()
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [("cancel", "alice", "1")])
        self.storage.update_user_notify_settings(
            bob.id, ntfy_topic="b-topic", alert_email="",
            reminder_interval_seconds=0,
        )
        self.poller.poll_once()
        self.poller.poll_once()
        self.assertEqual(
            self.kinds("cancel"),
            [("cancel", "alice", "1"), ("cancel", "bobby", "1")],
        )

    def test_paused_watch_gets_no_cancel_alert_and_pause_drops_queue(self):
        alice = self.quiet_user("alice", "a-topic")
        bob = self.quiet_user("bobby", "b-topic")
        self.listing(registered=40)
        alice_watch = self.storage.add_watch(alice.id, TERM, COURSE, "1")
        bob_watch = self.storage.add_watch(bob.id, TERM, COURSE, "1")
        self.storage.set_watch_paused(bob_watch, bob.id, True)
        self.poller.poll_once()

        SeatDelivery.cancel_fail = True
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        self.storage.set_watch_paused(alice_watch, alice.id, True)
        self.storage.set_watch_paused(alice_watch, alice.id, False)
        self.storage.set_watch_paused(bob_watch, bob.id, False)
        SeatDelivery.cancel_fail = False
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [])

    def test_undelivered_cancel_alert_expires(self):
        alice = self.quiet_user(topic="")
        self.listing(registered=40)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        old = (
            datetime.now(timezone.utc)
            - timedelta(days=CANCEL_ALERT_TTL_DAYS, minutes=1)
        ).isoformat()
        with closing(sqlite3.connect(self.storage.db_path)) as conn:
            conn.execute("UPDATE watches SET cancel_alert_pending_at = ?", (old,))
            conn.commit()
        self.storage.purge_old_data()
        self.storage.update_user_notify_settings(
            alice.id, ntfy_topic="alice-topic", alert_email="",
            reminder_interval_seconds=0,
        )
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [])

    def test_already_cancelled_at_watch_time_does_not_alert(self):
        alice = self.quiet_user()
        snap = section("1", registered=40, cancelled=True)
        self.usc.listing[(TERM, COURSE)] = [snap]
        self.storage.add_watch(alice.id, TERM, COURSE, "1", snapshot=snap)
        self.poller.poll_once()
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel-try"), [])


class TestReinstatement(SeatBase):
    def test_reinstated_open_section_alerts_again(self):
        alice = self.quiet_user()
        self.listing(registered=10)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()
        self.listing(registered=10, cancelled=True)
        self.poller.poll_once()
        self.listing(registered=10)
        self.poller.poll_once()
        self.poller.poll_once()
        self.assertEqual(
            self.kinds("open"), [("open", "alice", "1"), ("open", "alice", "1")]
        )
        events = [e.message for e in self.storage.list_events(limit=20)]
        self.assertTrue(any("no longer cancelled" in m for m in events))

    def test_reinstated_full_section_waits_for_a_seat(self):
        alice = self.quiet_user()
        self.listing(registered=10)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()
        self.listing(registered=10, cancelled=True)
        self.poller.poll_once()
        self.listing(registered=40)
        self.poller.poll_once()
        self.assertEqual(len(self.kinds("open")), 1)
        self.listing(registered=39)
        self.poller.poll_once()
        self.assertEqual(len(self.kinds("open")), 2)

    def test_reinstated_before_cancel_alert_sent_drops_it(self):
        alice = self.quiet_user()
        self.listing(registered=40)
        self.storage.add_watch(alice.id, TERM, COURSE, "1")
        self.poller.poll_once()
        SeatDelivery.cancel_fail = True
        self.listing(registered=40, cancelled=True)
        self.poller.poll_once()
        SeatDelivery.cancel_fail = False
        self.listing(registered=40)
        self.poller.poll_once()
        self.listing(registered=40, cancelled=True)  # cancelled again later
        self.poller.poll_once()
        self.assertEqual(self.kinds("cancel"), [("cancel", "alice", "1")])


class TestUnpostedConfirmation(SeatBase):
    def watch_unposted(self):
        alice = self.user()
        self.storage.add_course_watch(alice.id, TERM, COURSE)
        self.usc.missing.add((TERM, COURSE))
        return alice

    def post_course(self, *ids):
        self.usc.missing.discard((TERM, COURSE))
        self.usc.listing[(TERM, COURSE)] = [section(i) for i in ids]

    def test_absence_count_survives_restart(self):
        self.watch_unposted()
        for _ in range(ABSENT_POLLS_TO_CONFIRM - 1):
            self.poller.poll_once()
        restarted = Poller(
            self.storage, self.usc,
            delivery_factory=lambda: SeatDelivery(self.storage),
        )
        restarted.poll_once()
        self.assertTrue(self.storage.course_baselined(TERM, COURSE))
        self.post_course("30381")
        restarted.poll_once()
        self.assertEqual(FakeDelivery.sent, [("alice-topic", COURSE, ("30381",))])

    def test_course_posted_after_long_unchecked_gap_alerts(self):
        """Poller paused (or down) after one absence; USC posts meanwhile."""
        self.watch_unposted()
        self.poller.poll_once()
        long_ago = (
            datetime.now(timezone.utc)
            - timedelta(seconds=ABSENT_CONFIRM_SECONDS + 60)
        ).isoformat()
        with closing(sqlite3.connect(self.storage.db_path)) as conn:
            conn.execute(
                "UPDATE course_absence SET first_absent_at = ?", (long_ago,)
            )
            conn.commit()
        self.post_course("30381", "30382")
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent, [("alice-topic", COURSE, ("30381", "30382"))]
        )

    def test_brief_absence_then_listing_is_silent_and_resets(self):
        self.watch_unposted()
        self.poller.poll_once()
        self.post_course("30381")
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        self.assertIsNone(self.storage.course_absence_since(TERM, COURSE))

    def test_reload_does_not_count_toward_unposted(self):
        """Known courses vanishing in the same poll mean USC is reloading."""
        alice = self.watch_unposted()
        self.usc.listing[(TERM, "ECON-203")] = [
            section("26028", course_code="ECON-203")
        ]
        self.storage.add_watch(alice.id, TERM, "ECON-203", "26028")
        self.poller.poll_once()
        self.usc.missing.add((TERM, "ECON-203"))
        for _ in range(ABSENT_POLLS_TO_CONFIRM + 2):
            self.poller.poll_once()
        self.assertFalse(self.storage.course_baselined(TERM, COURSE))
        self.usc.missing.discard((TERM, "ECON-203"))
        self.post_course("30381")
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_removing_watch_forgets_absence(self):
        alice = self.watch_unposted()
        self.poller.poll_once()
        watch = self.storage.list_course_watches_for_user(alice.id)[0]
        self.storage.remove_course_watch(watch.id, alice.id)
        self.assertIsNone(self.storage.course_absence_since(TERM, COURSE))


if __name__ == "__main__":
    unittest.main()
