"""Nothing new means no work, and never a missed alert.

A poll that finds USC's reply and the database unchanged skips parsing, queries
and disk writes. These tests pin both halves: that it does skip, and that
everything which should wake it up does.
"""

from __future__ import annotations

import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_poll_resilience import Base, Delivery, GONE  # noqa: E402
from test_usc_politeness import Response, TERM, course_payload  # noqa: E402

from usc_alarm.notify import NotifyResult  # noqa: E402
from usc_alarm.poller import (  # noqa: E402
    FULL_CHECK_SECONDS, PAUSED_RECHECK_SECONDS, Poller,
)
from usc_alarm.storage import Storage  # noqa: E402

CODE = "AAA-100"


class QuietBase(Base):
    def setUp(self):
        super().setUp()
        self.watch(CODE, "1", "2")
        self.settle()

    def settle(self):
        self.poll(3)
        self.assertTrue(self.poller.last_poll_quiet)

    def seats(self, *taken, **kwargs):
        self.session.courses[CODE] = course_payload(
            CODE, *[(str(i + 1), n, 10) for i, n in enumerate(taken)], **kwargs)

    def quiet(self):
        self.poll()
        return self.poller.last_poll_quiet

    def later(self, seconds):
        """Let time pass for the poller's own clocks."""
        for settled in self.poller._settled.values():
            settled.until -= seconds
        for key in self.poller._tried_at:
            self.poller._tried_at[key] -= seconds


class TestSkips(QuietBase):
    def test_quiet_poll_uses_no_pooled_connection_and_no_parsing(self):
        self.storage.get_setting("x")
        with patch.object(Storage, "_connect", side_effect=AssertionError), \
                patch.object(self.client, "_parse_sections",
                             side_effect=AssertionError):
            self.assertTrue(self.quiet())
        self.assertEqual(self.session.requests, [CODE])  # USC is still asked

    def test_pages_show_the_latest_check(self):
        old = "2026-01-01T00:00:00+00:00"
        self.storage._checked = {ref: old for ref in self.storage._checked}
        self.poll()
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertGreater(watch.last_checked, old)

    def test_counts_and_check_times_are_saved_on_request(self):
        self.poll(5)
        self.poller.save_progress()
        self.assertEqual(self.storage.stats_since(1)["polls"], 8)
        fresh = Storage(self.storage.db_path)
        self.addCleanup(fresh.close)
        saved = fresh.list_watches_for_user(self.alice.id)[0].last_checked
        shown = self.storage.list_watches_for_user(self.alice.id)[0].last_checked
        self.assertEqual(saved, shown)

    def test_saving_progress_does_not_wake_the_next_poll(self):
        self.poller.save_progress()
        self.assertTrue(self.quiet())

    def test_unposted_course_goes_quiet_once_recorded(self):
        self.storage.add_course_watch(self.alice.id, TERM, "ZZZ-999")
        self.poll(8)
        self.assertTrue(self.poller.last_poll_quiet)


class TestWakes(QuietBase):
    def test_seat_change_alerts_on_that_very_check(self):
        self.seats(9, 10)
        self.assertFalse(self.quiet())
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_new_watch_on_an_open_section(self):
        self.seats(9, 10)
        self.poll(3)
        Delivery.sent = []
        bob = self.user("bobby")
        self.poll(3)
        self.storage.add_watch(bob.id, TERM, CODE, "1")
        self.assertFalse(self.quiet())
        self.assertEqual(Delivery.sent, [("open", "bobby", "1")])

    def test_change_made_by_another_process(self):
        other = Storage(self.storage.db_path)
        self.addCleanup(other.close)
        other.create_user("carol", "password123")
        self.assertFalse(self.quiet())

    def test_channel_added_later(self):
        self.storage.set_user_ntfy_topic(self.alice.id, "")
        self.seats(9, 10)
        self.poll(4)
        self.assertTrue(self.poller.last_poll_quiet)
        self.assertEqual(Delivery.sent, [])
        self.storage.set_user_ntfy_topic(self.alice.id, "t")
        self.poll()
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_reminder_comes_due_while_nothing_changes(self):
        self.storage.set_user_reminder_interval(self.alice.id, 120)
        self.seats(9, 10)
        self.poll(4)
        self.assertTrue(self.poller.last_poll_quiet)
        left = min(s.until for s in self.poller._settled.values())
        import time
        self.assertLessEqual(left - time.monotonic(), 120)
        ago = datetime.now(timezone.utc) - timedelta(seconds=121)
        with self.storage._watch_connection() as conn:  # time passes silently
            conn.execute("UPDATE watches SET last_notified_open = ? "
                         "WHERE last_notified_open IS NOT NULL", (ago.isoformat(),))
        self.later(121)
        self.poll()
        self.assertEqual(len(Delivery.sent), 2)

    def test_failed_alert_is_retried_every_check(self):
        Delivery.fail = {"alice"}
        self.seats(9, 10)
        self.poll(3)
        self.assertFalse(self.poller.last_poll_quiet)
        Delivery.fail = set()
        self.poll()
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_recheck_that_disagreed_is_looked_at_again(self):
        """Listing says open, the re-check says full, and the listing repeats."""
        opened = Response(payload=course_payload(CODE, ("1", 9, 10), ("2", 10, 10)))
        full = Response(payload=course_payload(CODE, ("1", 10, 10), ("2", 10, 10)))
        answers = iter([opened, full, opened, opened])
        self.session.courses[CODE] = lambda: next(answers)
        self.poll()
        self.assertEqual(Delivery.sent, [])
        self.poll()
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_full_check_happens_regularly_anyway(self):
        self.later(FULL_CHECK_SECONDS)
        self.assertFalse(self.quiet())
        self.assertTrue(self.quiet())

    def test_vanishing_and_returning(self):
        self.session.courses[CODE] = GONE
        self.assertFalse(self.quiet())
        self.assertEqual(len(self.storage.missing_sections()), 2)
        self.seats(9, 10)
        self.poll()
        self.assertEqual(self.storage.missing_sections(), {})
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])


