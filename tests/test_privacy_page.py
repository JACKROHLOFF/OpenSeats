"""Public privacy policy page linked from the Chrome Web Store listing."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from usc_alarm.storage import Storage
from usc_alarm.web import create_app


class PrivacyPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tempdir.name) / "privacy.db")
        self.app = create_app(storage=self.storage, start_poller=False)
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_privacy_page_is_public(self) -> None:
        response = self.client.get("/privacy")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Privacy policy", body)
        self.assertIn("webreg.usc.edu", body)

    def test_privacy_page_survives_maintenance_mode(self) -> None:
        self.storage.set_setting("maintenance_mode", "1")
        response = self.client.get("/privacy")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Privacy policy", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
