"""New-section alerts: notify when USC adds a section to a watched course."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.notify import NotifyResult, _new_sections_copy
from usc_alarm.poller import ABSENT_POLLS_TO_CONFIRM, Poller
from usc_alarm.storage import SCHEMA_VERSION, Storage
from usc_alarm.usc_api import (
    SectionInfo,
    TermInfo,
    USCAPIError,
    USCCourseNotFound,
)
from usc_alarm.web import create_app

TERM = 20271  # Spring 2027
COURSE = "CSCI-201"


def section(section_id, *, registered=0, total=40, cancelled=False,
            course_code=COURSE):
    return SectionInfo(
        section_id=section_id,
        course_code=course_code,
        course_name="CSCI 201",
        registered_seats=registered,
        total_seats=total,
        is_cancelled=cancelled,
        is_full=total > 0 and registered >= total,
        link_code="A",
        section_type="Lecture",
        schedule_text="TH 11:00am–12:20pm",
        units="4.0",
        instructors=["Test Instructor"],
        has_d_clearance=False,
    )


class FakeUSC:
    def __init__(self):
        self.listing: dict[tuple[int, str], list[SectionInfo]] = {}
        self.missing: set[tuple[int, str]] = set()
        self.fail = False
        self.calls: list[tuple[int, str]] = []

    def get_sections(self, term_code, course_code):
        self.calls.append((term_code, course_code))
        if self.fail:
            raise USCAPIError("simulated outage")
        if (term_code, course_code) in self.missing:
            raise USCCourseNotFound(f"{course_code} not found")
        return list(self.listing.get((term_code, course_code), []))

    def get_section(self, term_code, course_code, section_id):
        for s in self.get_sections(term_code, course_code):
            if s.section_id == section_id:
                return s
        return None

    def get_active_terms(self):
        return [
            TermInfo(TERM, "Spring", 2027, "Active"),
            TermInfo(20263, "Fall", 2026, "Active"),
        ]


class FakeDelivery:
    sent: list[tuple[str, str, tuple[str, ...]]] = []
    fail = False

    def __init__(self, storage):
        self.storage = storage

    def watcher_has_channel(self, watcher) -> bool:
        return bool(watcher.ntfy_topic)

    def notify_new_sections(self, watcher, sections, term_code):
        if FakeDelivery.fail:
            return NotifyResult(False, "ntfy down")
        FakeDelivery.sent.append(
            (watcher.ntfy_topic, sections[0].course_code,
             tuple(s.section_id for s in sections))
        )
        return NotifyResult(True, "ok")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "t.db")
        self.usc = FakeUSC()
        self.poller = Poller(
            self.storage, self.usc,
            delivery_factory=lambda: FakeDelivery(self.storage),
        )
        FakeDelivery.sent = []
        FakeDelivery.fail = False

    def tearDown(self):
        self.tmp.cleanup()

    def user(self, name="alice", topic="alice-topic"):
        user = self.storage.create_user(name, "password123", is_admin=True)
        self.storage.update_user_notify_settings(
            user.id, ntfy_topic=topic, alert_email="",
            reminder_interval_seconds=900,
        )
        return user


class TestStorageAndPoller(Base):
    def test_existing_sections_are_baseline_not_alerts(self):
        alice = self.user()
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30382")]
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381", "30382"]
        )
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_new_section_alerts_once(self):
        alice = self.user()
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381"]
        )
        self.usc.listing[(TERM, COURSE)].append(section("30399"))
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent, [("alice-topic", COURSE, ("30399",))]
        )
        self.poller.poll_once()
        self.assertEqual(len(FakeDelivery.sent), 1)
        watch = self.storage.list_course_watches_for_user(alice.id)[0]
        self.assertEqual(watch.known_sections, 2)
        self.assertIsNotNone(watch.last_notified_at)

    def test_alerts_even_when_new_section_is_full(self):
        # A new section is news by itself; seat alerts cover seats.
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.usc.listing[(TERM, COURSE)] = [section("30400", registered=40)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent[0][2], ("30400",))

    def test_unpublished_course_alerts_when_first_posted(self):
        alice = self.user()
        self.usc.missing.add((TERM, COURSE))
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        events = self.storage.list_events(limit=20)
        self.assertFalse(any(e.level == "error" for e in events))

        self.usc.missing.clear()
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30382")]
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent, [("alice-topic", COURSE, ("30381", "30382"))]
        )

    def test_unknown_baseline_is_recorded_silently(self):
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=None
        )
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        self.usc.listing[(TERM, COURSE)].append(section("30382"))
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent[0][2], ("30382",))

    def test_cancelled_new_section_does_not_alert(self):
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.usc.listing[(TERM, COURSE)] = [section("30381", cancelled=True)]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_failed_delivery_retries_next_poll(self):
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        FakeDelivery.fail = True
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        FakeDelivery.fail = False
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent[0][2], ("30381",))

    def test_paused_watch_skips_and_does_not_replay(self):
        alice = self.user()
        watch_id, _ = self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.storage.set_course_watch_paused(watch_id, alice.id, True)
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.poller.poll_once()
        self.storage.set_course_watch_paused(watch_id, alice.id, False)
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_section_cancelled_before_delivery_is_dropped(self):
        alice = self.user(topic="")  # no channel: alert stays queued
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.poller.poll_once()
        self.usc.listing[(TERM, COURSE)] = [section("30381", cancelled=True)]
        self.poller.poll_once()
        self.assertEqual(
            self.storage.course_watchers(TERM, COURSE)[0].pending_section_ids,
            [],
        )

    def test_queued_alert_survives_listing_blip(self):
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381"]
        )
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30399")]
        FakeDelivery.fail = True
        self.poller.poll_once()
        # USC briefly answers "no such course", then an empty listing.
        self.usc.missing.add((TERM, COURSE))
        self.poller.poll_once()
        self.usc.missing.clear()
        saved = self.usc.listing[(TERM, COURSE)]
        self.usc.listing[(TERM, COURSE)] = []
        self.poller.poll_once()
        self.assertEqual(
            self.storage.course_watchers(TERM, COURSE)[0].pending_section_ids,
            ["30399"],
        )
        self.usc.listing[(TERM, COURSE)] = saved
        FakeDelivery.fail = False
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent, [("alice-topic", COURSE, ("30399",))]
        )

    def test_brief_absence_never_becomes_an_empty_baseline(self):
        """A short USC "not found" must not make every section look new."""
        alice = self.user()
        self.storage.add_course_watch(alice.id, TERM, COURSE)
        self.usc.missing.add((TERM, COURSE))
        for _ in range(ABSENT_POLLS_TO_CONFIRM - 1):
            self.poller.poll_once()
        self.assertFalse(self.storage.course_baselined(TERM, COURSE))

        self.usc.missing.clear()
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30382")]
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])
        self.assertTrue(self.storage.course_baselined(TERM, COURSE))

        # The absence count restarts after a good listing.
        self.storage.add_course_watch(alice.id, TERM, "CSCI-999")
        self.usc.missing.add((TERM, "CSCI-999"))
        self.poller.poll_once()
        self.usc.missing.clear()
        self.usc.listing[(TERM, "CSCI-999")] = [
            section("40001", course_code="CSCI-999")
        ]
        self.poller.poll_once()
        self.usc.missing.add((TERM, "CSCI-999"))
        for _ in range(ABSENT_POLLS_TO_CONFIRM):
            self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_confirmed_absence_alerts_on_first_post(self):
        alice = self.user()
        self.storage.add_course_watch(alice.id, TERM, COURSE)
        self.usc.missing.add((TERM, COURSE))
        for _ in range(ABSENT_POLLS_TO_CONFIRM):
            self.poller.poll_once()
        self.assertTrue(self.storage.course_baselined(TERM, COURSE))
        events = self.storage.list_events(limit=20)
        self.assertFalse(any(e.level == "error" for e in events))

        self.usc.missing.clear()
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.poller.poll_once()
        self.assertEqual(
            FakeDelivery.sent, [("alice-topic", COURSE, ("30381",))]
        )

    def test_each_watcher_alerted_and_one_fetch_per_course(self):
        alice = self.user("alice", "a-topic")
        bob = self.user("bobby", "b-topic")
        for user in (alice, bob):
            self.storage.add_course_watch(
                user.id, TERM, COURSE, current_section_ids=[]
            )
        self.usc.listing[(TERM, COURSE)] = [section("30381")]
        self.poller.poll_once()
        self.assertEqual(
            sorted(t for t, _, _ in FakeDelivery.sent), ["a-topic", "b-topic"]
        )
        self.assertEqual(self.usc.calls.count((TERM, COURSE)), 1)

    def test_shares_fetch_with_section_watch(self):
        alice = self.user()
        first = section("30381", registered=40)
        self.usc.listing[(TERM, COURSE)] = [first]
        self.storage.add_watch(alice.id, TERM, COURSE, "30381", snapshot=first)
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381"]
        )
        self.usc.listing[(TERM, COURSE)].append(section("30390"))
        self.poller.poll_once()
        self.assertEqual(self.usc.calls.count((TERM, COURSE)), 1)
        self.assertEqual(FakeDelivery.sent[0][2], ("30390",))

    def test_outage_does_not_alert_or_baseline(self):
        alice = self.user()
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=None
        )
        self.usc.fail = True
        self.poller.poll_once()
        self.assertFalse(
            self.storage.list_course_watches_for_user(alice.id)[0].baselined
        )

    def test_rewatch_after_remove_rebaselines(self):
        alice = self.user()
        watch_id, _ = self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381"]
        )
        self.assertTrue(self.storage.remove_course_watch(watch_id, alice.id))
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30382")]
        self.storage.add_course_watch(
            alice.id, TERM, COURSE, current_section_ids=["30381", "30382"]
        )
        self.poller.poll_once()
        self.assertEqual(FakeDelivery.sent, [])

    def test_schema_version_and_migration_from_v15(self):
        db = Path(self.tmp.name) / "old.db"
        Storage(db)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TABLE course_watch_pending")
            conn.execute("DROP TABLE course_watches")
            conn.execute("PRAGMA user_version = 15")
            conn.commit()
        Storage(db)
        with closing(sqlite3.connect(db)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 18)
        self.assertIn("course_watches", tables)
        self.assertIn("course_absence", tables)

    def test_migration_from_v16_adds_retry_state(self):
        db = Path(self.tmp.name) / "v16.db"
        Storage(db)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TABLE course_absence")
            conn.execute(
                "ALTER TABLE watches DROP COLUMN cancel_alert_pending_at"
            )
            conn.execute("PRAGMA user_version = 16")
            conn.commit()
        Storage(db)
        with closing(sqlite3.connect(db)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {r[1] for r in conn.execute("PRAGMA table_info(watches)")}
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertEqual(version, SCHEMA_VERSION)
        self.assertIn("cancel_alert_pending_at", columns)
        self.assertIn("course_absence", tables)

    def test_simultaneous_adds_share_one_watch(self):
        import threading

        alice = self.user()
        results, errors = [], []
        start = threading.Barrier(8)

        def add():
            start.wait()
            try:
                results.append(self.storage.add_course_watch(
                    alice.id, TERM, COURSE, current_section_ids=[]
                ))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=add) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len({watch_id for watch_id, _ in results}), 1)
        self.assertEqual(sum(created for _, created in results), 1)

    def test_migration_drops_retired_instructor_preferences(self):
        db = Path(self.tmp.name) / "v17.db"
        Storage(db).close()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                "CREATE TABLE instructor_preferences (id INTEGER PRIMARY KEY, "
                "user_id INTEGER, display_name TEXT)"
            )
            conn.execute(
                "INSERT INTO instructor_preferences (user_id, display_name) "
                "VALUES (1, 'Some Professor')"
            )
            conn.execute("PRAGMA user_version = 17")
            conn.commit()
        Storage(db).close()
        with closing(sqlite3.connect(db)) as conn:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertNotIn("instructor_preferences", tables)


class TestCopy(unittest.TestCase):
    def test_copy_lists_sections(self):
        title, body = _new_sections_copy(
            [section("30381", registered=12), section("30382", total=0)], TERM
        )
        self.assertEqual(title, "CSCI-201: 2 new sections")
        self.assertIn("Term: 20271", body)
        self.assertIn("Section 30381: 12/40 (28 available)", body)
        self.assertIn("Section 30382: seats not posted yet", body)

    def test_copy_truncates_long_lists(self):
        sections = [section(str(30000 + i)) for i in range(12)]
        title, body = _new_sections_copy(sections, TERM)
        self.assertEqual(title, "CSCI-201: 12 new sections")
        self.assertIn("…and 4 more.", body)


class TestWeb(Base):
    def setUp(self):
        super().setUp()
        app = create_app(storage=self.storage, poller=self.poller,
                         usc_client=self.usc, start_poller=False)
        app.config["TESTING"] = True
        self.client = app.test_client()
        self.client.get("/login")
        self.post("/register", {
            "username": "alice", "email": "alice@example.com",
            "password": "password123", "confirm_password": "password123",
        })
        self.alice = self.storage.get_user_by_username("alice")

    def post(self, url, data):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token", "")
        return self.client.post(
            url, data={**data, "csrf_token": token}, follow_redirects=True
        )

    def test_lookup_defaults_to_newest_term(self):
        html = self.client.get("/lookup").get_data(as_text=True)
        self.assertRegex(html, r'<option value="20271"\s+selected')

    def test_add_from_lookup_baselines_current_sections(self):
        self.usc.listing[(TERM, COURSE)] = [section("30381"), section("30382")]
        response = self.post("/course-watch/add", {
            "term_code": str(TERM), "course_code": "csci 201",
        })
        self.assertIn("Watching CSCI-201 for new sections", response.get_data(as_text=True))
        watches = self.storage.list_course_watches_for_user(self.alice.id)
        self.assertEqual(len(watches), 1)
        self.assertEqual(watches[0].known_sections, 2)
        self.assertEqual(watches[0].course_name, "CSCI 201")

        lookup = self.client.get(
            f"/lookup?term_code={TERM}&course_code=CSCI-201"
        ).get_data(as_text=True)
        self.assertIn("Watching for new sections", lookup)

        dashboard = self.client.get("/").get_data(as_text=True)
        self.assertIn("New-section alerts", dashboard)
        self.assertNotIn("Nothing being watched yet", dashboard)

    def test_lookup_unpublished_course_offers_alert(self):
        self.usc.missing.add((TERM, "CSCI-999"))
        html = self.client.get(
            f"/lookup?term_code={TERM}&course_code=CSCI-999"
        ).get_data(as_text=True)
        self.assertIn("no sections posted yet", html)
        self.assertIn("Alert me to new sections", html)
        self.post("/course-watch/add", {
            "term_code": str(TERM), "course_code": "CSCI-999",
        })
        # One "not found" answer is not yet proof the course is unposted,
        # but it is the first of the checks that confirm it.
        watch = self.storage.list_course_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.baselined)
        for _ in range(ABSENT_POLLS_TO_CONFIRM - 2):
            self.poller.poll_once()
        self.assertFalse(
            self.storage.list_course_watches_for_user(self.alice.id)[0].baselined
        )
        self.poller.poll_once()
        watch = self.storage.list_course_watches_for_user(self.alice.id)[0]
        self.assertTrue(watch.baselined)
        self.assertEqual(watch.known_sections, 0)

    def test_repeat_add_does_not_count_as_more_checks(self):
        self.usc.missing.add((TERM, "CSCI-999"))
        for _ in range(ABSENT_POLLS_TO_CONFIRM):
            self.post("/course-watch/add", {
                "term_code": str(TERM), "course_code": "CSCI-999",
            })
        self.poller.poll_once()
        watch = self.storage.list_course_watches_for_user(self.alice.id)[0]
        self.assertFalse(watch.baselined)

    def test_pause_and_remove(self):
        watch_id, _ = self.storage.add_course_watch(
            self.alice.id, TERM, COURSE, current_section_ids=[]
        )
        self.post(f"/course-watch/{watch_id}/pause", {})
        self.assertTrue(self.storage.get_course_watch(watch_id).paused)
        self.post(f"/course-watch/{watch_id}/remove", {})
        self.assertIsNone(self.storage.get_course_watch(watch_id))

    def test_cannot_touch_another_users_watch(self):
        bob = self.storage.create_user("bobby", "password123")
        watch_id, _ = self.storage.add_course_watch(
            bob.id, TERM, COURSE, current_section_ids=[]
        )
        self.post(f"/course-watch/{watch_id}/remove", {})
        self.assertIsNotNone(self.storage.get_course_watch(watch_id))


if __name__ == "__main__":
    unittest.main()
