"""Tests for the multi-user USC Class Seat Alarm."""

from __future__ import annotations

import io
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.notify import (
    AlertDelivery,
    Notifier,
    NotifyResult,
    _d_clearance_removed_copy,
    _open_copy,
)
from usc_alarm.poller import Poller
from usc_alarm import catalogue_imports, updater
from usc_alarm import storage as storage_module
from usc_alarm.storage import Storage, plan_notification
from usc_alarm.usc_api import (
    SectionInfo,
    USCAPIError,
    filter_sections,
    matches_instructor_query,
    matches_section_query,
    normalize_course_code,
)
from usc_alarm.web import _plain_error, create_app


def make_section(
    section_id="26028",
    registered=26,
    total=26,
    cancelled=False,
    course_code="ECON-203",
    d_clearance=False,
):
    return SectionInfo(
        section_id=section_id,
        course_code=course_code,
        course_name="ECON 203",
        registered_seats=registered,
        total_seats=total,
        is_cancelled=cancelled,
        is_full=registered >= total,
        link_code="B",
        section_type="Lecture",
        schedule_text="MW 8:00am\u20139:20am",
        units="4.0",
        instructors=["Test Instructor"],
        has_d_clearance=d_clearance,
    )


class TestOpenCopy(unittest.TestCase):
    def test_normal_title(self):
        title, body = _open_copy(make_section(registered=25, total=26), 20263)
        self.assertEqual(title, "ECON-203: OPEN")
        self.assertNotIn("🚨", title)
        self.assertTrue(body.startswith("ECON-203 Section 26028"))
        self.assertIn("Seats: 25/26 (1 available)", body)
        self.assertIn("Lecture |", body)

    def test_priority_title(self):
        title, _ = _open_copy(
            make_section(registered=25, total=26), 20263, priority=True
        )
        self.assertEqual(title, "🚨 ECON-203: OPEN 🚨")

    def test_priority_reminder_title(self):
        title, _ = _open_copy(
            make_section(registered=25, total=26), 20263,
            reminder=True, priority=True,
        )
        self.assertEqual(title, "🚨 ECON-203: STILL OPEN 🚨")

    def test_custom_subject_and_body(self):
        title, body = _open_copy(
            make_section(registered=25, total=26),
            20263,
            custom_subject="Grab it",
            custom_body="For the waitlist",
        )
        self.assertEqual(title, "ECON-203: OPEN. Grab it")
        self.assertTrue(body.startswith("For the waitlist\nECON-203 Section 26028"))

    def test_empty_custom_matches_default(self):
        title, body = _open_copy(
            make_section(registered=25, total=26),
            20263,
            custom_subject="  ",
            custom_body="\n",
        )
        self.assertEqual(title, "ECON-203: OPEN")
        self.assertTrue(body.startswith("ECON-203 Section 26028"))

    def test_d_clearance_removed_copy(self):
        title, body = _d_clearance_removed_copy(make_section(), 20263)
        self.assertEqual(title, "D-clearance removed: ECON-203")
        self.assertIn("now shows R registration", body)
        self.assertIn("section 26028", body)


class TestNtfyPriorityHeaders(unittest.TestCase):
    """Regression: emoji in Title used to UnicodeEncodeError and freeze polls."""

    def test_header_text_strips_emoji(self):
        from usc_alarm.notify import _ntfy_header_text
        self.assertEqual(_ntfy_header_text("🚨 Seat open 🚨"), "Seat open")
        self.assertEqual(_ntfy_header_text("[PRIORITY] Seat open"), "[PRIORITY] Seat open")

    def test_priority_publish_latin1_headers(self):
        captured = {}

        class FakeResp:
            def raise_for_status(self):
                return None

        class FakeSession:
            def post(self, url, data=None, headers=None, timeout=None):
                for key, value in (headers or {}).items():
                    value.encode("latin-1")  # what urllib3 does
                captured["headers"] = dict(headers or {})
                captured["body"] = data
                return FakeResp()

        notifier = Notifier("priority-topic", session=FakeSession())
        result = notifier.notify_seat_open(
            make_section(registered=25, total=26), 20263, priority=True
        )
        self.assertTrue(result.success)
        title = captured["headers"]["Title"]
        self.assertNotIn("🚨", title)
        self.assertIn("[PRIORITY]", title)
        self.assertIn("OPEN", title)
        self.assertEqual(captured["headers"]["Priority"], "max")
        self.assertIn(b"PRIORITY WATCH", captured["body"])
        self.assertIn("rotating_light", captured["headers"]["Tags"])

    def test_custom_subject_in_title_header(self):
        captured = {}

        class FakeResp:
            def raise_for_status(self):
                return None

        class FakeSession:
            def post(self, url, data=None, headers=None, timeout=None):
                for key, value in (headers or {}).items():
                    value.encode("latin-1")
                captured["headers"] = dict(headers or {})
                captured["body"] = data
                return FakeResp()

        notifier = Notifier("priority-topic", session=FakeSession())
        result = notifier.notify_seat_open(
            make_section(registered=25, total=26),
            20263,
            custom_subject="Waitlist",
            custom_body="Ping me",
        )
        self.assertTrue(result.success)
        self.assertEqual(captured["headers"]["Title"], "ECON-203: OPEN. Waitlist")
        self.assertTrue(captured["body"].startswith(b"Ping me\n"))


class FakeUSCClient:
    """Scriptable stand-in for the live API."""

    def __init__(self):
        self.sections = [make_section()]
        # If set, returned by get_section (pre-alert re-check) instead of
        # self.sections — lets tests simulate a fill between fetches.
        self.recheck_sections = None
        self.recheck_fail = False
        self.fail = False
        self.calls = 0
        self.recheck_calls = 0

    def get_sections(self, term_code, course_code):
        self.calls += 1
        if self.fail:
            raise USCAPIError("simulated outage")
        return self.sections

    def get_section(self, term_code, course_code, section_id):
        self.recheck_calls += 1
        if self.recheck_fail:
            raise USCAPIError("simulated re-check outage")
        pool = (
            self.recheck_sections
            if self.recheck_sections is not None
            else self.sections
        )
        for s in pool:
            if s.section_id == str(section_id):
                return s
        return None

    def get_active_terms(self):
        return []


class FakeDelivery:
    """Records alert deliveries without hitting ntfy or SMTP."""

    sent: list[tuple[str, str]] = []  # (channel, title)

    def __init__(self, storage):
        self.storage = storage

    def watcher_has_channel(self, watcher) -> bool:
        if watcher.ntfy_topic:
            return True
        return bool(watcher.alert_email) and self.storage.smtp_configured()

    def notify_seat_open(self, watcher, section, term_code, *, reminder=False):
        if not self.watcher_has_channel(watcher):
            return NotifyResult(False, "not configured")
        title = f"Still open: {section.course_code}" if reminder else (
            f"Seat open: {section.course_code} ({section.seats_available} left)"
        )
        if watcher.priority:
            title = f"🚨 {title} 🚨"
        channel = watcher.ntfy_topic or watcher.alert_email
        self.sent.append((channel, title))
        return NotifyResult(True, "ok")

    def notify_cancelled(self, watcher, section, term_code):
        if not self.watcher_has_channel(watcher):
            return NotifyResult(False, "not configured")
        channel = watcher.ntfy_topic or watcher.alert_email
        self.sent.append((channel, "USC section cancelled"))
        return NotifyResult(True, "ok")

    def notify_d_clearance_removed(self, watcher, section, term_code):
        if not self.watcher_has_channel(watcher):
            return NotifyResult(False, "not configured")
        title = f"D-clearance removed: {section.course_code}"
        if watcher.priority:
            title = f"🚨 {title} 🚨"
        channel = watcher.ntfy_topic or watcher.alert_email
        self.sent.append((channel, title))
        return NotifyResult(True, "ok")


class RecordingNotifier(Notifier):
    """Captures messages instead of hitting ntfy.sh; shared send log."""

    sent: list[tuple[str, str]] = []  # (topic, title)

    def _publish(self, title, message, *, priority="default", tags=None):
        if not self.configured:
            return NotifyResult(False, "not configured")
        RecordingNotifier.sent.append((self.topic, title))
        return NotifyResult(True, "ok")


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "t.db")
        FakeDelivery.sent = []
        RecordingNotifier.sent = []

    def tearDown(self):
        self.tmp.cleanup()


class TestCourseCodeNormalization(unittest.TestCase):
    def test_variants(self):
        for raw, expected in [
            ("ECON 203", "ECON-203"),
            ("econ203", "ECON-203"),
            ("econ - 203", "ECON-203"),
            ("WRIT-150", "WRIT-150"),
            ("math 125g", "MATH-125G"),
        ]:
            self.assertEqual(normalize_course_code(raw), expected)

    def test_invalid(self):
        for raw in ["", "203", "ECON", "E CON 203 4"]:
            with self.assertRaises(ValueError):
                normalize_course_code(raw)


class TestSmartSectionSearch(unittest.TestCase):
    def setUp(self):
        self.example = SectionInfo(
            section_id="26028",
            course_code="ECON-203",
            course_name="ECON 203",
            registered_seats=26,
            total_seats=26,
            is_cancelled=False,
            is_full=True,
            link_code="B",
            section_type="Lecture",
            schedule_text="MW 8:00am–9:20am",
            units="4.0",
            instructors=["Lee Example"],
            has_d_clearance=False,
        )
        self.smith = SectionInfo(
            section_id="26030",
            course_code="ECON-203",
            course_name="ECON 203",
            registered_seats=10,
            total_seats=26,
            is_cancelled=False,
            is_full=False,
            link_code="A",
            section_type="Lecture",
            schedule_text="TTh 10:00am–11:20am",
            units="4.0",
            instructors=["John Smith"],
            has_d_clearance=False,
        )
        self.joint = SectionInfo(
            section_id="26032",
            course_code="ECON-203",
            course_name="ECON 203",
            registered_seats=5,
            total_seats=26,
            is_cancelled=False,
            is_full=False,
            link_code="C",
            section_type="Discussion",
            schedule_text="F 1:00pm–1:50pm",
            units="0.0",
            instructors=["Lee Example", "John Smith"],
            has_d_clearance=False,
        )

    def test_instructor_any_order_and_partial(self):
        self.assertTrue(matches_instructor_query("example", ["Lee Example"]))
        self.assertTrue(matches_instructor_query("lee", ["Lee Example"]))
        self.assertTrue(matches_instructor_query("lee example", ["Lee Example"]))
        self.assertTrue(matches_instructor_query("Example Lee", ["Lee Example"]))
        self.assertTrue(matches_instructor_query("EXAMPLE", ["Lee Example"]))
        self.assertFalse(matches_instructor_query("smith", ["Lee Example"]))
        self.assertFalse(matches_instructor_query("example", []))

    def test_instructor_across_co_instructors(self):
        self.assertTrue(
            matches_instructor_query("example smith", ["Lee Example", "John Smith"])
        )

    def test_section_query(self):
        self.assertTrue(matches_section_query("26028", "26028"))
        self.assertTrue(matches_section_query("602", "26028"))
        self.assertFalse(matches_section_query("99999", "26028"))
        self.assertTrue(matches_section_query("", "26028"))

    def test_filter_sections_and(self):
        rows = [self.example, self.smith, self.joint]
        self.assertEqual(
            [s.section_id for s in filter_sections(rows, instructor_query="example")],
            ["26028", "26032"],
        )
        self.assertEqual(
            [
                s.section_id
                for s in filter_sections(
                    rows, section_query="26030", instructor_query="smith"
                )
            ],
            ["26030"],
        )
        self.assertEqual(
            [
                s.section_id
                for s in filter_sections(
                    rows, section_query="26028", instructor_query="smith"
                )
            ],
            [],
        )


class TestPlanNotification(unittest.TestCase):
    def test_never_notified_sends_open(self):
        self.assertEqual(plan_notification(None, 900), "open")
        self.assertEqual(plan_notification("", 900), "open")

    def test_recent_notification_stays_quiet(self):
        recent = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        self.assertIsNone(plan_notification(recent, 900))

    def test_reminder_after_interval(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=1000)).isoformat()
        self.assertEqual(plan_notification(old, 900), "reminder")

    def test_garbage_timestamp_falls_back_to_reminder(self):
        self.assertEqual(plan_notification("not-a-date", 900), "reminder")


class TestUsers(StorageTestCase):
    def test_create_and_verify(self):
        self.storage.create_user("alice", "password123")
        self.assertIsNotNone(self.storage.verify_credentials("alice", "password123"))
        self.assertIsNone(self.storage.verify_credentials("alice", "wrong"))
        self.assertIsNone(self.storage.verify_credentials("nobody", "password123"))

    def test_username_unique_case_insensitive(self):
        self.storage.create_user("alice", "password123")
        with self.assertRaises(sqlite3.IntegrityError):
            self.storage.create_user("ALICE", "password123")

    def test_delete_user_removes_watches_and_orphan_sections(self):
        user = self.storage.create_user("alice", "password123")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.assertEqual(self.storage.count_tracked_sections(), 1)
        self.storage.delete_user(user.id)
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_admin_and_disabled_flags(self):
        user = self.storage.create_user("bob", "password123")
        self.storage.set_user_admin(user.id, True)
        self.storage.set_user_disabled(user.id, True)
        refreshed = self.storage.get_user(user.id)
        self.assertTrue(refreshed.is_admin)
        self.assertTrue(refreshed.is_disabled)

    def test_reset_root_admin_password(self):
        root = self.storage.create_user(
            "owner", "old-password", is_admin=True, is_root_admin=True,
        )
        self.assertTrue(root.is_root_admin)
        updated = self.storage.reset_root_admin_password("new-password-99")
        self.assertEqual(updated.username, "owner")
        self.assertIsNotNone(
            self.storage.verify_credentials("owner", "new-password-99"))
        self.assertIsNone(
            self.storage.verify_credentials("owner", "old-password"))
        # Recovery also unlocks a disabled root (direct DB edge case).
        with self.storage._connect() as conn:
            conn.execute(
                "UPDATE users SET is_disabled = 1 WHERE id = ?", (root.id,),
            )
        self.storage.reset_root_admin_password("unlocked-pass")
        user = self.storage.get_user(root.id)
        self.assertFalse(user.is_disabled)
        self.assertIsNotNone(
            self.storage.verify_credentials("owner", "unlocked-pass"))

    def test_approval_defaults_and_required(self):
        from usc_alarm.storage import APPROVAL_APPROVED, APPROVAL_PENDING

        auto = self.storage.create_user("auto", "password123")
        self.assertEqual(auto.approval_status, APPROVAL_APPROVED)
        self.storage.set_approval_required(True)
        pending = self.storage.create_user("pending", "password123")
        self.assertEqual(pending.approval_status, APPROVAL_PENDING)
        self.assertTrue(pending.awaits_approval)
        admin = self.storage.create_user(
            "boss", "password123", is_admin=True)
        self.assertEqual(admin.approval_status, APPROVAL_APPROVED)
        self.storage.set_user_approval_status(pending.id, APPROVAL_APPROVED)
        self.assertTrue(self.storage.get_user(pending.id).is_approved)
        waiting = self.storage.list_users_awaiting_approval()
        self.assertEqual(waiting, [])


