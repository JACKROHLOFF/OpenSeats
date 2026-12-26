"""Pages are compressed, and the shared stylesheet is cached and versioned."""

from __future__ import annotations

import gzip
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.web import create_app  # noqa: E402


class WebDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(Path(self.tmp.name) / "w.db")
        self.addCleanup(self.storage.close)
        self.app = create_app(storage=self.storage, start_poller=False)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def get(self, url, gzip_ok=True):
        headers = {"Accept-Encoding": "gzip, br"} if gzip_ok else {}
        response = self.client.get(url, headers=headers)
        self.addCleanup(response.close)
        return response

    def test_html_is_gzipped_when_accepted(self):
        response = self.get("/login")
        self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", response.headers.get("Vary", ""))
        html = gzip.decompress(response.data)
        self.assertIn(b"<html", html)
        self.assertLess(len(response.data), len(html) / 2)

    def test_plain_response_without_accept_encoding(self):
        response = self.get("/login", gzip_ok=False)
        self.assertIsNone(response.headers.get("Content-Encoding"))
        self.assertIn(b"<html", response.data)

    def test_small_and_non_text_responses_are_left_alone(self):
        response = self.get("/healthz")
        self.assertIsNone(response.headers.get("Content-Encoding"))

    def test_stylesheet_is_linked_with_content_hash_and_cached(self):
        html = self.get("/login", gzip_ok=False).get_data(as_text=True)
        self.assertNotIn("<style>\n    :root", html)
        href = re.search(r'href="(/static/app\.css\?v=[0-9a-f]{12})"', html).group(1)
        css = self.get(href)
        self.assertEqual(css.status_code, 200)
        self.assertEqual(css.headers.get("Content-Encoding"), "gzip")
        self.assertIn("max-age=31536000", css.headers.get("Cache-Control", ""))
        self.assertIn(b":root", gzip.decompress(css.data))

    def test_stylesheet_does_not_vary_by_session(self):
        # Audit, Nov 2026: browsers re-downloaded the stylesheet on 8 of 10
        # page loads because static responses carried "Vary: Cookie".
        html = self.get("/login", gzip_ok=False).get_data(as_text=True)
        self.assertIn("csrf_token", html)  # the page itself has a session
        href = re.search(r'href="(/static/app\.css\?v=[0-9a-f]{12})"', html).group(1)
        css = self.get(href)
        self.assertNotIn("Cookie", css.headers.get("Vary", ""))
        self.assertIsNone(css.headers.get("Set-Cookie"))

    def test_unknown_urls_get_a_tiny_404_without_session_or_database(self):
        calls = []
        real = self.storage._connect

        def counting():
            calls.append(1)
            return real()

        self.storage._connect = counting
        for method, url in (("GET", "/wp-login.php"), ("GET", "/.env"),
                            ("POST", "/xmlrpc.php"), ("GET", "/static/nope.js")):
            response = self.client.open(url, method=method,
                                        headers={"Accept-Encoding": "gzip"})
            self.addCleanup(response.close)
            self.assertIn(response.status_code, (404, 405), url)
            self.assertLess(len(response.data), 1024, url)
            self.assertIsNone(response.headers.get("Set-Cookie"), url)
        self.storage._connect = real
        # Only the maintenance-mode check may read a setting.
        self.assertLessEqual(len(calls), 4)

    def test_real_page_404_keeps_the_full_error_page(self):
        # A page that exists but is hidden still shows the site's own error
        # page, with navigation, to signed-in people.
        user = self.storage.create_user("delivery-user", "password123")
        self.storage.set_setting("hide_plan", "1")
        with self.client.session_transaction() as sess:
            sess["user_id"] = user.id
        response = self.get("/plan", gzip_ok=False)
        self.assertEqual(response.status_code, 404)
        self.assertGreater(len(response.data), 1024)
        self.assertIn(b"That page doesn", response.data)

    def test_revalidated_stylesheet_is_not_compressed(self):
        first = self.get("/static/app.css")
        etag = first.headers.get("ETag")
        self.assertTrue(etag)
        again = self.client.get(
            "/static/app.css",
            headers={"If-None-Match": etag, "Accept-Encoding": "gzip"},
        )
        self.addCleanup(again.close)
        self.assertEqual(again.status_code, 304)
        self.assertIsNone(again.headers.get("Content-Encoding"))


if __name__ == "__main__":
    unittest.main()
