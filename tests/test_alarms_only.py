"""Alarms-only defaults, the feature switches and the flat menu."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from usc_alarm import updater
from usc_alarm.storage import (
    APPROVAL_APPROVED, DEFAULT_VISIBILITY, VISIBILITY_MARKER, Storage,
)
from usc_alarm.usc_api import TermInfo
from usc_alarm.web import create_app


class _USCClient:
    def get_active_terms(self):
        return [TermInfo(20263, "Fall", 2026, "active")]


class AlarmsOnlyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "web.db"
        self.storage = Storage(self.db)
        self.root = self.storage.create_user(
            "root", "password123", is_admin=True, is_root_admin=True,
        )
        self.jane = self.storage.create_user("jane", "password123")
        self.storage.set_user_approval_status(self.jane.id, APPROVAL_APPROVED)
        self.app = create_app(
            storage=self.storage, usc_client=_USCClient(), start_poller=False,
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def login(self, user) -> None:
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = user.id
            sess["csrf_token"] = "t"

    def menu(self) -> list[str]:
        html = self.client.get("/settings").get_data(as_text=True)
        nav = re.search(r'<nav class="nav-tile".*?</nav>', html, re.S).group(0)
        return re.findall(r"<a [^>]*>([^<]+)</a>", nav)

    def save_features(self, *shown: str) -> None:
        self.client.post("/root/action", data={
            "csrf_token": "t", "action": "features", "show": list(shown),
        })

    def test_an_existing_site_switches_once_then_keeps_choices(self) -> None:
        # A site from before this version: everything saved as visible.
        with self.storage._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, 'hide_ratings', "
                         "'hide_extension')", (VISIBILITY_MARKER,))
        for key in DEFAULT_VISIBILITY:
            if key not in ("hide_ratings", "hide_extension"):
                self.storage.set_setting(key, "0")
        self.storage.set_setting("poll_interval_seconds", "45")
        settings = Storage(self.db).get_settings()
        for key, value in DEFAULT_VISIBILITY.items():
            self.assertEqual(settings[key], value, key)
        self.assertEqual(settings["poll_interval_seconds"], "45")

        self.storage.set_setting("hide_plan", "0")
        self.assertEqual(Storage(self.db).get_setting("hide_plan"), "0")

    def test_people_see_alarms_and_nothing_else(self) -> None:
        self.login(self.jane)
        self.assertEqual(self.menu(), ["Alarms", "Find classes", "Account"])
        for url in ("/", "/lookup", "/settings"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for url in ("/plan", "/plan/programs", "/plan/graduate"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        self.assertNotIn(b"Browser extension", self.client.get("/settings").data)
        self.assertNotIn(b"Ratings from", self.client.get("/lookup").data)

    def test_root_turns_features_on_and_off(self) -> None:
        self.login(self.root)
        self.assertEqual(self.menu(), ["Alarms", "Find classes", "Account", "Root"])
        self.save_features("alarms", "search", "plan", "programs", "ratings", "extension")
        self.login(self.jane)
        self.assertEqual(
            self.menu(), ["Alarms", "Find classes", "My plan", "Programs", "Account"]
        )
        self.assertEqual(self.client.get("/plan/programs").status_code, 200)
        self.assertEqual(self.client.get("/plan/graduate").status_code, 404)
        self.assertIn(b"Browser extension", self.client.get("/settings").data)

        self.login(self.root)
        self.save_features("search")
        self.login(self.jane)
        self.assertEqual(self.menu(), ["Find classes", "Account"])
        self.assertEqual(self.client.get("/").status_code, 404)

    def test_made_up_forwarded_addresses_share_one_login_limit(self) -> None:
        def sign_in(password: str, forwarded: str) -> bool:
            with self.client.session_transaction() as sess:
                sess["csrf_token"] = "t"
            self.client.post(
                "/login",
                data={"csrf_token": "t", "username": "jane", "password": password},
                headers={"X-Forwarded-For": forwarded},
            )
            return self.client.get("/settings").status_code == 200

        for n in range(12):
            sign_in("wrong", f"10.0.0.{n}, 203.0.113.9")
        self.assertFalse(sign_in("password123", "10.9.9.9, 203.0.113.9"))
        # Someone at another address is not locked out.
        self.assertTrue(sign_in("password123", "198.51.100.4"))

    def test_update_keeps_the_servers_degree_page(self) -> None:
        app_root = Path(self.tmp.name) / "app"
        page = app_root / updater.DEGREE_PAGE
        saved = updater.backup_path(Path(self.tmp.name)) / updater.DEGREE_PAGE
        for path, text in ((page, updater.DEGREE_PAGE_STAND_IN), (saved, "original")):
            path.parent.mkdir(parents=True)
            path.write_text(text)
        self.assertTrue(updater.restore_degree_page(Path(self.tmp.name), app_root))
        self.assertEqual(page.read_text(), "original")
        self.assertFalse(updater.restore_degree_page(Path(self.tmp.name), app_root))


if __name__ == "__main__":
    unittest.main()