class TestWatches(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.alice = self.storage.create_user("alice", "password123")
        self.bob = self.storage.create_user("bob", "password123")

    def test_two_users_can_watch_same_section(self):
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.storage.add_watch(self.bob.id, 20263, "ECON-203", "26028")
        # Shared tracked section, two watches
        self.assertEqual(self.storage.count_tracked_sections(), 1)
        self.assertEqual(len(self.storage.watchers_for_section(
            self.storage.list_watches_for_user(self.alice.id)[0].section_ref)), 2)

    def test_duplicate_watch_same_user_rejected(self):
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        with self.assertRaises(sqlite3.IntegrityError):
            self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")

    def test_remove_watch_scoped_to_user(self):
        watch_id = self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.assertFalse(self.storage.remove_watch(watch_id, self.bob.id))
        self.assertTrue(self.storage.remove_watch(watch_id, self.alice.id))

    def test_orphan_section_pruned_when_last_watch_removed(self):
        w1 = self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        w2 = self.storage.add_watch(self.bob.id, 20263, "ECON-203", "26028")
        self.storage.remove_watch(w1, self.alice.id)
        self.assertEqual(self.storage.count_tracked_sections(), 1)
        self.storage.remove_watch(w2, self.bob.id)
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_pause_watch(self):
        watch_id = self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.assertTrue(self.storage.set_watch_paused(watch_id, self.alice.id, True))
        self.assertTrue(self.storage.list_watches_for_user(self.alice.id)[0].paused)
        # Other users can't pause someone else's watch
        self.assertFalse(self.storage.set_watch_paused(watch_id, self.bob.id, False))

    def test_priority_watch(self):
        watch_id = self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.assertFalse(self.storage.list_watches_for_user(self.alice.id)[0].priority)
        self.assertTrue(
            self.storage.set_watch_priority(watch_id, self.alice.id, True)
        )
        self.assertTrue(self.storage.list_watches_for_user(self.alice.id)[0].priority)
        watcher = self.storage.watchers_for_section(
            self.storage.get_watch(watch_id).section_ref
        )[0]
        self.assertTrue(watcher.priority)
        self.assertFalse(
            self.storage.set_watch_priority(watch_id, self.bob.id, False)
        )

    def test_d_clearance_alert_watch(self):
        watch_id = self.storage.add_watch(
            self.alice.id,
            20263,
            "ECON-203",
            "26028",
            snapshot=make_section(d_clearance=True),
        )
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.alert_on_d_clearance_removal)
        self.assertTrue(watch.has_d_clearance)

        self.assertTrue(
            self.storage.set_watch_d_clearance_alert(
                watch_id, self.alice.id, True
            )
        )
        watch = self.storage.get_watch(watch_id)
        self.assertTrue(watch.alert_on_d_clearance_removal)
        watcher = self.storage.watchers_for_section(watch.section_ref)[0]
        self.assertTrue(watcher.alert_on_d_clearance_removal)
        self.assertFalse(
            self.storage.set_watch_d_clearance_alert(
                watch_id, self.bob.id, False
            )
        )

    def test_remove_all_watches(self):
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26030")
        self.storage.add_watch(self.alice.id, 20263, "BUAD-280", "11111")
        removed = self.storage.remove_all_watches(self.alice.id)
        self.assertEqual(removed, 3)
        self.assertEqual(self.storage.list_watches_for_user(self.alice.id), [])
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_remove_watches_for_course(self):
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26028")
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26030")
        other_id = self.storage.add_watch(self.alice.id, 20263, "BUAD-280", "11111")
        removed = self.storage.remove_watches_for_course(
            self.alice.id, 20263, "ECON-203"
        )
        self.assertEqual(removed, 2)
        remaining = self.storage.list_watches_for_user(self.alice.id)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].id, other_id)
        self.assertEqual(self.storage.count_tracked_sections(), 1)


class TestAlertCopyStorage(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.alice = self.storage.create_user("alice", "password123")
        self.watch_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028"
        )
        self.other_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26030"
        )

    def test_course_copy_inherited_by_sections(self):
        self.assertTrue(
            self.storage.set_course_alert_copy(
                self.alice.id, 20263, "ECON-203",
                part="subject", message="Grab it",
            )
        )
        self.assertTrue(
            self.storage.set_course_alert_copy(
                self.alice.id, 20263, "ECON-203",
                part="body", message="For lecture",
            )
        )
        watchers = self.storage.watchers_for_section(
            self.storage.get_watch(self.watch_id).section_ref
        )
        self.assertEqual(watchers[0].custom_subject, "Grab it")
        self.assertEqual(watchers[0].custom_body, "For lecture")
        views = self.storage.list_watches_for_user(self.alice.id)
        self.assertEqual(views[0].resolved_custom_subject, "Grab it")
        self.assertFalse(views[0].has_section_subject_override)

    def test_section_override_does_not_change_sibling(self):
        self.storage.set_course_alert_copy(
            self.alice.id, 20263, "ECON-203",
            part="subject", message="Class default",
        )
        self.storage.set_watch_alert_copy(
            self.watch_id, self.alice.id,
            part="subject", message="This section",
        )
        first = self.storage.get_watch(self.watch_id)
        sibling = self.storage.get_watch(self.other_id)
        self.assertEqual(first.resolved_custom_subject, "This section")
        self.assertTrue(first.has_section_subject_override)
        self.assertEqual(sibling.resolved_custom_subject, "Class default")
        self.assertFalse(sibling.has_section_subject_override)

    def test_clear_section_restores_course_default(self):
        self.storage.set_course_alert_copy(
            self.alice.id, 20263, "ECON-203",
            part="body", message="Class body",
        )
        self.storage.set_watch_alert_copy(
            self.watch_id, self.alice.id,
            part="body", message="Section body",
        )
        self.storage.set_watch_alert_copy(
            self.watch_id, self.alice.id,
            part="body", clear=True,
        )
        watch = self.storage.get_watch(self.watch_id)
        self.assertIsNone(watch.custom_body)
        self.assertEqual(watch.resolved_custom_body, "Class body")


