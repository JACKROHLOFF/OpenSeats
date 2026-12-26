"""Web-flow tests for hidden sections and sub-tabs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usc_alarm.storage import Storage, APPROVAL_APPROVED
from usc_alarm.usc_api import TermInfo
from usc_alarm.web import create_app


class _USCClient:
    def get_active_terms(self):
        return [TermInfo(20263, "Fall", 2026, "active")]


class HiddenSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tmp.name) / "web.db")
        self.usc = _USCClient()
        self.app = create_app(
            storage=self.storage,
            usc_client=self.usc,
            start_poller=False,
        )
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

        # Create a standard user
        self._post(
            "/register",
            {
                "username": "jane",
                "email": "jane@example.com",
                "password": "password123",
                "confirm_password": "password123",
            },
            follow_redirects=True,
        )
        # Verify the user exists and approve them
        self.user = self.storage.get_user_by_username("jane")
        self.storage.set_user_approval_status(self.user.id, APPROVAL_APPROVED)

        # Create a root admin user
        self.storage.create_user("root_admin", "password123", is_admin=True, is_root_admin=True)

        # Log in as jane by default
        self.login_as("jane")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _csrf(self) -> str:
        with self.client.session_transaction() as session:
            return session.get("csrf_token", "")

    def _post(self, url: str, data: dict | None = None, **kwargs):
        self.client.get("/login")
        values = dict(data or {})
        values.setdefault("csrf_token", self._csrf())
        return self.client.post(url, data=values, **kwargs)

    def login_as(self, username: str) -> None:
        # Clear session to bypass active login gate
        with self.client.session_transaction() as session:
            session.clear()
        self._post(
            "/login",
            {
                "username": username,
                "password": "password123",
            },
            follow_redirects=True,
        )

    def test_plan_hiding(self) -> None:
        # Default is visible
        self.storage.set_setting("hide_plan", "0")
        res = self.client.get("/plan")
        self.assertEqual(res.status_code, 200)

        # Hide it
        self.storage.set_setting("hide_plan", "1")
        res = self.client.get("/plan")
        self.assertEqual(res.status_code, 404)

        # Root admin can still access it even if hidden
        self.login_as("root_admin")
        res = self.client.get("/plan")
        self.assertEqual(res.status_code, 200)

    def test_explore_and_sub_hiding(self) -> None:
        # Default is visible
        self.storage.set_setting("hide_explore", "0")
        self.storage.set_setting("hide_sub_programs", "0")
        self.storage.set_setting("hide_sub_graduate", "0")
        self.assertEqual(self.client.get("/plan/programs").status_code, 200)
        self.assertEqual(self.client.get("/plan/graduate").status_code, 200)

        # Hide programs subtab
        self.storage.set_setting("hide_sub_programs", "1")
        self.assertEqual(self.client.get("/plan/programs").status_code, 404)
        self.assertEqual(self.client.get("/plan/graduate").status_code, 200)

        # Hide explore completely
        self.storage.set_setting("hide_sub_programs", "0")
        self.storage.set_setting("hide_explore", "1")
        self.assertEqual(self.client.get("/plan/programs").status_code, 404)
        self.assertEqual(self.client.get("/plan/graduate").status_code, 404)

    def test_schedule_and_sub_hiding(self) -> None:
        # Default is visible
        self.storage.set_setting("hide_schedule", "0")
        self.storage.set_setting("hide_sub_find_classes", "0")
        self.storage.set_setting("hide_sub_seat_alerts", "0")
        self.assertEqual(self.client.get("/lookup").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)

        # Hide find classes
        self.storage.set_setting("hide_sub_find_classes", "1")
        self.assertEqual(self.client.get("/lookup").status_code, 404)
        self.assertEqual(self.client.get("/").status_code, 200)

        # Hide seat alerts
        self.storage.set_setting("hide_sub_find_classes", "0")
        self.storage.set_setting("hide_sub_seat_alerts", "1")
        self.assertEqual(self.client.get("/").status_code, 404)
        self.assertEqual(self.client.get("/lookup").status_code, 200)

        # Hide schedule completely
        self.storage.set_setting("hide_sub_seat_alerts", "0")
        self.storage.set_setting("hide_schedule", "1")
        self.assertEqual(self.client.get("/lookup").status_code, 404)
        self.assertEqual(self.client.get("/").status_code, 404)

    def test_poller_control_on_hide(self) -> None:
        # Root admin login to post actions
        self.login_as("root_admin")

        self.storage.set_setting("hide_schedule", "0")
        self.storage.set_setting("hide_sub_seat_alerts", "0")
        self.app.poller.stop()

        # Action: hide schedule
        self._post("/root/action", {"action": "hide_schedule", "hidden": "1"})
        self.assertEqual(self.storage.get_setting("hide_schedule"), "1")
        self.assertFalse(self.app.poller.running)

        # Action: show schedule
        self._post("/root/action", {"action": "hide_schedule", "hidden": "0"})
        self.assertEqual(self.storage.get_setting("hide_schedule"), "0")

        # Action: hide seat alerts
        self._post("/root/action", {"action": "hide_sub_seat_alerts", "hidden": "1"})
        self.assertEqual(self.storage.get_setting("hide_sub_seat_alerts"), "1")
        self.assertFalse(self.app.poller.running)