class TestPaused(QuietBase):
    def pause(self, value):
        for w in self.storage.list_watches_for_user(self.alice.id):
            self.storage.set_watch_paused(w.id, self.alice.id, value)

    def test_all_paused_is_checked_every_two_minutes(self):
        self.pause(True)
        self.assertEqual(self.poll(5), [])
        self.later(PAUSED_RECHECK_SECONDS)
        self.assertEqual(self.poll(2), [CODE])

    def test_resuming_is_noticed_on_the_next_check(self):
        self.pause(True)
        self.seats(9, 10)
        self.poll(3)
        self.pause(False)
        self.poll()
        self.assertEqual(Delivery.sent, [("open", "alice", "1")])

    def test_one_listener_keeps_it_fast(self):
        bob = self.user("bobby")
        self.storage.add_watch(bob.id, TERM, CODE, "1")
        self.pause(True)
        self.assertEqual(self.poll(3), [CODE] * 3)


class TestSameAlertsAsAlwaysLooking(unittest.TestCase):
    """Random months of seats, watches, pauses and failures: a poller that
    skips must send exactly what one that never skips sends."""

    def run_story(self, seed, never_skip):
        case = Base()
        case.setUp()
        try:
            rng = random.Random(seed)
            storage, poller, log = case.storage, case.poller, []
            bob = case.user("bobby")
            users = {"alice": case.alice, "bobby": bob}
            codes = ["AAA-100", "BBB-100", "CCC-100"]
            state = {c: [[10, 10, False] for _ in range(3)] for c in codes}
            gone: set[str] = set()
            for name, user in users.items():
                for code in codes:
                    storage.add_watch(user.id, TERM, code, "1")
            for step in range(120):
                for _ in range(rng.choice([0, 0, 0, 1, 1, 2])):
                    act = rng.randrange(9)
                    code, sec = rng.choice(codes), rng.randrange(3)
                    user = users[rng.choice(sorted(users))]
                    watches = storage.list_watches_for_user(user.id)
                    if act <= 2:
                        state[code][sec][0] = rng.choice([8, 9, 10, 10])
                    elif act == 3:
                        state[code][sec][2] = not state[code][sec][2]
                    elif act == 4:
                        key = (TERM, code, str(sec + 1))
                        if key not in storage.existing_watch_keys(user.id):
                            storage.add_watch(user.id, *key)
                    elif act == 5 and watches:
                        storage.remove_watch(rng.choice(watches).id, user.id)
                    elif act == 6:
                        gone ^= {code}
                    elif act == 8 and watches:
                        watch = rng.choice(watches)
                        storage.set_watch_paused(
                            watch.id, user.id, not watch.paused)
                    elif act == 7:
                        Delivery.fail = set() if Delivery.fail else {user.username}
                for code in codes:
                    payload = course_payload(code, *[
                        (str(i + 1), n, t) for i, (n, t, _) in enumerate(state[code])])
                    for row, (_, _, cancelled) in zip(payload["sections"], state[code]):
                        row["isCancelled"] = cancelled
                    case.session.courses[code] = (
                        GONE if code in gone else payload)
                poller._tried_at.clear()  # paused courses keep pace here
                if never_skip:
                    poller._settled.clear()
                    poller._settled_absent.clear()
                poller.poll_once()
                log.append(sorted(map(repr, Delivery.sent)))
                Delivery.sent = []
            shown = [
                (w.course_code, w.section_id, w.registered_seats, w.is_open,
                 w.is_cancelled) for u in users.values()
                for w in storage.list_watches_for_user(u.id)]
            return log, shown
        finally:
            case.doCleanups()

    def test_same_story_same_alerts(self):
        with patch.object(Delivery, "notify_cancelled", create=True,
                          new=lambda self, w, s, t: self._record(
                              "cancelled", w, (s.course_code, s.section_id))):
            total = 0
            for seed in range(6):
                skipping = self.run_story(seed, never_skip=False)
                looking = self.run_story(seed, never_skip=True)
                self.assertEqual(skipping, looking, f"seed {seed}")
                total += sum(len(step) for step in skipping[0])
        self.assertGreater(total, 20)


if __name__ == "__main__":
    unittest.main()