class TestEmailOtpStorage(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.user = self.storage.create_user(
            "alice", "password123", email="alice@example.com")

    def test_new_user_email_unverified(self):
        user = self.storage.get_user(self.user.id)
        self.assertEqual(user.alert_email, "alice@example.com")
        self.assertFalse(user.email_verified)

    def test_issue_and_verify(self):
        code = self.storage.issue_email_otp(self.user.id)
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(self.storage.verify_email_otp(self.user.id, code), "ok")
        self.assertTrue(self.storage.get_user(self.user.id).email_verified)
        # Code is single-use
        self.assertEqual(
            self.storage.verify_email_otp(self.user.id, code), "none")

    def test_wrong_code_then_lockout(self):
        code = self.storage.issue_email_otp(self.user.id)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            self.assertEqual(
                self.storage.verify_email_otp(self.user.id, wrong), "invalid")
        self.assertEqual(
            self.storage.verify_email_otp(self.user.id, wrong), "locked")
        # Even the right code is refused once locked
        self.assertEqual(
            self.storage.verify_email_otp(self.user.id, code), "locked")

    def test_expired_code(self):
        code = self.storage.issue_email_otp(self.user.id)
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with closing(sqlite3.connect(self.storage.db_path)) as conn, conn:
            conn.execute(
                "UPDATE users SET email_otp_expires_at = ?", (past,))
        self.assertEqual(
            self.storage.verify_email_otp(self.user.id, code), "expired")

    def test_resend_cooldown(self):
        self.assertIsNotNone(self.storage.issue_email_otp(self.user.id))
        self.assertIsNone(self.storage.issue_email_otp(self.user.id))

    def test_changing_email_resets_verification(self):
        code = self.storage.issue_email_otp(self.user.id)
        self.storage.verify_email_otp(self.user.id, code)
        changed = self.storage.update_user_notify_settings(
            self.user.id, ntfy_topic="", alert_email="new@example.com",
            reminder_interval_seconds=900)
        self.assertTrue(changed)
        self.assertFalse(self.storage.get_user(self.user.id).email_verified)

    def test_same_email_keeps_verification(self):
        code = self.storage.issue_email_otp(self.user.id)
        self.storage.verify_email_otp(self.user.id, code)
        changed = self.storage.update_user_notify_settings(
            self.user.id, ntfy_topic="t", alert_email="ALICE@example.com",
            reminder_interval_seconds=900)
        self.assertFalse(changed)
        self.assertTrue(self.storage.get_user(self.user.id).email_verified)


class TestUnverifiedEmailDelivery(StorageTestCase):
    def test_unverified_email_is_not_a_channel(self):
        user = self.storage.create_user(
            "alice", "password123", email="alice@example.com")
        self.storage.set_smtp_config(
            host="smtp.gmail.com", port=587, user="s@gmail.com",
            from_addr="s@gmail.com", password="secret")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        section_ref = self.storage.list_watches_for_user(user.id)[0].section_ref
        watcher = self.storage.watchers_for_section(section_ref)[0]

        delivery = AlertDelivery(self.storage)
        self.assertFalse(delivery.watcher_has_channel(watcher))

        code = self.storage.issue_email_otp(user.id)
        self.storage.verify_email_otp(user.id, code)
        watcher = self.storage.watchers_for_section(section_ref)[0]
        self.assertTrue(delivery.watcher_has_channel(watcher))


class TestLegacyMigration(unittest.TestCase):
    def test_v1_database_upgraded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "legacy.db"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE watches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    term_code INTEGER NOT NULL,
                    course_code TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(term_code, course_code, section_id)
                );
                CREATE TABLE section_state (
                    watch_id INTEGER PRIMARY KEY,
                    registered_seats INTEGER
                );
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO watches VALUES (1, 20263, 'ECON-203', '26028', 'x');
                """
            )
        storage = Storage(db_path)
        self.assertEqual(storage.count_users(), 0)
        user = storage.create_user("alice", "password123")
        storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.assertEqual(len(storage.list_watches_for_user(user.id)), 1)

    def test_schema_migrates_d_clearance_alert_columns(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "schema-d-clearance.db"
        Storage(db_path)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute(
                "ALTER TABLE watches "
                "DROP COLUMN alert_on_d_clearance_removal"
            )
            conn.execute(
                "ALTER TABLE watches DROP COLUMN d_clearance_alert_pending"
            )
            conn.execute(
                "ALTER TABLE tracked_sections DROP COLUMN has_d_clearance"
            )
            conn.execute("PRAGMA user_version = 11")

        storage = Storage(db_path)
        with storage._connect() as conn:
            watch_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(watches)")
            }
            tracked_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(tracked_sections)")
            }
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertIn("alert_on_d_clearance_removal", watch_columns)
        self.assertIn("d_clearance_alert_pending", watch_columns)
        self.assertIn("custom_subject", watch_columns)
        self.assertIn("custom_body", watch_columns)
        self.assertIn("has_d_clearance", tracked_columns)
        self.assertIn("schedule_text", tracked_columns)
        self.assertIn("watch_alert_copy", tables)
        self.assertEqual(version, storage_module.SCHEMA_VERSION)


class TestEventsAndStats(StorageTestCase):
    def test_log_and_filter(self):
        self.storage.log_event("info", "auth", "Signed in.", username="alice")
        self.storage.log_event("error", "poll", "API error for ECON-203")
        self.assertEqual(self.storage.count_events(), 2)
        self.assertEqual(self.storage.count_events(level="error"), 1)
        self.assertEqual(self.storage.count_events(category="auth"), 1)
        self.assertEqual(self.storage.count_events(query="ECON"), 1)
        self.assertEqual(self.storage.count_events(query="alice"), 1)

    def test_purge_removes_old_events(self):
        self.storage.log_event("info", "system", "old")
        with closing(sqlite3.connect(self.storage.db_path)) as conn, conn:
            conn.execute(
                "UPDATE events SET created_at = ?",
                ((datetime.now(timezone.utc) - timedelta(days=9)).isoformat(),),
            )
        self.storage.log_event("info", "system", "new")
        removed = self.storage.purge_old_data()
        self.assertEqual(removed, 1)
        self.assertEqual(self.storage.count_events(), 1)

    def test_stats_accumulate(self):
        self.storage.record_stat(polls=1, api_calls=2, notifications=1)
        self.storage.record_stat(polls=1, api_calls=3, api_errors=1)
        totals = self.storage.stats_since(24)
        self.assertEqual(totals["polls"], 2)
        self.assertEqual(totals["api_calls"], 5)
        self.assertEqual(totals["api_errors"], 1)
        self.assertEqual(totals["notifications"], 1)

    def test_hourly_series_zero_filled(self):
        series = self.storage.hourly_series(24)
        self.assertEqual(len(series), 24)
        self.assertTrue(all(point["polls"] == 0 for point in series[:-1]))


class TestSmtpStorage(StorageTestCase):
    def test_password_stored_in_separate_file(self):
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="secret-app-password",
        )
        public = self.storage.get_smtp_public_config()
        self.assertTrue(public.password_set)
        self.assertEqual(public.host, "smtp.gmail.com")
        config = self.storage.get_smtp_config()
        self.assertEqual(config.password, "secret-app-password")
        self.assertTrue(self.storage.smtp_configured())

    def test_password_whitespace_stripped(self):
        # Gmail shows app passwords as "xxxx xxxx xxxx xxxx" and copying
        # them often includes non-breaking spaces.
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="abcd\u00a0efgh ijkl\tmnop",
        )
        self.assertEqual(self.storage.get_smtp_config().password, "abcdefghijklmnop")

    def test_blank_password_keeps_existing(self):
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="first-password",
        )
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password=None,
        )
        self.assertEqual(self.storage.get_smtp_config().password, "first-password")

    def test_public_config_never_includes_password(self):
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="secret-app-password",
        )
        public = self.storage.get_smtp_public_config()
        self.assertFalse(hasattr(public, "password"))
        settings = self.storage.get_settings()
        self.assertNotIn("secret-app-password", str(settings.values()))


class TestPoller(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.client = FakeUSCClient()
        self.poller = Poller(
            self.storage,
            self.client,
            delivery_factory=lambda: FakeDelivery(self.storage),
        )
        self.alice = self.storage.create_user("alice", "password123")
        self.storage.update_user_notify_settings(
            self.alice.id,
            ntfy_topic="alice-topic",
            alert_email="",
            reminder_interval_seconds=900,
        )
        self.watch_id = self.storage.add_watch(
            self.alice.id, 20263, "ECON-203", "26028")

    def titles(self):
        return [title for _, title in FakeDelivery.sent]

    def test_full_open_full_open_rearms(self):
        self.client.sections = [make_section(registered=26, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.assertIn("Seat open", self.titles()[0])

        self.client.sections = [make_section(registered=26, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)

        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 2)

    def test_open_on_first_check_notifies(self):
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.assertEqual(self.client.recheck_calls, 1)

    def test_recheck_skips_alert_when_seat_fills(self):
        """Course fetch shows open; immediate re-check shows full → no push."""
        self.client.sections = [make_section(registered=26, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

        self.client.sections = [make_section(registered=50, total=51)]
        self.client.recheck_sections = [make_section(registered=51, total=51)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        self.assertEqual(self.client.recheck_calls, 1)
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.is_open)
        self.assertEqual(watch.registered_seats, 51)
        self.assertEqual(watch.total_seats, 51)

    def test_recheck_uses_fresher_seat_count_in_alert(self):
        self.client.sections = [make_section(registered=50, total=51)]
        self.client.recheck_sections = [make_section(registered=49, total=51)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.assertIn("(2 left)", self.titles()[0])

    def test_recheck_failure_still_sends_open_alert(self):
        self.client.sections = [make_section(registered=25, total=26)]
        self.client.recheck_fail = True
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.assertIn("Seat open", self.titles()[0])

    def test_no_recheck_when_reminder_not_due(self):
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(self.client.recheck_calls, 1)
        FakeDelivery.sent = []
        self.client.recheck_calls = 0
        self.poller.poll_once()  # still open, reminder interval not elapsed
        self.assertEqual(FakeDelivery.sent, [])
        self.assertEqual(self.client.recheck_calls, 0)

    def test_each_watcher_gets_own_topic(self):
        bob = self.storage.create_user("bob", "password123")
        self.storage.update_user_notify_settings(
            bob.id, ntfy_topic="bob-topic", alert_email="",
            reminder_interval_seconds=900)
        self.storage.add_watch(bob.id, 20263, "ECON-203", "26028")

        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        topics = {topic for topic, _ in FakeDelivery.sent}
        self.assertEqual(topics, {"alice-topic", "bob-topic"})

    def test_paused_watch_not_notified(self):
        self.storage.set_watch_paused(self.watch_id, self.alice.id, True)
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_priority_watch_alert_title(self):
        self.storage.set_watch_priority(self.watch_id, self.alice.id, True)
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.assertTrue(self.titles()[0].startswith("🚨 "))
        self.assertTrue(self.titles()[0].endswith(" 🚨"))
        self.assertIn("Seat open", self.titles()[0])

    def test_priority_notify_crash_still_updates_last_checked(self):
        """Old bug: emoji Title raised mid-notify and froze Checked forever."""
        self.storage.set_watch_priority(self.watch_id, self.alice.id, True)
        self.client.sections = [make_section(registered=25, total=26)]

        class BoomDelivery(FakeDelivery):
            def notify_seat_open(self, *args, **kwargs):
                raise UnicodeEncodeError(
                    "latin-1", "🚨", 0, 1, "ordinal not in range(256)"
                )

        boom = Poller(
            self.storage,
            self.client,
            delivery_factory=lambda: BoomDelivery(self.storage),
        )
        boom.poll_once()
        watches = self.storage.list_watches_for_user(self.alice.id)
        self.assertIsNotNone(watches[0].last_checked)
        self.assertTrue(watches[0].is_open)

    def test_disabled_user_not_notified(self):
        self.storage.set_user_disabled(self.alice.id, True)
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_unconfigured_user_gets_alert_after_setting_topic(self):
        self.storage.update_user_notify_settings(
            self.alice.id, ntfy_topic="", alert_email="",
            reminder_interval_seconds=900)
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        # Seat is still open when the user finally configures ntfy
        self.storage.update_user_notify_settings(
            self.alice.id, ntfy_topic="alice-topic", alert_email="",
            reminder_interval_seconds=900)
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)

    def test_reminder_sent_after_interval(self):
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        self.poller.poll_once()  # too soon for a reminder
        self.assertEqual(len(FakeDelivery.sent), 1)
        with closing(sqlite3.connect(self.storage.db_path)) as conn, conn:
            conn.execute(
                "UPDATE watches SET last_notified_open = ?",
                ((datetime.now(timezone.utc) - timedelta(seconds=1000))
                 .isoformat(),),
            )
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 2)
        self.assertIn("Still open", self.titles()[1])

    def test_cancelled_alert_once(self):
        self.client.sections = [make_section(registered=26, total=26)]
        self.poller.poll_once()
        self.client.sections = [make_section(cancelled=True)]
        self.poller.poll_once()
        self.poller.poll_once()
        cancelled = [t for t in self.titles() if "cancelled" in t]
        self.assertEqual(len(cancelled), 1)

    def test_d_clearance_to_r_alert_once_when_enabled(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

        self.client.recheck_calls = 0
        self.client.sections = [make_section(d_clearance=False)]
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent,
            [("alice-topic", "D-clearance removed: ECON-203")],
        )
        self.assertEqual(self.client.recheck_calls, 1)
        self.assertFalse(
            self.storage.list_watches_for_user(self.alice.id)[0].has_d_clearance
        )

        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)

        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()
        self.client.sections = [make_section(d_clearance=False)]
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 2)

    def test_d_clearance_alert_is_opt_in_per_watcher(self):
        bob = self.storage.create_user("bob", "password123")
        self.storage.update_user_notify_settings(
            bob.id,
            ntfy_topic="bob-topic",
            alert_email="",
            reminder_interval_seconds=900,
        )
        self.storage.add_watch(bob.id, 20263, "ECON-203", "26028")
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )

        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()
        self.client.sections = [make_section(d_clearance=False)]
        self.poller.poll_once()

        self.assertEqual(
            FakeDelivery.sent,
            [("alice-topic", "D-clearance removed: ECON-203")],
        )

    def test_first_check_establishes_d_clearance_baseline(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.client.sections = [make_section(d_clearance=False)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_d_clearance_recheck_skips_unconfirmed_change(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()

        self.client.sections = [make_section(d_clearance=False)]
        self.client.recheck_sections = [make_section(d_clearance=True)]
        self.poller.poll_once()

        self.assertEqual(FakeDelivery.sent, [])
        self.assertTrue(
            self.storage.list_watches_for_user(self.alice.id)[0].has_d_clearance
        )

    def test_d_clearance_recheck_failure_keeps_prior_clearance(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()

        self.client.sections = [make_section(d_clearance=False)]
        self.client.recheck_fail = True
        self.poller.poll_once()

        self.assertEqual(FakeDelivery.sent, [])
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertTrue(watch.has_d_clearance)
        watcher = self.storage.watchers_for_section(watch.section_ref)[0]
        self.assertFalse(watcher.d_clearance_alert_pending)

        self.client.recheck_fail = False
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent,
            [("alice-topic", "D-clearance removed: ECON-203")],
        )
        self.assertFalse(
            self.storage.list_watches_for_user(self.alice.id)[0].has_d_clearance
        )

    def test_d_clearance_failed_notify_retries_next_poll(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()

        class FailOnceDelivery(FakeDelivery):
            attempts = 0

            def notify_d_clearance_removed(self, watcher, section, term_code):
                FailOnceDelivery.attempts += 1
                if FailOnceDelivery.attempts == 1:
                    return NotifyResult(False, "ntfy timeout")
                return super().notify_d_clearance_removed(
                    watcher, section, term_code
                )

        FailOnceDelivery.attempts = 0
        failing = Poller(
            self.storage,
            self.client,
            delivery_factory=lambda: FailOnceDelivery(self.storage),
        )
        self.client.sections = [make_section(d_clearance=False)]
        failing.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.has_d_clearance)
        self.assertTrue(
            self.storage.watchers_for_section(watch.section_ref)[0]
            .d_clearance_alert_pending
        )

        failing.poll_once()
        self.assertEqual(
            FakeDelivery.sent,
            [("alice-topic", "D-clearance removed: ECON-203")],
        )
        self.assertFalse(
            self.storage.watchers_for_section(watch.section_ref)[0]
            .d_clearance_alert_pending
        )

    def test_d_clearance_paused_queues_until_resume(self):
        self.storage.set_watch_d_clearance_alert(
            self.watch_id, self.alice.id, True
        )
        self.storage.set_watch_paused(self.watch_id, self.alice.id, True)
        self.client.sections = [make_section(d_clearance=True)]
        self.poller.poll_once()

        self.client.sections = [make_section(d_clearance=False)]
        self.poller._tried_at.clear()  # two minutes later: all paused
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        watch = self.storage.list_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.has_d_clearance)
        self.assertTrue(
            self.storage.watchers_for_section(watch.section_ref)[0]
            .d_clearance_alert_pending
        )

        self.storage.set_watch_paused(self.watch_id, self.alice.id, False)
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent,
            [("alice-topic", "D-clearance removed: ECON-203")],
        )
        self.assertFalse(
            self.storage.watchers_for_section(watch.section_ref)[0]
            .d_clearance_alert_pending
        )

    def test_api_error_logged_and_backoff(self):
        self.client.fail = True
        self.poller.poll_once()
        self.assertEqual(self.poller._error_backoff, 1)
        self.assertGreaterEqual(self.storage.count_events(level="error"), 1)
        self.client.fail = False
        self.poller.poll_once()
        self.assertEqual(self.poller._error_backoff, 0)

    def test_batches_one_call_per_course(self):
        self.storage.add_watch(self.alice.id, 20263, "ECON-203", "26030")
        self.client.sections = [
            make_section("26028", 26, 26),
            make_section("26030", 30, 30),
        ]
        self.client.calls = 0
        self.poller.poll_once()
        self.assertEqual(self.client.calls, 1)

    def test_poll_records_stats(self):
        self.poller.poll_once()
        totals = self.storage.stats_since(1)
        self.assertEqual(totals["polls"], 1)
        self.assertEqual(totals["api_calls"], 1)

    def test_poll_interval_floor(self):
        self.storage.set_setting("poll_interval_seconds", "1")
        self.assertGreaterEqual(self.poller._poll_interval(), 15)
        self.storage.set_setting("poll_interval_seconds", "garbage")
        self.assertGreaterEqual(self.poller._poll_interval(), 15)

    def test_missing_section_logged_once(self):
        self.client.sections = [make_section("99999")]
        self.poller.poll_once()
        self.poller.poll_once()
        warnings = self.storage.count_events(level="warning", category="poll")
        self.assertEqual(warnings, 1)

    def test_email_alert_when_smtp_configured(self):
        self.storage.update_user_notify_settings(
            self.alice.id,
            ntfy_topic="",
            alert_email="alice@example.com",
            reminder_interval_seconds=900,
        )
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="secret",
        )
        self.client.sections = [make_section(registered=25, total=26)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [("alice@example.com", "Seat open: ECON-203 (1 left)")])


class WebTestCase(StorageTestCase):
    def setUp(self):
        super().setUp()
        self.usc = FakeUSCClient()
        self.poller = Poller(
            self.storage,
            self.usc,
            delivery_factory=lambda: FakeDelivery(self.storage),
        )
        app = create_app(storage=self.storage, poller=self.poller,
                         usc_client=self.usc, start_poller=False)
        app.config["TESTING"] = True
        self.app = app
        self.client = app.test_client()

    def csrf(self):
        with self.client.session_transaction() as sess:
            return sess.get("csrf_token", "")

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        if "csrf_token" not in data:
            self.client.get("/login")  # ensure token exists
            data["csrf_token"] = self.csrf()
        return self.client.post(url, data=data, **kwargs)

    def register(self, username="alice", password="password123", email=None):
        if email is None:
            email = f"{username}@example.com"
        return self.post("/register", data={
            "username": username, "email": email, "password": password,
            "confirm_password": password}, follow_redirects=True)

    def login(self, username="alice", password="password123"):
        return self.post("/login", data={
            "username": username, "password": password},
            follow_redirects=True)

    def logout(self):
        return self.post("/logout", follow_redirects=True)


class TestAuth(WebTestCase):
    def test_login_required_redirect(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_first_user_becomes_admin(self):
        self.register("alice")
        user = self.storage.get_user_by_username("alice")
        self.assertTrue(user.is_admin)
        self.assertTrue(user.is_root_admin)
        self.assertEqual(user.tier, "root")

    def test_second_user_not_admin(self):
        self.register("alice")
        self.logout()
        self.register("bob")
        bob = self.storage.get_user_by_username("bob")
        self.assertFalse(bob.is_admin)
        self.assertFalse(bob.is_root_admin)

    def test_bad_username_rejected(self):
        response = self.register("a b!")
        self.assertIn(b"Usernames are", response.data)
        self.assertEqual(self.storage.count_users(), 0)

    def test_short_password_rejected(self):
        response = self.register("alice", "short")
        self.assertIn(b"at least 8 characters", response.data)

    def test_duplicate_username_rejected(self):
        self.register("alice")
        self.logout()
        response = self.register("ALICE")
        self.assertIn(b"taken", response.data)

    def test_wrong_password(self):
        self.register("alice")
        self.logout()
        response = self.login("alice", "wrong-password")
        self.assertIn(b"Incorrect username or password", response.data)

    def test_login_rate_limited(self):
        self.register("alice")
        self.logout()
        for _ in range(10):
            self.login("alice", "wrong-password")
        response = self.login("alice", "password123")
        self.assertIn(b"Too many attempts", response.data)

    def test_csrf_required(self):
        self.register("alice")
        response = self.client.post("/watch/add", data={
            "term_code": "20263", "course_code": "ECON-203",
            "section_id": "26028"})
        self.assertEqual(response.status_code, 400)

    def test_disabled_user_cannot_login(self):
        self.register("alice")
        self.logout()
        self.register("bob")
        self.logout()
        self.storage.set_user_disabled(
            self.storage.get_user_by_username("bob").id, True)
        response = self.login("bob")
        self.assertIn(b"disabled", response.data)

    def test_registration_can_be_closed(self):
        self.register("alice")
        self.logout()
        self.storage.set_setting("registration_open", "0")
        response = self.client.get("/register", follow_redirects=True)
        self.assertIn(b"Registration is currently closed", response.data)

    def test_open_redirect_blocked(self):
        self.register("alice")
        self.logout()
        response = self.post("/login?next=//evil.example.com", data={
            "username": "alice", "password": "password123"})
        self.assertEqual(response.headers["Location"], "/")


class TestWatchRoutes(WebTestCase):
    def setUp(self):
        super().setUp()
        self.register("alice")

    def test_add_and_remove_watch(self):
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "ECON-203",
            "section_id": "26028"}, follow_redirects=True)
        self.assertIn(b"Watching ECON-203", response.data)

        user = self.storage.get_user_by_username("alice")
        watch = self.storage.list_watches_for_user(user.id)[0]
        # Snapshot seeded state immediately (no "Checking..." limbo)
        self.assertIsNotNone(watch.registered_seats)

        response = self.post(f"/watch/{watch.id}/remove",
                             follow_redirects=True)
        self.assertIn(b"Watch removed", response.data)

    def test_remove_all_watches(self):
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.storage.add_watch(user.id, 20263, "BUAD-280", "11111")
        response = self.post("/watch/remove-all", follow_redirects=True)
        self.assertIn(b"Removed 2 watches", response.data)
        self.assertEqual(len(self.storage.list_watches_for_user(user.id)), 0)

    def test_remove_class_watches(self):
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26030")
        self.storage.add_watch(user.id, 20263, "BUAD-280", "11111")
        response = self.post("/watch/remove-class", data={
            "term_code": "20263",
            "course_code": "ECON-203",
        }, follow_redirects=True)
        self.assertIn(b"Removed 2 watches", response.data)
        self.assertIn(b"ECON-203", response.data)
        remaining = self.storage.list_watches_for_user(user.id)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].course_code, "BUAD-280")

    def test_remove_all_requires_csrf(self):
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        response = self.client.post("/watch/remove-all", follow_redirects=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.storage.list_watches_for_user(user.id)), 1)

    def test_dashboard_groups_by_class(self):
        self.storage.set_setting("hide_ratings", "0")
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(
            user.id,
            20263,
            "ECON-203",
            "26028",
            snapshot=make_section(
                section_id="26028",
                registered=26,
                total=26,
            ),
        )
        self.storage.add_watch(user.id, 20263, "ECON-203", "26030")
        from usc_alarm.rmp import ProfessorRating

        self.app.rmp_client.cached_professor = lambda name: (
            ProfessorRating(
                name=name,
                department="Economics",
                overall_rating=4.1,
                difficulty_rating=3.0,
                would_take_again_pct=70.0,
                total_ratings=9,
                profile_url="https://www.ratemyprofessors.com/professor/99",
                school="University of Southern California",
                legacy_id=99,
                cached=True,
                fetched_at="2026-07-23T00:00:00+00:00",
            )
            if name == "Test Instructor"
            else None
        )
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"watch-stack", response.data)
        self.assertIn(b"panel-toggle", response.data)
        self.assertIn(b"Remove all", response.data)
        self.assertIn(b"Remove class", response.data)
        self.assertIn("Alert D → R".encode(), response.data)
        self.assertIn(b"<th>Instructor</th>", response.data)
        self.assertIn(b"<th>Schedule</th>", response.data)
        self.assertIn("MW 8:00am–9:20am".encode(), response.data)
        self.assertIn(b"Test Instructor", response.data)
        self.assertIn(b"RMP 4.1/5", response.data)
        # Nested watch toggles must share the same flex row styles as Admin.
        self.assertIn(b".panel-head > .panel-toggle", response.data)
        # Watch cards stay text-only — no topic icons in the list.
        watch_html = response.data.split(b'id="watch-list"', 1)[1].split(b"</div>", 1)[0]
        self.assertNotIn(b"channel-head", watch_html)
        self.assertNotIn(b"channel-icon", watch_html)

    def test_dashboard_shows_schedule_after_poll_update(self):
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26030")
        watch = self.storage.list_watches_for_user(user.id)[0]
        self.assertEqual(watch.schedule_text, "")
        self.storage.update_tracked_state(
            watch.section_ref,
            course_name="ECON 203",
            registered_seats=26,
            total_seats=26,
            is_cancelled=False,
            is_open=False,
            schedule_text="TTh 10:00am–11:20am",
        )
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("TTh 10:00am–11:20am".encode(), response.data)

    def test_lookup_shows_remove_for_watched_section(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        response = self.client.get(
            "/lookup?term_code=20263&course_code=ECON-203")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b">Remove</button>", response.data)
        self.assertIn(
            f"/watch/{watch_id}/remove".encode(), response.data)

        response = self.post(
            f"/watch/{watch_id}/remove",
            data={"next": "/lookup?term_code=20263&course_code=ECON-203"},
            follow_redirects=True,
        )
        self.assertIn(b"Watch removed", response.data)
        self.assertIn(b">Watch</button>", response.data)
        self.assertEqual(self.storage.count_watched_sections(user.id), 0)

    def test_lookup_filters_by_professor_and_section(self):
        self.usc.sections = [
            SectionInfo(
                section_id="26028", course_code="ECON-203",
                course_name="ECON 203", registered_seats=26, total_seats=26,
                is_cancelled=False, is_full=True, link_code="B",
                section_type="Lecture", schedule_text="MW",
                units="4.0", instructors=["Lee Example"], has_d_clearance=False,
            ),
            SectionInfo(
                section_id="26030", course_code="ECON-203",
                course_name="ECON 203", registered_seats=10, total_seats=26,
                is_cancelled=False, is_full=False, link_code="A",
                section_type="Lecture", schedule_text="TTh",
                units="4.0", instructors=["John Smith"], has_d_clearance=False,
            ),
        ]
        response = self.post("/lookup", data={
            "term_code": "20263",
            "course_code": "ECON 203",
            "instructor_query": "example lee",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<span class="mono">26028</span>', response.data)
        self.assertNotIn(b'<span class="mono">26030</span>', response.data)
        self.assertIn(b"1 of 2 section", response.data)

        response = self.post("/lookup", data={
            "term_code": "20263",
            "course_code": "ECON-203",
            "section_query": "26030",
            "instructor_query": "smith",
        })
        self.assertIn(b'<span class="mono">26030</span>', response.data)
        self.assertNotIn(b'<span class="mono">26028</span>', response.data)

    def test_watch_all_respects_filters(self):
        self.usc.sections = [
            SectionInfo(
                section_id="26028", course_code="ECON-203",
                course_name="ECON 203", registered_seats=26, total_seats=26,
                is_cancelled=False, is_full=True, link_code="B",
                section_type="Lecture", schedule_text="MW",
                units="4.0", instructors=["Lee Example"], has_d_clearance=False,
            ),
            SectionInfo(
                section_id="26030", course_code="ECON-203",
                course_name="ECON 203", registered_seats=10, total_seats=26,
                is_cancelled=False, is_full=False, link_code="A",
                section_type="Lecture", schedule_text="TTh",
                units="4.0", instructors=["John Smith"], has_d_clearance=False,
            ),
        ]
        response = self.post("/watch/add-all", data={
            "term_code": "20263",
            "course_code": "ECON-203",
            "instructor_query": "example",
        }, follow_redirects=True)
        self.assertIn(b"Watching 1 section(s)", response.data)
        user = self.storage.get_user_by_username("alice")
        watches = self.storage.list_watches_for_user(user.id)
        self.assertEqual([w.section_id for w in watches], ["26028"])

    def test_duplicate_watch_flash(self):
        data = {"term_code": "20263", "course_code": "ECON-203",
                "section_id": "26028"}
        self.post("/watch/add", data=data)
        response = self.post("/watch/add", data=data, follow_redirects=True)
        self.assertIn(b"already watching", response.data)

    def test_cannot_remove_other_users_watch(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.logout()
        self.register("bob")
        response = self.post(f"/watch/{watch_id}/remove",
                             follow_redirects=True)
        self.assertIn(b"Watch not found", response.data)
        self.assertEqual(len(self.storage.list_watches_for_user(user.id)), 1)

    def test_watch_all_adds_and_skips(self):
        self.usc.sections = [
            make_section("26028"),
            make_section("26030"),
            make_section("26032", cancelled=True),
        ]
        user = self.storage.get_user_by_username("alice")
        self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        response = self.post("/watch/add-all", data={
            "term_code": "20263", "course_code": "ECON-203"},
            follow_redirects=True)
        self.assertIn(b"Watching 1 section(s)", response.data)
        self.assertIn(b"Skipped 1 cancelled", response.data)

    def _register_basic_user(self, username="cara"):
        """Second account => non-admin, defaults to the basic tier."""
        self.logout()
        self.register(username)
        return self.storage.get_user_by_username(username)

    def test_section_limit_enforced_for_basic(self):
        user = self._register_basic_user()
        self.assertEqual(user.permission_level, "basic")
        # Fill all 25 section slots (limit counts sections, not courses).
        for i in range(25):
            self.storage.add_watch(user.id, 20263, f"ECON-{100 + i}", "1")
        self.usc.sections = [make_section("77777", course_code="MATH-125")]
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "MATH-125",
            "section_id": "77777"}, follow_redirects=True)
        self.assertIn(b"Section limit reached", response.data)
        self.assertEqual(self.storage.count_watched_sections(user.id), 25)

    def test_section_limit_blocks_extra_section_of_watched_course(self):
        user = self._register_basic_user()
        for i in range(25):
            self.storage.add_watch(user.id, 20263, f"ECON-{100 + i}", "1")
        # At the section limit, another section of an already-watched course
        # is also blocked.
        self.usc.sections = [make_section("88888", course_code="ECON-100")]
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "ECON-100",
            "section_id": "88888"}, follow_redirects=True)
        self.assertIn(b"Section limit reached", response.data)
        self.assertEqual(self.storage.count_watched_sections(user.id), 25)

    def test_expanded_user_gets_higher_limit(self):
        user = self._register_basic_user()
        self.storage.set_user_permission_level(user.id, "expanded")
        user = self.storage.get_user(user.id)
        self.assertEqual(user.effective_section_limit, 150)
        self.assertEqual(user.course_limit, 150)
        for i in range(25):
            self.storage.add_watch(user.id, 20263, f"ECON-{100 + i}", "1")
        self.usc.sections = [make_section("77777", course_code="MATH-125")]
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "MATH-125",
            "section_id": "77777"}, follow_redirects=True)
        self.assertIn(b"Watching MATH-125", response.data)

    def test_expanded_settings_shows_150(self):
        user = self._register_basic_user()
        self.storage.set_user_permission_level(user.id, "expanded")
        response = self.client.get("/settings")
        self.assertIn(b"Watching", response.data)
        self.assertIn(b"of", response.data)
        self.assertIn(b"150", response.data)
        self.assertIn(b"Expanded", response.data)

    def test_basic_user_cannot_set_own_limit(self):
        user = self._register_basic_user()
        response = self.post("/settings", data={
            "form": "capacity", "section_limit": "100"},
            follow_redirects=True)
        self.assertIn(b"Only admins can change section capacity", response.data)
        self.assertEqual(
            self.storage.get_user(user.id).effective_section_limit, 25)

    def test_admin_can_raise_basic_limit_without_expanding(self):
        user = self._register_basic_user()
        self.storage.set_user_section_limit(user.id, 30)
        user = self.storage.get_user(user.id)
        self.assertEqual(user.permission_level, "basic")
        self.assertEqual(user.effective_section_limit, 30)
        for i in range(30):
            self.storage.add_watch(user.id, 20263, f"ECON-{100 + i}", "1")
        self.usc.sections = [make_section("77777", course_code="MATH-125")]
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "MATH-125",
            "section_id": "77777"}, follow_redirects=True)
        self.assertIn(b"Section limit reached (30 sections", response.data)

    def test_expanded_user_cannot_set_own_limit(self):
        user = self._register_basic_user()
        self.storage.set_user_permission_level(user.id, "expanded")
        response = self.post("/settings", data={
            "form": "capacity", "section_limit": "50"},
            follow_redirects=True)
        self.assertIn(b"Only admins can change section capacity", response.data)
        self.assertEqual(
            self.storage.get_user(user.id).effective_section_limit, 150)
        self.assertFalse(self.storage.get_user(user.id).can_set_own_limit)

    def test_expanded_limit_capped_at_150(self):
        user = self._register_basic_user()
        self.storage.set_user_permission_level(user.id, "expanded")
        self.storage.set_user_section_limit(user.id, 500)
        user = self.storage.get_user(user.id)
        self.assertEqual(user.course_limit, 150)
        self.assertEqual(user.effective_section_limit, 150)

    def test_admin_can_set_unlimited_in_settings(self):
        admin = self.storage.get_user_by_username("alice")
        self.assertTrue(admin.is_admin)
        response = self.post("/settings", data={
            "form": "capacity", "no_limit": "1"},
            follow_redirects=True)
        self.assertIn(b"unlimited", response.data)
        admin = self.storage.get_user(admin.id)
        self.assertTrue(admin.has_unlimited_sections)
        self.assertIsNone(admin.effective_section_limit)

        # Unlimited admin can add past the old default.
        for i in range(30):
            self.storage.add_watch(admin.id, 20263, f"ECON-{100 + i}", "1")
        self.usc.sections = [make_section("77777", course_code="MATH-125")]
        response = self.post("/watch/add", data={
            "term_code": "20263", "course_code": "MATH-125",
            "section_id": "77777"}, follow_redirects=True)
        self.assertIn(b"Watching MATH-125", response.data)

    def test_admin_can_grant_basic_user_unlimited(self):
        user = self._register_basic_user()
        self.logout()
        self.login("alice")
        self.post(
            f"/admin/users/{user.id}/permissions",
            data={"permission_level": "basic", "no_limit": "1"},
        )
        user = self.storage.get_user(user.id)
        self.assertTrue(user.has_unlimited_sections)
        self.assertIsNone(user.effective_section_limit)

    def test_expanded_cannot_be_unlimited(self):
        user = self._register_basic_user()
        self.storage.set_user_permission_level(user.id, "expanded")
        self.storage.set_user_section_limit(user.id, 0)
        user = self.storage.get_user(user.id)
        self.assertEqual(user.course_limit, 150)
        self.assertEqual(user.effective_section_limit, 150)

    def test_toggle_pause(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.post(f"/watch/{watch_id}/toggle-pause")
        self.assertTrue(self.storage.list_watches_for_user(user.id)[0].paused)

    def test_toggle_priority(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        self.post(f"/watch/{watch_id}/toggle-priority")
        self.assertTrue(self.storage.list_watches_for_user(user.id)[0].priority)
        self.post(f"/watch/{watch_id}/toggle-priority")
        self.assertFalse(self.storage.list_watches_for_user(user.id)[0].priority)

    def test_toggle_d_clearance_alert(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(
            user.id,
            20263,
            "ECON-203",
            "26028",
            snapshot=make_section(d_clearance=True),
        )
        response = self.post(
            f"/watch/{watch_id}/toggle-d-clearance-alert",
            follow_redirects=True,
        )
        self.assertIn("D → R alerts on".encode(), response.data)
        watch = self.storage.get_watch(watch_id)
        self.assertTrue(watch.alert_on_d_clearance_removal)
        self.assertIn("D → R on".encode(), response.data)
        self.assertIn(b'class="badge clearance"', response.data)

        self.post(f"/watch/{watch_id}/toggle-d-clearance-alert")
        self.assertFalse(
            self.storage.get_watch(watch_id).alert_on_d_clearance_removal
        )

    def test_bad_term_code_no_500(self):
        response = self.post("/watch/add", data={
            "term_code": "garbage", "course_code": "ECON-203",
            "section_id": "26028"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)

    def test_api_status(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(
            user.id,
            20263,
            "ECON-203",
            "26028",
            snapshot=make_section(d_clearance=True),
        )
        self.storage.set_watch_d_clearance_alert(watch_id, user.id, True)
        response = self.client.get("/api/status")
        data = response.get_json()
        self.assertEqual(len(data["watches"]), 1)
        self.assertEqual(data["watches"][0]["course_code"], "ECON-203")
        self.assertTrue(data["watches"][0]["has_d_clearance"])
        self.assertTrue(
            data["watches"][0]["alert_on_d_clearance_removal"]
        )

    def test_customize_class_and_section_copy(self):
        user = self.storage.get_user_by_username("alice")
        watch_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26028")
        sibling_id = self.storage.add_watch(user.id, 20263, "ECON-203", "26030")
        response = self.post("/watch/customize-class", data={
            "term_code": "20263",
            "course_code": "ECON-203",
            "part": "subject",
            "message": "Grab it",
        }, follow_redirects=True)
        self.assertIn(b"Saved class subject", response.data)
        self.post("/watch/customize-class", data={
            "term_code": "20263",
            "course_code": "ECON-203",
            "part": "body",
            "message": "Lecture waitlist",
        })
        self.post(f"/watch/{watch_id}/customize", data={
            "part": "subject",
            "message": "Section only",
        })
        first = self.storage.get_watch(watch_id)
        sibling = self.storage.get_watch(sibling_id)
        self.assertEqual(first.resolved_custom_subject, "Section only")
        self.assertEqual(sibling.resolved_custom_subject, "Grab it")
        self.assertEqual(first.resolved_custom_body, "Lecture waitlist")
        self.post(f"/watch/{watch_id}/customize", data={
            "part": "subject",
            "clear": "1",
        })
        first = self.storage.get_watch(watch_id)
        self.assertEqual(first.resolved_custom_subject, "Grab it")


class TestSettings(WebTestCase):
    def setUp(self):
        super().setUp()
        self.register("alice")

    def test_save_notification_settings(self):
        self.post("/settings", data={
            "form": "email", "alert_email": "alice@example.com"})
        self.post("/settings", data={
            "form": "ntfy", "ntfy_topic": "my-topic-123"})
        self.post("/settings", data={
            "form": "reminders", "reminder_interval_seconds": "300"})
        user = self.storage.get_user_by_username("alice")
        self.assertEqual(user.ntfy_topic, "my-topic-123")
        self.assertEqual(user.alert_email, "alice@example.com")
        self.assertEqual(user.reminder_interval_seconds, 300)

    def test_invalid_topic_rejected(self):
        response = self.post("/settings", data={
            "form": "ntfy", "ntfy_topic": "bad topic!"},
            follow_redirects=True)
        self.assertIn(b"Topics can only contain", response.data)
        self.assertEqual(
            self.storage.get_user_by_username("alice").ntfy_topic, "")

    def test_settings_shows_ntfy_suggest_button(self):
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"suggest-ntfy-topic", response.data)
        self.assertIn(b"Suggest a secure one", response.data)

    def test_invalid_email_rejected(self):
        self.storage.set_smtp_config(
            host="smtp.gmail.com",
            port=587,
            user="sender@gmail.com",
            from_addr="sender@gmail.com",
            password="secret",
        )
        response = self.post("/settings", data={
            "form": "email", "alert_email": "not-an-email"},
            follow_redirects=True)
        self.assertIn(b"valid email", response.data)

    def test_change_password(self):
        self.post("/settings", data={
            "form": "password", "current_password": "password123",
            "new_password": "newpassword1", "confirm_password": "newpassword1"})
        self.assertIsNotNone(
            self.storage.verify_credentials("alice", "newpassword1"))

    def test_change_password_wrong_current(self):
        response = self.post("/settings", data={
            "form": "password", "current_password": "wrong",
            "new_password": "newpassword1",
            "confirm_password": "newpassword1"}, follow_redirects=True)
        self.assertIn(b"Current password is incorrect", response.data)


class TestEmailVerificationWeb(WebTestCase):
    def configure_smtp(self):
        self.storage.set_smtp_config(
            host="smtp.gmail.com", port=587, user="s@gmail.com",
            from_addr="s@gmail.com", password="secret")

    def register_with_code(self, username="alice"):
        """Register with SMTP configured; returns the emailed OTP code."""
        sent = {}

        def fake_send(_self, to_email, code, minutes_valid):
            sent["to"] = to_email
            sent["code"] = code
            return NotifyResult(True, "ok")

        with mock.patch.object(AlertDelivery, "send_verification_code",
                               fake_send):
            response = self.register(username)
        return response, sent

    def test_register_without_email_rejected(self):
        response = self.post("/register", data={
            "username": "alice", "password": "password123",
            "confirm_password": "password123"}, follow_redirects=True)
        self.assertIn(b"valid email", response.data)
        self.assertEqual(self.storage.count_users(), 0)

    def test_register_stores_email_unverified(self):
        self.register("alice")  # SMTP not configured: no code sent
        user = self.storage.get_user_by_username("alice")
        self.assertEqual(user.alert_email, "alice@example.com")
        self.assertFalse(user.email_verified)

    def test_register_sends_code_and_verifies(self):
        self.configure_smtp()
        response, sent = self.register_with_code()
        self.assertEqual(sent["to"], "alice@example.com")
        self.assertIn(b"verification code", response.data.lower())

        response = self.post("/verify-email", data={"code": sent["code"]},
                             follow_redirects=True)
        self.assertIn(b"Email verified", response.data)
        self.assertTrue(
            self.storage.get_user_by_username("alice").email_verified)

    def test_wrong_code_shows_error(self):
        self.configure_smtp()
        _, sent = self.register_with_code()
        wrong = "000000" if sent["code"] != "000000" else "111111"
        response = self.post("/verify-email", data={"code": wrong},
                             follow_redirects=True)
        self.assertIn(b"isn&#39;t right", response.data)
        self.assertFalse(
            self.storage.get_user_by_username("alice").email_verified)

    def test_resend_respects_cooldown(self):
        self.configure_smtp()
        self.register_with_code()
        with mock.patch.object(
            AlertDelivery, "send_verification_code",
            return_value=NotifyResult(True, "ok"),
        ):
            response = self.post("/verify-email/resend", follow_redirects=True)
        self.assertIn(b"sent recently", response.data)

    def test_verify_page_redirects_when_already_verified(self):
        self.configure_smtp()
        _, sent = self.register_with_code()
        self.post("/verify-email", data={"code": sent["code"]})
        response = self.client.get("/verify-email", follow_redirects=True)
        self.assertIn(b"already verified", response.data)

    def test_changing_email_in_settings_requires_reverification(self):
        self.configure_smtp()
        _, sent = self.register_with_code()
        self.post("/verify-email", data={"code": sent["code"]})

        with mock.patch.object(
            AlertDelivery, "send_verification_code",
            return_value=NotifyResult(True, "ok"),
        ) as sender:
            response = self.post("/settings", data={
                "form": "email", "alert_email": "new@example.com"})
        user = self.storage.get_user_by_username("alice")
        self.assertEqual(user.alert_email, "new@example.com")
        self.assertFalse(user.email_verified)
        self.assertTrue(sender.called)
        self.assertIn("/verify-email", response.headers["Location"])

    def test_settings_requires_email(self):
        self.register("alice")
        response = self.post("/settings", data={
            "form": "email", "alert_email": ""}, follow_redirects=True)
        self.assertIn(b"valid email address is required", response.data)
        self.assertEqual(
            self.storage.get_user_by_username("alice").alert_email,
            "alice@example.com")


class TestAdmin(WebTestCase):
    def setUp(self):
        super().setUp()
        self.register("admin")  # first user => admin
        self.logout()
        self.register("bob")
        self.logout()
        self.login("admin")

    def test_non_admin_forbidden(self):
        self.logout()
        self.login("bob")
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.client.get("/admin/logs").status_code, 403)

    def test_activity_list_shortens_raw_network_errors(self) -> None:
        raw = (
            "USC API error for BUAD-306 (term 20271): Failed after 1 attempt: "
            "HTTPSConnectionPool(host='classes.usc.edu', port=443): "
        )
        self.assertEqual(
            _plain_error(raw + "Read timed out. (read timeout=8)"),
            "USC API error for BUAD-306 (term 20271): USC took too long to answer",
        )
        self.assertEqual(
            _plain_error(raw + "Max retries exceeded"),
            "USC API error for BUAD-306 (term 20271): couldn't reach USC",
        )
        self.assertEqual(_plain_error("Signed in."), "Signed in.")

    def test_admin_page_renders(self):
        response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"bob", response.data)
        self.assertIn(b"Checks in the last 24 hours", response.data)
        self.assertIn(b'data-panel="admin-accounts"', response.data)
        self.assertIn(b'data-panel="admin-recent"', response.data)
        self.assertIn(b'data-panel="admin-smtp"', response.data)
        self.assertIn(b"panel-stack", response.data)
        self.assertNotIn(b"Always open", response.data)
        accounts_pos = response.data.find(b'data-panel="admin-accounts"')
        poll_pos = response.data.find(b'data-panel="admin-poll-activity"')
        self.assertLess(accounts_pos, poll_pos)

    def test_toggle_admin_and_disable(self):
        bob = self.storage.get_user_by_username("bob")
        self.post(f"/admin/users/{bob.id}", data={"action": "toggle-admin"})
        self.assertTrue(self.storage.get_user(bob.id).is_admin)
        self.post(f"/admin/users/{bob.id}", data={"action": "toggle-disabled"})
        self.assertTrue(self.storage.get_user(bob.id).is_disabled)

    def test_root_admin_cannot_be_revoked_or_deleted(self):
        admin = self.storage.get_user_by_username("admin")
        self.assertTrue(admin.is_root_admin)
        # Promote bob, then try (as bob) to touch the root admin.
        bob = self.storage.get_user_by_username("bob")
        self.post(f"/admin/users/{bob.id}", data={"action": "toggle-admin"})
        self.logout()
        self.login("bob")
        response = self.post(
            f"/admin/users/{admin.id}",
            data={"action": "toggle-admin"},
            follow_redirects=True,
        )
        self.assertIn(b"can&#39;t change the Root Admin", response.data)
        self.assertTrue(self.storage.get_user(admin.id).is_admin)
        self.assertTrue(self.storage.get_user(admin.id).is_root_admin)

        response = self.post(
            f"/admin/users/{admin.id}",
            data={"action": "delete"},
            follow_redirects=True,
        )
        self.assertIn(b"can&#39;t change the Root Admin", response.data)
        self.assertIsNotNone(self.storage.get_user(admin.id))

        # Regular admins also cannot reset Root Admin's password.
        old_hash = self.storage.verify_credentials("admin", "password123")
        self.assertIsNotNone(old_hash)
        response = self.post(
            f"/admin/users/{admin.id}",
            data={"action": "reset-password"},
            follow_redirects=True,
        )
        self.assertIn(b"can&#39;t change the Root Admin", response.data)
        self.assertIsNotNone(
            self.storage.verify_credentials("admin", "password123"))

        # Regular admins cannot edit Root Admin capacity either.
        response = self.post(
            f"/admin/users/{admin.id}/permissions",
            data={"no_limit": "1"},
            follow_redirects=True,
        )
        self.assertIn(b"can&#39;t change the Root Admin", response.data)

        # Accounts page shows no action controls for Root Admin.
        response = self.client.get("/admin")
        self.assertIn(b"protected", response.data)

        # Normal admin also cannot promote others.
        cara_id = self.storage.create_user("cara", "password123").id
        response = self.post(
            f"/admin/users/{cara_id}",
            data={"action": "toggle-admin"},
            follow_redirects=True,
        )
        self.assertIn(b"Only the Root Admin", response.data)
        self.assertFalse(self.storage.get_user(cara_id).is_admin)

    def test_cannot_disable_self(self):
        admin = self.storage.get_user_by_username("admin")
        response = self.post(f"/admin/users/{admin.id}",
                             data={"action": "toggle-disabled"},
                             follow_redirects=True)
        self.assertIn(b"can&#39;t modify your own", response.data)
        self.assertFalse(self.storage.get_user(admin.id).is_disabled)

    def test_regular_admin_can_set_own_level_and_demote(self):
        bob = self.storage.get_user_by_username("bob")
        self.post(f"/admin/users/{bob.id}", data={"action": "toggle-admin"})
        self.assertTrue(self.storage.get_user(bob.id).is_admin)
        self.logout()
        self.login("bob")

        # Can change own stored privilege level while still admin.
        response = self.post(
            f"/admin/users/{bob.id}/permissions",
            data={"permission_level": "expanded"},
            follow_redirects=True,
        )
        self.assertIn(b"Updated bob", response.data)
        bob = self.storage.get_user(bob.id)
        self.assertTrue(bob.is_admin)
        self.assertEqual(bob.permission_level, "expanded")

        # Can demote self; lands on the saved privilege level.
        response = self.post(
            f"/admin/users/{bob.id}",
            data={"action": "toggle-admin", "permission_level": "expanded"},
            follow_redirects=True,
        )
        self.assertIn(b"Admin access removed", response.data)
        bob = self.storage.get_user(bob.id)
        self.assertFalse(bob.is_admin)
        self.assertEqual(bob.permission_level, "expanded")
        self.assertEqual(bob.effective_section_limit, 150)
        # Demoted admin loses the admin portal.
        self.assertEqual(self.client.get("/admin").status_code, 403)

    def test_root_admin_cannot_demote_self(self):
        admin = self.storage.get_user_by_username("admin")
        response = self.post(
            f"/admin/users/{admin.id}",
            data={"action": "toggle-admin"},
            follow_redirects=True,
        )
        self.assertIn(b"can&#39;t modify your own", response.data)
        admin = self.storage.get_user(admin.id)
        self.assertTrue(admin.is_admin)
        self.assertTrue(admin.is_root_admin)

    def test_reset_password_flash_contains_new_password(self):
        bob = self.storage.get_user_by_username("bob")
        response = self.post(f"/admin/users/{bob.id}",
                             data={"action": "reset-password"},
                             follow_redirects=True)
        match = re.search(rb"New password for bob: ([^\s<]+)", response.data)
        self.assertIsNotNone(match)
        new_password = match.group(1).decode()
        self.assertIsNotNone(
            self.storage.verify_credentials("bob", new_password))

    def test_delete_user(self):
        bob = self.storage.get_user_by_username("bob")
        self.storage.add_watch(bob.id, 20263, "ECON-203", "26028")
        self.post(f"/admin/users/{bob.id}", data={"action": "delete"})
        self.assertIsNone(self.storage.get_user(bob.id))
        self.assertEqual(self.storage.count_tracked_sections(), 0)

    def test_pause_and_resume_poller(self):
        self.post("/admin/poller", data={"action": "pause"})
        self.assertTrue(self.poller.paused)
        self.post("/admin/poller", data={"action": "resume"})
        self.assertFalse(self.poller.paused)

    def test_set_interval_clamped(self):
        self.post("/admin/poller", data={
            "action": "interval", "poll_interval_seconds": "5"})
        self.assertEqual(
            self.storage.get_setting("poll_interval_seconds"), "15")

    def test_logs_page_with_filters(self):
        self.storage.log_event("error", "poll", "API error for ECON-203")
        response = self.client.get("/admin/logs?level=error&q=ECON")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"API error for ECON-203", response.data)
        response = self.client.get("/admin/logs?level=info&q=no-match-xyz")
        self.assertIn(b"No events match", response.data)

    def test_healthz_open(self):
        self.logout()
        response = self.client.get("/healthz")
        self.assertTrue(response.get_json()["ok"])

    def test_admin_smtp_save_and_password_hidden(self):
        self.post("/admin/smtp", data={
            "smtp_host": "smtp.gmail.com",
            "smtp_port": "587",
            "smtp_user": "sender@gmail.com",
            "smtp_from": "sender@gmail.com",
            "smtp_password": "app-password-secret",
        })
        self.assertTrue(self.storage.smtp_configured())
        response = self.client.get("/admin")
        self.assertNotIn(b"app-password-secret", response.data)
        self.assertIn(b"Password saved on server", response.data)

    def test_admin_smtp_blank_password_keeps_existing(self):
        self.post("/admin/smtp", data={
            "smtp_host": "smtp.gmail.com",
            "smtp_port": "587",
            "smtp_user": "sender@gmail.com",
            "smtp_from": "sender@gmail.com",
            "smtp_password": "first-secret",
        })
        self.post("/admin/smtp", data={
            "smtp_host": "smtp.gmail.com",
            "smtp_port": "587",
            "smtp_user": "sender@gmail.com",
            "smtp_from": "sender@gmail.com",
            "smtp_password": "",
        })
        self.assertEqual(self.storage.get_smtp_config().password, "first-secret")

    def test_approval_toggle_and_queue(self):
        from unittest import mock

        from usc_alarm.notify import NotifyResult
        from usc_alarm.storage import APPROVAL_PENDING

        response = self.client.get("/admin")
        self.assertIn(b"Account approvals", response.data)
        self.post("/admin/approval", data={"action": "enable"})
        self.assertTrue(self.storage.approval_required())

        self.logout()
        self.register("carol")
        carol = self.storage.get_user_by_username("carol")
        self.assertEqual(carol.approval_status, APPROVAL_PENDING)
        response = self.client.get("/", follow_redirects=True)
        self.assertIn(b"Awaiting approval", response.data)
        self.logout()

        self.login("admin")
        response = self.client.get("/admin")
        self.assertIn(b"carol", response.data)
        self.assertIn(b"Pending", response.data)

        sent = []

        def fake_send(_self, to_email, username):
            sent.append(("approved", to_email, username))
            return NotifyResult(True, "ok")

        self.storage.set_smtp_config(
            host="smtp.example.com", port=587, user="a@b.c",
            from_addr="a@b.c", password="secret",
        )
        with mock.patch(
            "usc_alarm.notify.AlertDelivery.send_account_approved",
            fake_send,
        ):
            self.post(f"/admin/users/{carol.id}/approval",
                      data={"action": "approve"})
        self.assertTrue(self.storage.get_user(carol.id).is_approved)
        self.assertEqual(sent[0][0], "approved")

        self.logout()
        self.login("carol")
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Awaiting approval", response.data)

    def test_reject_and_request_info(self):
        from unittest import mock

        from usc_alarm.notify import NotifyResult
        from usc_alarm.storage import (
            APPROVAL_INFO_REQUESTED, APPROVAL_REJECTED,
        )

        self.post("/admin/approval", data={"action": "enable"})
        self.logout()
        self.register("dave")
        dave = self.storage.get_user_by_username("dave")
        self.logout()
        self.login("admin")

        self.storage.set_smtp_config(
            host="smtp.example.com", port=587, user="a@b.c",
            from_addr="a@b.c", password="secret",
        )
        info_sent = []

        def fake_info(_self, to_email, username, note):
            info_sent.append((to_email, username, note))
            return NotifyResult(True, "ok")

        with mock.patch(
            "usc_alarm.notify.AlertDelivery.send_account_info_request",
            fake_info,
        ):
            response = self.post(
                f"/admin/users/{dave.id}/approval",
                data={"action": "request-info",
                      "note": "Please use your @usc.edu email."},
                follow_redirects=True,
            )
        self.assertEqual(
            self.storage.get_user(dave.id).approval_status,
            APPROVAL_INFO_REQUESTED,
        )
        self.assertEqual(info_sent[0][2], "Please use your @usc.edu email.")
        self.assertIn(b"Asked dave for more info", response.data)

        with mock.patch(
            "usc_alarm.notify.AlertDelivery.send_account_rejected",
            lambda _self, to_email, username, note="": NotifyResult(True, "ok"),
        ):
            self.post(f"/admin/users/{dave.id}/approval",
                      data={"action": "reject", "note": "Not eligible."})
        self.assertEqual(
            self.storage.get_user(dave.id).approval_status,
            APPROVAL_REJECTED,
        )
        self.logout()
        response = self.post("/login", data={
            "username": "dave", "password": "password123",
        }, follow_redirects=True)
        self.assertIn(b"not approved", response.data)

    def test_invite_bypasses_approval_and_closed_registration(self):
        from unittest import mock

        from usc_alarm.notify import NotifyResult
        from usc_alarm.storage import APPROVAL_APPROVED, APPROVAL_PENDING

        self.post("/admin/approval", data={"action": "enable"})
        self.post("/admin/registration", data={"action": "close"})
        self.storage.set_smtp_config(
            host="smtp.example.com", port=587, user="a@b.c",
            from_addr="a@b.c", password="secret",
        )

        sent = []

        def fake_invite(_self, to_email, invite_url, invited_by, days_valid):
            sent.append((to_email, invite_url, invited_by, days_valid))
            return NotifyResult(True, "ok")

        with mock.patch(
            "usc_alarm.notify.AlertDelivery.send_invite", fake_invite,
        ):
            response = self.post(
                "/admin/invites",
                data={"action": "send", "email": "friend@usc.edu"},
                follow_redirects=True,
            )
        self.assertIn(b"Invite emailed to friend@usc.edu", response.data)
        self.assertEqual(sent[0][0], "friend@usc.edu")
        self.assertIn("invite=", sent[0][1])
        token = sent[0][1].split("invite=", 1)[1]

        # Closed registration still blocks walk-ups.
        self.logout()
        response = self.client.get("/register", follow_redirects=True)
        self.assertIn(b"Registration is currently closed", response.data)

        # Invite link opens registration and auto-approves.
        response = self.client.get(f"/register?invite={token}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"invited by admin", response.data)
        self.assertIn(b"friend@usc.edu", response.data)

        response = self.post("/register", data={
            "username": "friend",
            "password": "password123",
            "confirm_password": "password123",
            "invite": token,
        }, follow_redirects=True)
        friend = self.storage.get_user_by_username("friend")
        self.assertIsNotNone(friend)
        self.assertEqual(friend.alert_email, "friend@usc.edu")
        self.assertEqual(friend.approval_status, APPROVAL_APPROVED)
        self.assertTrue(friend.email_verified)
        self.assertEqual(friend.permission_level, "basic")
        self.assertFalse(friend.awaits_approval)

        # Token is single-use.
        self.logout()
        response = self.client.get(
            f"/register?invite={token}", follow_redirects=True)
        self.assertIn(b"no longer valid", response.data)

        # A normal sign-up while approval is on still queues.
        self.storage.set_setting("registration_open", "1")
        self.register("walkup")
        walkup = self.storage.get_user_by_username("walkup")
        self.assertEqual(walkup.approval_status, APPROVAL_PENDING)

    def test_admin_sets_permission_level_and_section_limit(self):
        bob = self.storage.get_user_by_username("bob")
        self.assertEqual(bob.permission_level, "basic")
        self.assertEqual(bob.effective_section_limit, 25)

        # Admin can raise a Basic account's limit without expanding them.
        response = self.post(
            f"/admin/users/{bob.id}/permissions",
            data={"permission_level": "basic", "section_limit": "30"},
            follow_redirects=True,
        )
        self.assertIn(b"Updated bob", response.data)
        bob = self.storage.get_user(bob.id)
        self.assertEqual(bob.permission_level, "basic")
        self.assertEqual(bob.effective_section_limit, 30)
        self.assertFalse(bob.can_set_own_limit)

        # Expanding grants the expanded ceiling (150).
        response = self.post(
            f"/admin/users/{bob.id}/permissions",
            data={"permission_level": "expanded", "section_limit": "200"},
            follow_redirects=True,
        )
        self.assertIn(b"Updated bob", response.data)
        bob = self.storage.get_user(bob.id)
        self.assertEqual(bob.permission_level, "expanded")
        self.assertEqual(bob.effective_section_limit, 150)
        self.assertFalse(bob.can_set_own_limit)

        # Admins can raise their own section limit too.
        admin = self.storage.get_user_by_username("admin")
        self.post(
            f"/admin/users/{admin.id}/permissions",
            data={"section_limit": "80"},
        )
        self.assertEqual(
            self.storage.get_user(admin.id).effective_section_limit, 80)

        # Admins can clear their own limit.
        self.post(
            f"/admin/users/{admin.id}/permissions",
            data={"no_limit": "1"},
        )
        admin = self.storage.get_user(admin.id)
        self.assertTrue(admin.has_unlimited_sections)
        self.assertIsNone(admin.effective_section_limit)

        # Accounts page should not show the old Basic helper copy.
        response = self.client.get("/admin")
        self.assertNotIn(b"limit applies once expanded", response.data)


class TestRootPortal(WebTestCase):
    def setUp(self):
        super().setUp()
        self.register("admin")
        self.logout()
        self.register("bob")
        self.logout()
        self.login("admin")

    def _make_package(self, tmp: Path, *, bad_path: str | None = None,
                      extra_top: str | None = None,
                      include_root_entry: bool = False,
                      dot_prefix: bool = False,
                      include_preserved_data: bool = False) -> Path:
        root = tmp / "pkg"
        (root / "usc_alarm").mkdir(parents=True)
        (root / "run.py").write_text("print('ok')\n", encoding="utf-8")
        (root / "requirements.txt").write_text("flask\n", encoding="utf-8")
        (root / "usc_alarm" / "__init__.py").write_text(
            '__version__ = "9.9.9"\n', encoding="utf-8"
        )
        (root / "usc_alarm" / "web.py").write_text("# web\n", encoding="utf-8")
        if extra_top:
            (root / extra_top).write_text("nope\n", encoding="utf-8")
        if include_preserved_data:
            (root / "data").mkdir()
            (root / "data" / "alarm.db").write_text(
                "server-local state\n", encoding="utf-8"
            )
        archive = tmp / "usc-alarm.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for path in root.rglob("*"):
                if path.is_file():
                    arcname = str(path.relative_to(root))
                    if dot_prefix:
                        arcname = "./" + arcname
                    if bad_path and arcname == "run.py":
                        info = tarfile.TarInfo(name=bad_path)
                        data = path.read_bytes()
                        info.size = len(data)
                        tar.addfile(info, fileobj=io.BytesIO(data))
                    else:
                        tar.add(path, arcname=arcname)
            if include_root_entry:
                root_entry = tarfile.TarInfo(name=".")
                root_entry.type = tarfile.DIRTYPE
                tar.addfile(root_entry)
        return archive

    def _post_catalogue_page(
        self,
        *,
        page_type: str,
        html: str,
        filename: str = "usc-page.html",
        catalogue_year: str = "22",
        source_url: str = "",
        custom_label: str = "",
        custom_catoid: str = "",
    ):
        if not source_url and page_type == "programs":
            catoid = custom_catoid or catalogue_year
            source_url = (
                "https://catalogue.usc.edu/content.php?"
                f"catoid={catoid}&navoid=9396"
            )
        return self.post(
            "/root/catalogue/import",
            data={
                "custom_catalogue_label": custom_label,
                "source_url": source_url,
                "catalogue_html": (io.BytesIO(html.encode()), filename),
            },
            follow_redirects=True,
        )

    @staticmethod
    def _program_index_html(
        *,
        catoid: int,
        count: int = 1_000,
        first_poid: int = 20_001,
        navoid: int = 9396,
    ) -> str:
        links = [
            (
                f'<a href="preview_program.php?catoid={catoid}&amp;poid={first_poid}">'
                "Economics (BA)</a>"
            ),
            (
                f'<a href="preview_program.php?catoid={catoid}&amp;poid={first_poid + 1}">'
                "Business Finance Minor</a>"
            ),
        ]
        links.extend(
            f'<a href="preview_program.php?catoid={catoid}&amp;poid={first_poid + i}">'
            f"Test Program {i}</a>"
            for i in range(2, count)
        )
        return (
            "<!doctype html><html><body>"
            f'<a href="/content.php?catoid={catoid}&amp;navoid={navoid}&amp;print">'
            "Print</a>" + "".join(links) + "</body></html>"
        )

    def test_root_tab_root_only(self):
        response = self.client.get("/root")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Update OpenSeats", response.data)
        self.assertIn(b"Update package", response.data)
        self.assertIn(b"File browser", response.data)
        self.assertIn(b"Memory", response.data)
        self.assertIn(b"Storage", response.data)
        self.assertIn(b"file-drop", response.data)
        self.assertIn(b"USC catalogue imports", response.data)
        self.assertIn(b"No SSH needed", response.data)
        self.assertIn(b"USC catalogue page URL", response.data)
        self.assertIn(b"detect the page type", response.data)
        self.assertIn(b"Programs A", response.data)
        self.assertIn(b"Program requirements", response.data)
        self.assertIn(b"Course prerequisites", response.data)
        self.assertNotIn(b"--catoid", response.data)
        self.assertIn(b"Reclaim controls", response.data)
        self.assertIn(b"Full trim", response.data)
        self.assertIn(b"Python GC", response.data)
        self.assertIn(b'id="app-update"', response.data)
        self.assertIn(b"panel-stack", response.data)
        self.assertNotIn(b"Always open", response.data)
        self.assertNotIn(b"is-pinned", response.data)
        self.assertEqual(
            self.client.get("/root/catalogue/import").status_code, 405
        )

        self.logout()
        self.login("bob")
        self.assertEqual(self.client.get("/root").status_code, 403)

        # Promote bob to regular admin — still not root.
        self.logout()
        self.login("admin")
        bob = self.storage.get_user_by_username("bob")
        self.post(f"/admin/users/{bob.id}", data={"action": "toggle-admin"})
        self.logout()
        self.login("bob")
        self.assertEqual(self.client.get("/root").status_code, 403)
        self.assertEqual(self.client.get("/admin").status_code, 200)
        # Nav: Root link only for root admin.
        self.assertNotIn(b">Root</a>", self.client.get("/").data)

        payload = io.BytesIO(b"<html></html>")
        response = self.post(
            "/root/catalogue/import",
            data={
                "source_url": (
                    "https://catalogue.usc.edu/content.php?"
                    "catoid=22&navoid=9396"
                ),
                "catalogue_html": (payload, "programs.html"),
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_root_imports_program_list_and_refreshes_live_cache(self):
        old_html = (
            '<a href="preview_program.php?catoid=21&amp;poid=1001">'
            "Old Program (BA)</a>"
        )
        self.app.catalogue.save_program_index_from_html(
            old_html, catoid=21, label="2025-2026"
        )
        self.assertEqual(
            self.app.catalogue.resolve_program(21, "Old Program")[0]["poid"],
            1001,
        )

        new_html = self._program_index_html(
            catoid=21, count=1_000, first_poid=2001, navoid=8123
        )
        response = self._post_catalogue_page(
            page_type="programs",
            html=new_html,
            catalogue_year="other",
            custom_label="2025-2026",
            custom_catoid="21",
            source_url=(
                "https://catalogue.usc.edu/content.php?"
                "catoid=21&navoid=8123"
            ),
        )

        self.assertIn(b"Programs list updated", response.data)
        self.assertIn(b"1000 programs are now searchable", response.data)
        self.assertIn(b'role="status"', response.data)
        self.assertNotIn(b'value="2025-2026"', response.data)
        self.assertEqual(
            self.app.catalogue.resolve_program(21, "Economics")[0]["poid"],
            2001,
        )
        self.assertEqual(self.app.catalogue.resolve_program(21, "Old Program"), [])
        index = Path(self.storage.db_path).parent / "catalogue_program_index_21.json"
        self.assertTrue(index.is_file())
        self.assertEqual(
            self.app.catalogue.load_program_index(21)["source_navoid"],
            8123,
        )
        self.assertIn("navoid=8123", self.app.catalogue.programs_list_url(21))

        # Correct stale legacy provenance even when the parsed list is equal.
        self.app.catalogue.save_program_index_from_html(
            new_html,
            catoid=21,
            label="2025-2026",
            source_navoid=9396,
        )
        response = self._post_catalogue_page(
            page_type="programs",
            html=new_html,
            custom_label="2025-2026",
            custom_catoid="21",
            source_url=(
                "https://catalogue.usc.edu/content.php?"
                "catoid=21&navoid=8123"
            ),
        )
        self.assertIn(b"Programs list updated", response.data)
        self.assertEqual(
            self.app.catalogue.load_program_index(21)["source_navoid"],
            8123,
        )
        self.assertEqual(
            list(Path(self.storage.db_path).parent.glob(".usc-catalogue-upload-*")),
            [],
        )
        meta = self.storage.get_catalogue_meta()
        self.assertTrue(
            any(row.get("catoid") == 21 for row in meta["catalogues"])
        )
        self.assertEqual(meta["current_catoid"], 22)

    def test_root_rejects_partial_program_list_without_replacing_index(self):
        complete = self._program_index_html(
            catoid=21, count=1_000, first_poid=30_001
        )
        self.app.catalogue.save_program_index_from_html(
            complete, catoid=21, label="2025-2026", source_navoid=9396
        )
        partial = self._program_index_html(
            catoid=21, count=950, first_poid=40_001
        )

        response = self._post_catalogue_page(
            page_type="programs",
            html=partial,
            catalogue_year="other",
            custom_label="2025-2026",
            custom_catoid="21",
        )

        self.assertIn(b"contains fewer programs", response.data)
        saved = self.app.catalogue.load_program_index(21)
        self.assertEqual(len(saved["programs"]), 1_000)
        self.assertEqual(saved["programs"][0]["poid"], 30_001)

        first_time_partial = self._program_index_html(
            catoid=23, count=899, first_poid=50_001
        )
        response = self._post_catalogue_page(
            page_type="programs",
            html=first_time_partial,
            catalogue_year="other",
            custom_label="2027-2028",
            custom_catoid="23",
        )
        self.assertIn(b"looks incomplete", response.data)
        self.assertIsNone(self.app.catalogue.load_program_index(23))

    def test_root_rejects_truncated_saved_document(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_course.php?catoid=22&amp;coid=45681&amp;print">Print</a>
        <h1>ECON 355 - Development Economics</h1>
        <p><strong>Prerequisites:</strong> ECON 203</p>
        """
        url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45681"
        )

        response = self._post_catalogue_page(
            page_type="course", html=html, source_url=url
        )

        self.assertIn(b"saved page looks incomplete", response.data)
        self.assertEqual(self.storage.get_course_catalog_records(22), [])

    def test_root_imports_program_requirements_without_saving_html(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_program.php?catoid=22&amp;poid=12345&amp;print">Print</a>
        <h1>Economics (BA)</h1>
        <h2>Lower-division requirements</h2>
        <ul><li><a href="preview_course.php?catoid=22&amp;coid=100">
        ECON 203 - Principles of Microeconomics</a> Units: 4</li></ul>
        </body></html>
        """
        # USC program links from Programs A–Z include returnto=; accept and
        # strip that navigation leftover before storing.
        pasted_url = (
            "https://catalogue.usc.edu/preview_program.php?"
            "catoid=22&poid=12345&returnto=9396"
        )
        canonical_url = (
            "https://catalogue.usc.edu/preview_program.php?"
            "catoid=22&poid=12345"
        )
        self.app.catalogue.save_program_index_from_html(
            '<a href="preview_program.php?catoid=22&amp;poid=12345">'
            "Economics (BA)</a>",
            catoid=22,
            label="2026-2027",
        )
        response = self._post_catalogue_page(
            page_type="program", html=html, source_url=pasted_url
        )

        self.assertIn(b"Program requirements imported", response.data)
        self.assertIn(b"Economics (BA)", response.data)
        saved = self.storage.get_cached_program(22, 12345)
        self.assertIsNotNone(saved)
        self.assertEqual(saved["data"]["source_url"], canonical_url)
        with self.storage._connect() as conn:
            raw = conn.execute(
                "SELECT data_json FROM catalogue_programs WHERE poid = 12345"
            ).fetchone()[0]
        self.assertNotIn("<!doctype html>", raw.lower())
        self.assertEqual(
            list(Path(self.storage.db_path).parent.glob(".usc-catalogue-upload-*")),
            [],
        )

    def test_root_reprocesses_same_program_file_when_parsed_data_changed(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_program.php?catoid=22&amp;poid=12346&amp;print">Print</a>
        <h1>Economics and Data Science (BA)</h1>
        <h2>Requirements</h2>
        <a href="preview_course.php?catoid=22&amp;coid=101">
        ECON 203 - Principles of Microeconomics</a>
        </body></html>
        """
        url = (
            "https://catalogue.usc.edu/preview_program.php?"
            "catoid=22&poid=12346"
        )
        self.app.catalogue.save_program_index_from_html(
            '<a href="preview_program.php?catoid=22&amp;poid=12346">'
            "Economics and Data Science (BA)</a>",
            catoid=22,
            label="2026-2027",
        )
        self._post_catalogue_page(
            page_type="program", html=html, source_url=url
        )
        saved = self.storage.get_cached_program(22, 12346)
        self.assertTrue(saved["data"]["courses"])

        stale = dict(saved["data"])
        stale["courses"] = []
        stale["course_codes"] = []
        self.storage.save_cached_program(
            22,
            12346,
            title="Economics and Data Science (BA)",
            data=stale,
        )

        response = self._post_catalogue_page(
            page_type="program", html=html, source_url=url
        )
        self.assertIn(b"Program requirements updated", response.data)
        repaired = self.storage.get_cached_program(22, 12346)
        self.assertTrue(repaired["data"]["courses"])

    def test_root_rejects_saved_page_that_does_not_match_its_url(self):
        self.app.catalogue.save_program_index_from_html(
            '<a href="preview_program.php?catoid=22&amp;poid=12345">'
            "Economics (BA)</a>",
            catoid=22,
            label="2026-2027",
        )
        program_html = """
        <!doctype html><html><body>
        <a href="/preview_program.php?catoid=22&amp;poid=12345&amp;print">Print</a>
        <h1>Biology (BS)</h1>
        <h2>Requirements</h2>
        <a href="preview_course.php?catoid=22&amp;coid=1">BISC 120 - Biology</a>
        </body></html>
        """
        program_url = (
            "https://catalogue.usc.edu/preview_program.php?"
            "catoid=22&poid=12345"
        )
        response = self._post_catalogue_page(
            page_type="program", html=program_html, source_url=program_url
        )
        self.assertIn(b"title does not match", response.data)
        self.assertIsNone(self.storage.get_cached_program(22, 12345))

        course_html = """
        <!doctype html><html><body>
        <a href="/preview_course.php?catoid=22&amp;coid=99999&amp;print">Print</a>
        <h1>ECON 352 - Macroeconomics</h1>
        <p><strong>Prerequisites:</strong> ECON 203</p>
        </body></html>
        """
        course_url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45678"
        )
        response = self._post_catalogue_page(
            page_type="course", html=course_html, source_url=course_url
        )
        self.assertIn(b"does not match the USC course URL", response.data)
        self.assertEqual(self.storage.get_course_catalog_records(22), [])

    def test_root_course_import_is_conservative_and_idempotent(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_course.php?catoid=22&amp;coid=45678&amp;print">Print</a>
        <h1>ECON 352 - Macroeconomics</h1>
        <p>Units: 4</p>
        <p><strong>Prerequisites:</strong> ECON 203 or ECON 205</p>
        </body></html>
        """
        url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45678"
        )
        response = self._post_catalogue_page(
            page_type="course", html=html, source_url=url
        )

        self.assertIn(b"Imported, review needed", response.data)
        self.assertIn(b"Nothing was guessed", response.data)
        self.assertIn(b'role="alert"', response.data)
        saved = self.storage.get_course_catalog_records(22, ["ECON 352"])[0]
        self.assertTrue(saved["needs_review"])
        self.assertFalse(saved["verified"])
        imported_at = saved["imported_at"]

        response = self._post_catalogue_page(
            page_type="course", html=html, source_url=url
        )
        self.assertIn(b"already up to date", response.data)
        again = self.storage.get_course_catalog_records(22, ["ECON 352"])[0]
        self.assertEqual(again["imported_at"], imported_at)

    def test_catalogue_import_lock_covers_year_registration(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_course.php?catoid=22&amp;coid=45680&amp;print">Print</a>
        <h1>ECON 354 - Applied Economics</h1>
        <p><strong>Prerequisites:</strong> ECON 203</p>
        </body></html>
        """
        url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45680"
        )
        entered = threading.Event()
        release = threading.Event()
        first_response = []
        original = catalogue_imports.register_catalogue_year

        def paused_registration(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(*args, **kwargs)

        def run_first_import():
            first_response.append(
                self._post_catalogue_page(
                    page_type="course", html=html, source_url=url
                )
            )

        with patch(
            "usc_alarm.catalogue_imports.register_catalogue_year",
            side_effect=paused_registration,
        ):
            worker = threading.Thread(target=run_first_import)
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                second = self.app.test_client()
                second.get("/login")
                with second.session_transaction() as session:
                    token = session["csrf_token"]
                second.post(
                    "/login",
                    data={
                        "csrf_token": token,
                        "username": "admin",
                        "password": "password123",
                    },
                )
                with second.session_transaction() as session:
                    token = session["csrf_token"]
                response = second.post(
                    "/root/catalogue/import",
                    data={
                        "csrf_token": token,
                        "source_url": url,
                        "catalogue_html": (
                            io.BytesIO(html.encode()),
                            "course.html",
                        ),
                    },
                    follow_redirects=True,
                )
                self.assertIn(b"Another import is running", response.data)
            finally:
                release.set()
                worker.join(3)

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(first_response), 1)
        self.assertIn(b"Prerequisite record imported", first_response[0].data)

    def test_root_reprocesses_same_course_file_when_parsed_record_changed(self):
        html = """
        <!doctype html><html><body>
        <a href="/preview_course.php?catoid=22&amp;coid=45679&amp;print">Print</a>
        <h1>ECON 353 - Economic Policy</h1>
        <p>Units: 4</p>
        <p><strong>Prerequisites:</strong> ECON 203</p>
        </body></html>
        """
        url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45679"
        )
        self._post_catalogue_page(
            page_type="course", html=html, source_url=url
        )
        saved = self.storage.get_course_catalog_records(22, ["ECON 353"])[0]
        self.assertTrue(saved["verified"])
        self.assertEqual(saved["prerequisites"], ["ECON 203"])

        stale_record = {
            "course_code": "ECON 353",
            "title": "Economic Policy",
            "units": 4,
            "raw_prerequisite_text": "None",
            "prerequisites": [],
            "verified": True,
            "needs_review": False,
            "issue": None,
            "source": saved["source"],
            "terms_offered": saved["terms_offered"],
        }
        self.storage.save_course_catalog_record(
            22,
            "2026-2027",
            stale_record,
            url,
            saved["source_hash"],
            saved["verified_at"],
        )

        response = self._post_catalogue_page(
            page_type="course", html=html, source_url=url
        )
        self.assertIn(b"Prerequisite record updated", response.data)
        repaired = self.storage.get_course_catalog_records(22, ["ECON 353"])[0]
        self.assertEqual(repaired["prerequisites"], ["ECON 203"])

    def test_root_catalogue_import_rejects_bad_url_and_cleans_temp_file(self):
        html = """
        <html><body><h1>ECON 352 - Macroeconomics</h1>
        <p><strong>Prerequisites:</strong> ECON 203</p></body></html>
        """
        bad_url = (
            "https://catalogue.usc.edu/preview_course.php?"
            "catoid=22&coid=45678&unexpected=1"
        )
        response = self._post_catalogue_page(
            page_type="course", html=html, source_url=bad_url
        )

        self.assertIn(b"import this file", response.data)
        self.assertIn(b'role="alert"', response.data)
        self.assertIn(b"unexpected", response.data)
        self.assertEqual(self.storage.get_course_catalog_records(22), [])
        self.assertEqual(
            list(Path(self.storage.db_path).parent.glob(".usc-catalogue-upload-*")),
            [],
        )

    def test_root_catalogue_import_enforces_file_and_request_limits(self):
        with patch("usc_alarm.catalogue_imports.MAX_WEB_HTML_BYTES", 32):
            response = self._post_catalogue_page(
                page_type="programs",
                html="<html>" + ("x" * 64) + "</html>",
            )
        self.assertIn(b"file is too large", response.data)
        self.assertEqual(
            list(Path(self.storage.db_path).parent.glob(".usc-catalogue-upload-*")),
            [],
        )

        with patch("usc_alarm.catalogue_imports.MAX_WEB_REQUEST_BYTES", 128):
            response = self._post_catalogue_page(
                page_type="programs",
                html='<a href="preview_program.php?catoid=22&amp;poid=1">A</a>',
            )
        self.assertIn(b"file is too large", response.data)
        self.assertEqual(
            list(Path(self.storage.db_path).parent.glob(".usc-catalogue-upload-*")),
            [],
        )

    def test_maintenance_blocks_non_root(self):
        self.post("/root/action", data={
            "action": "maintenance",
            "enabled": "1",
            "message": "Updating the watcher",
        })
        self.assertEqual(
            self.storage.get_setting("maintenance_mode"), "1")

        # Root can still use the site.
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/root").status_code, 200)

        self.logout()
        self.login("bob")
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"Updating the watcher", response.data)

        # Login page stays reachable.
        self.logout()
        self.assertEqual(self.client.get("/login").status_code, 200)

        self.login("admin")
        self.post("/root/action", data={
            "action": "maintenance", "enabled": "0", "message": "",
        })

    def test_upload_stage_and_install_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_root = tmp / "install"
            app_root.mkdir()
            (app_root / "run.py").write_text("old\n", encoding="utf-8")
            (app_root / "requirements.txt").write_text("flask\n", encoding="utf-8")
            (app_root / "usc_alarm").mkdir()
            (app_root / "usc_alarm" / "__init__.py").write_text(
                '__version__ = "1.0.0"\n', encoding="utf-8"
            )
            (app_root / "usc_alarm" / "web.py").write_text("# old\n", encoding="utf-8")
            (app_root / "data").mkdir()
            (app_root / "data" / "keep.txt").write_text("safe\n", encoding="utf-8")

            archive = self._make_package(tmp)

            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "usc-alarm.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"Package staged", response.data)
            self.assertIn(b"9.9.9", response.data)

            with patch("usc_alarm.updater.schedule_process_exit"), \
                 patch.dict(os.environ, {"USC_ALARM_APP_ROOT": str(app_root)}):
                response = self.post(
                    "/root/action",
                    data={
                        "action": "install",
                        "confirm": "INSTALL",
                        "run_pip": "0",
                    },
                    follow_redirects=True,
                )
            self.assertIn(b"Update installed", response.data)
            self.assertEqual(
                (app_root / "usc_alarm" / "__init__.py").read_text(
                    encoding="utf-8"
                ).strip(),
                '__version__ = "9.9.9"',
            )
            # data/ must be preserved.
            self.assertEqual(
                (app_root / "data" / "keep.txt").read_text(encoding="utf-8"),
                "safe\n",
            )

    def test_upload_accepts_root_directory_entry(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            archive = self._make_package(
                tmp,
                include_root_entry=True,
                dot_prefix=True,
                extra_top="STYLE.md",
            )
            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "usc-alarm.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"Package staged", response.data)

    def test_upload_ignores_preserved_server_state(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            archive = self._make_package(
                tmp, extra_top=".env", include_preserved_data=True
            )
            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "usc-alarm.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"Package staged", response.data)
            stage = updater.staging_path(Path(self.storage.db_path).parent)
            self.assertFalse((stage / "data").exists())
            self.assertFalse((stage / ".env").exists())

    def test_rejects_path_traversal_package(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            archive = self._make_package(tmp, bad_path="../evil.py")
            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "usc-alarm.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"Unsafe path", response.data)

    def test_rejects_disallowed_top_level(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            archive = self._make_package(tmp, extra_top="notes.txt")
            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "bad.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"disallowed top-level", response.data)

    def test_ignores_macos_appledouble_members(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "pkg"
            (root / "usc_alarm").mkdir(parents=True)
            (root / "run.py").write_text("print('ok')\n", encoding="utf-8")
            (root / "requirements.txt").write_text("flask\n", encoding="utf-8")
            (root / "usc_alarm" / "__init__.py").write_text(
                '__version__ = "9.9.9"\n', encoding="utf-8"
            )
            (root / "usc_alarm" / "web.py").write_text("# web\n", encoding="utf-8")
            archive = tmp / "usc-alarm.tar.gz"
            junk = b"Mac OS X attr"
            with tarfile.open(archive, "w:gz") as tar:
                for path in root.rglob("*"):
                    if path.is_file():
                        tar.add(path, arcname=str(path.relative_to(root)))
                for name in (
                    "._run.py",
                    "__MACOSX/._requirements.txt",
                    "usc_alarm/._web.py",
                    ".DS_Store",
                ):
                    info = tarfile.TarInfo(name=name)
                    info.size = len(junk)
                    tar.addfile(info, io.BytesIO(junk))

            with open(archive, "rb") as fh:
                response = self.post(
                    "/root/upload",
                    data={"package": (fh, "usc-alarm.tar.gz")},
                    follow_redirects=True,
                )
            self.assertIn(b"Package staged", response.data)
            self.assertNotIn(b"disallowed top-level", response.data)
            self.assertNotIn(b"._run.py", response.data)

    def test_file_browser_upload_and_delete(self):
        with tempfile.TemporaryDirectory() as td:
            app_root = Path(td) / "install"
            data = app_root / "data"
            data.mkdir(parents=True)
            (app_root / "run.py").write_text("x\n", encoding="utf-8")
            (data / "secret_key").write_text("hidden\n", encoding="utf-8")

            with patch.dict(os.environ, {"USC_ALARM_APP_ROOT": str(app_root)}):
                response = self.client.get("/root?path=data")
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"File browser", response.data)
                self.assertIn(b"protected", response.data)
                self.assertIn(b"Drop a file into this folder", response.data)

                payload = io.BytesIO(b"hello-root")
                response = self.post(
                    "/root/files/upload",
                    data={
                        "path": "data",
                        "file": (payload, "note.txt"),
                    },
                    follow_redirects=True,
                )
                self.assertIn(b"Uploaded note.txt", response.data)
                self.assertTrue((data / "note.txt").is_file())
                self.assertEqual(
                    (data / "note.txt").read_bytes(), b"hello-root")

                # Cannot upload outside data/
                (app_root / "usc_alarm").mkdir(exist_ok=True)
                payload = io.BytesIO(b"nope")
                response = self.post(
                    "/root/files/upload",
                    data={
                        "path": "usc_alarm",
                        "file": (payload, "evil.txt"),
                    },
                    follow_redirects=True,
                )
                self.assertIn(b"limited to the data/", response.data)
                self.assertFalse((app_root / "usc_alarm" / "evil.txt").exists())

                response = self.post(
                    "/root/files/action",
                    data={
                        "action": "delete",
                        "path": "data",
                        "target": "data/note.txt",
                    },
                    follow_redirects=True,
                )
                self.assertIn(b"Deleted note.txt", response.data)
                self.assertFalse((data / "note.txt").exists())

                # Secret files cannot be deleted.
                response = self.post(
                    "/root/files/action",
                    data={
                        "action": "delete",
                        "path": "data",
                        "target": "data/secret_key",
                    },
                    follow_redirects=True,
                )
                self.assertIn(b"Protected secret", response.data)
                self.assertTrue((data / "secret_key").exists())

    def test_memory_gc_action(self):
        response = self.post(
            "/root/action",
            data={"action": "memory-gc"},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Collected", response.data)
        self.assertIn(b"Reclaim controls", response.data)


class TestAccountWorkspace(WebTestCase):
    def setUp(self):
        super().setUp()
        self.register("root")
        self.logout()
        self.register("bob")
        bob = self.storage.get_user_by_username("bob")
        self.storage.add_watch(bob.id, 20263, "ECON-203", "26028")
        self.logout()
        self.login("root")

    def test_open_workspace_shows_target_watches(self):
        bob = self.storage.get_user_by_username("bob")
        response = self.client.get("/")
        self.assertNotIn(b"ECON-203", response.data)
        self.assertNotIn(b"Viewing bob", response.data)
        opened = self.post("/root/accounts/open", data={
            "user_id": str(bob.id),
        }, follow_redirects=True)
        self.assertEqual(opened.status_code, 200)
        self.assertIn(b"Viewing bob", opened.data)
        self.assertIn(b"ECON-203", opened.data)
        self.assertIn(b"Exit to Root", opened.data)

    def test_root_page_is_grouped_and_collapsed(self):
        html = self.client.get("/root").get_data(as_text=True)
        cards = re.findall(r'<section class="set" id="([a-z-]+)"', html)
        self.assertEqual(cards, ["alerts", "accounts", "features", "app-update"])
        # Everything rarely needed sits folded inside Advanced.
        everyday, advanced = html.split('id="advanced">')
        ids = re.findall(r'<div class="tile panel[^"]*" id="([a-z-]+)"', advanced)
        self.assertEqual(ids, ["server", "memory", "files", "catalogue-import", "events"])
        self.assertNotIn("tile panel", everyday)
        self.assertNotIn("tile panel is-open", html)
        # Browsing files keeps Advanced open.
        browsing = self.client.get("/root?path=data").get_data(as_text=True)
        self.assertIn('id="advanced" open>', browsing)
        # Each duplicate control now lives in exactly one place.
        self.assertEqual(html.count('value="purge-logs"'), 1)
        self.assertEqual(html.count('value="vacuum"'), 1)
        self.assertEqual(html.count('name="action" value="restart"'), 1)
        self.assertIn("Undo the last update", html)

    def test_root_attention_lists_what_needs_doing(self):
        quiet = self.client.get("/root").get_data(as_text=True)
        self.storage.set_setting("maintenance_mode", "1")
        busy = self.client.get("/root").get_data(as_text=True)
        self.assertIn("Maintenance mode is on", busy)
        self.assertIn('href="#alerts">Open</a>', busy)
        self.assertNotIn("Maintenance mode is on", quiet)

    def test_root_portal_still_works_while_impersonating(self):
        bob = self.storage.get_user_by_username("bob")
        self.post("/root/accounts/open", data={"user_id": str(bob.id)})
        response = self.client.get("/root")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Update OpenSeats", response.data)
        self.assertIn(b"Viewing bob", response.data)

    def test_extension_session_stays_on_root_login(self):
        bob = self.storage.get_user_by_username("bob")
        self.post("/root/accounts/open", data={"user_id": str(bob.id)})
        data = self.client.get("/api/extension/session").get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["user"]["username"], "root")
        self.assertEqual(data["watch_count"], 0)

    def test_non_root_cannot_open_workspace(self):
        self.logout()
        self.login("bob")
        root = self.storage.get_user_by_username("root")
        response = self.post("/root/accounts/open", data={
            "user_id": str(root.id),
        })
        self.assertEqual(response.status_code, 403)

    def test_exit_returns_to_account_list(self):
        bob = self.storage.get_user_by_username("bob")
        self.post("/root/accounts/open", data={"user_id": str(bob.id)})
        response = self.post("/root/accounts/exit", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Account workspaces", response.data)
        home = self.client.get("/")
        self.assertNotIn(b"ECON-203", home.data)
        self.assertNotIn(b"Viewing bob", home.data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
