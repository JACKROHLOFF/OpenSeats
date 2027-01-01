"""The temporary performance audit records the right things and nothing private."""

from __future__ import annotations

import io
import json
import logging
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from test_new_sections import FakeUSC, section  # noqa: E402

from usc_alarm import audit_log  # noqa: E402
from usc_alarm.poller import Poller  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.web import create_app  # noqa: E402

TERM = 20271
PRIVATE = ("auditroot", "audit-student", "student@example.com", "root@example.com",
           "ECON-203", "secret-topic-123", "password")


def audit_json(data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        return bundle.read("audit.json")


class _NoSend:
    """Alert delivery that never leaves the process."""

    def __init__(self, *args):
        pass

    def watcher_has_channel(self, watcher):
        return True

    def _ok(self, *args, **kwargs):
        from usc_alarm.notify import NotifyResult

        return NotifyResult(True, "not sent (test)")

    notify_seat_open = notify_cancelled = notify_d_clearance_removed = _ok
    notify_new_sections = _ok


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(Path(self.tmp.name) / "a.db")
        self.addCleanup(self.storage.close)
        self.usc = FakeUSC()
        self.usc.listing[(TERM, "ECON-203")] = [section("26028", course_code="ECON-203")]
        self.app = create_app(storage=self.storage, usc_client=self.usc, start_poller=False)
        self.app.config["TESTING"] = True
        self.audit = audit_log.install(self.app)
        self.addCleanup(audit_log.uninstall)
        self.client = self.app.test_client()
        self.client.get("/login")
        self.post("/register", {"username": "auditroot", "email": "root@example.com",
                                "password": "password123", "confirm_password": "password123"})
        self.root = self.storage.get_user_by_username("auditroot")

    def post(self, url, data):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token", "")
        response = self.client.post(url, data={**data, "csrf_token": token})
        response.close()
        return response

    def export(self) -> dict:
        response = self.client.get("/root/audit/download")
        self.assertEqual(response.status_code, 200)
        self.assertIn("coursepilot-audit-", response.headers["Content-Disposition"])
        doc = json.loads(audit_json(response.data))
        response.close()
        return doc

    def windows(self, doc):
        return [r for r in doc["records"] if r["kind"] == "window"]

    def merged(self, doc, field):
        out: dict = {}
        for window in self.windows(doc):
            for key, value in window[field].items():
                out.setdefault(key, []).append(value)
        return out

    def test_records_routes_storage_and_sizes(self):
        for _ in range(3):
            self.client.get("/").close()
        self.client.get(f"/lookup?term_code={TERM}&course_code=ECON-203&q=private-text").close()
        doc = self.export()
        requests_seen = self.merged(doc, "requests")
        dashboard = requests_seen["GET dashboard"][0]
        self.assertEqual(dashboard["n"], 3)
        self.assertEqual(dashboard["status"], {"2xx": 3})
        self.assertGreater(dashboard["bytes_sum"], 0)
        self.assertGreater(dashboard["db_calls"], 0)
        self.assertIn("GET lookup", requests_seen)
        storage_seen = self.merged(doc, "storage")
        self.assertIn("get_user", storage_seen)
        self.assertIn("start", [r["kind"] for r in doc["records"]])
        self.assertIn("users", doc["now"]["database"]["tables"])

    def test_export_contains_nothing_private(self):
        student = self.storage.create_user("audit-student", "password123")
        self.storage.update_user_notify_settings(
            student.id, ntfy_topic="secret-topic-123",
            alert_email="student@example.com", reminder_interval_seconds=900,
        )
        self.storage.add_watch(student.id, TERM, "ECON-203", "26028")
        self.client.get(f"/lookup?term_code={TERM}&course_code=ECON-203").close()
        Poller(self.storage, self.usc, delivery_factory=_NoSend).poll_once()
        text = audit_json(self.client.get("/root/audit/download").data).decode()
        for value in PRIVATE:
            self.assertNotIn(value, text)

    def test_outbound_http_is_recorded_without_paths_or_topics(self):
        def fake_transport(adapter, prepared, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.headers["Content-Length"] = "42"
            response._content = b""
            response.url = prepared.url
            return response

        with patch.object(audit_log, "_transport", fake_transport):
            with requests.Session() as http:
                http.get("https://classes.usc.edu/api/Courses/Course?termCode=1&courseCode=ECON-203")
                http.post("https://ntfy.sh/secret-topic-123", data=b"x")
        doc = self.export()
        out = self.merged(doc, "http_out")
        usc = out["classes.usc.edu/api/Courses/Course"][0]
        self.assertEqual(usc["bytes_sum"], 42)
        self.assertEqual(usc["status"], {"200": 1})
        self.assertEqual(usc["callers"], {"thread:MainThread": 1})
        self.assertIn("ntfy.sh/…", out)
        self.assertNotIn("secret-topic-123", json.dumps(doc))

    def test_poll_and_alert_timing(self):
        self.storage.update_user_notify_settings(
            self.root.id, ntfy_topic="", alert_email="", reminder_interval_seconds=900,
        )
        self.storage.add_watch(self.root.id, TERM, "ECON-203", "26028")
        poller = Poller(self.storage, self.usc, delivery_factory=_NoSend)
        poller.poll_once()
        poller.poll_once()
        window = self.windows(self.export())[-1]
        self.assertEqual(window["polls"]["n"], 2)
        self.assertEqual(window["poll_gaps"]["n"], 1)

    def test_beacon_is_csrf_protected_and_validated(self):
        with self.client.session_transaction() as sess:
            token = sess.get("csrf_token", "")
        metrics = {"e": "dashboard", "ttfb": 120, "dcl": 400, "load": 650, "tx": 9000,
                   "css": "cache", "w": 390, "ct": "4g", "dm": 2}
        ok = self.client.post("/audit/beacon", data={"csrf_token": token, "m": json.dumps(metrics)})
        self.assertEqual(ok.status_code, 204)
        ok.close()
        bad = self.client.post("/audit/beacon", data={"m": json.dumps(metrics)})
        self.assertNotEqual(bad.status_code, 204)
        bad.close()
        junk = self.client.post("/audit/beacon", data={"csrf_token": token, "m": "{not json"})
        self.assertEqual(junk.status_code, 204)
        junk.close()
        unknown = self.client.post("/audit/beacon", data={"csrf_token": token,
                                                          "m": json.dumps({"e": "/etc/passwd"})})
        unknown.close()
        beacons = self.merged(self.export(), "beacons")
        self.assertEqual(list(beacons), ["dashboard"])
        b = beacons["dashboard"][0]
        self.assertEqual(b["ttfb"]["n"], 1)
        self.assertEqual(b["css_from_cache"], 1)
        self.assertEqual(b["narrow_screens"], 1)
        self.assertEqual(b["connection"], {"4g": 1})
        self.assertEqual(b["low_memory_devices"], 1)

    def test_pages_carry_the_beacon_only_while_active(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("/audit/beacon", html)
        self.audit.stop()
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("/audit/beacon", html)

    def test_download_and_stop_are_root_only(self):
        student = self.storage.create_user("audit-student", "password123")
        other = self.app.test_client()
        other.get("/login").close()
        with other.session_transaction() as sess:
            sess["user_id"] = student.id
            token = sess["csrf_token"]
        self.assertEqual(other.get("/root/audit/download").status_code, 403)
        self.assertEqual(
            other.post("/root/audit/stop", data={"csrf_token": token}).status_code, 403
        )
        self.assertTrue(self.audit.active)
        self.post("/root/audit/stop", {})
        self.assertFalse(self.audit.active)

    def test_errors_keep_location_not_message(self):
        logger = logging.getLogger("usc_alarm.poller")
        try:
            raise ValueError("student@example.com ECON-203")
        except ValueError:
            logger.exception("Fetch failed for %s", "ECON-203")
        text = audit_json(self.client.get("/root/audit/download").data).decode()
        self.assertIn("Fetch failed for %s", text)
        self.assertIn("ValueError", text)
        self.assertNotIn("student@example.com", text)

    def test_system_sample_is_written(self):
        self.audit.sample()
        samples = [r for r in self.export()["records"] if r["kind"] == "sample"]
        self.assertEqual(len(samples), 1)
        for key in ("cpu_percent", "threads", "db_mb", "wal_mb", "rss_peak_mb"):
            self.assertIn(key, samples[0])

    def test_profiler_finds_busy_app_code(self):
        import threading
        import time as _time

        from usc_alarm import stars_parser

        data = {"header": {}, "units": {"required": 128, "earned": 64},
                "sections": [{"kind": "major", "status": "OK"}] * 500}
        stop = threading.Event()

        def busy():
            while not stop.is_set():
                stars_parser.summarize(data)

        worker = threading.Thread(target=busy, name="waitress-3")
        worker.start()
        try:
            names = {worker.ident: worker.name}
            for _ in range(40):
                self.audit.profile_tick(names)
                _time.sleep(0.005)
        finally:
            stop.set()
            worker.join()
        window = self.windows(self.export())[-1]
        top = dict(window["profile"]["top"])
        hits = {k: v for k, v in top.items() if "summarize" in k}
        self.assertTrue(hits, top)
        self.assertTrue(all(k.startswith("waitress | cpu | stars_parser.py:") for k in hits), hits)
        self.assertGreater(window["profile"]["busy_samples"], 0)

    def test_profiler_skips_idle_background_loops(self):
        poller = Poller(self.storage, self.usc, delivery_factory=_NoSend)
        poller.start()
        try:
            import time as _time
            _time.sleep(0.2)
            for _ in range(10):
                self.audit.profile_tick({poller._thread.ident: "usc-poller"})
        finally:
            poller.stop()
        window = self.windows(self.export())[-1]
        self.assertFalse(
            [k for k, _ in window["profile"]["top"] if "_run_loop" in k.split(" < ")[0]]
        )

    def usc_transport(self, script):
        """A fake transport that plays ``script`` (exceptions or JSON bodies)."""
        calls = []

        def transport(adapter, prepared, **kwargs):
            calls.append(prepared.url)
            step = script[min(len(calls), len(script)) - 1]
            if isinstance(step, Exception):
                raise step
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(step).encode()
            response.url = prepared.url
            return response

        return transport

    def test_usc_fetch_outcomes_count_tries(self):
        from usc_alarm.usc_api import USCAPIError, USCClient

        course = {"fullCourseName": "Econ", "sections": []}
        client = USCClient()
        client.min_request_gap = 0
        stall = requests.exceptions.ReadTimeout("stuck")
        with patch("usc_alarm.usc_api.time.sleep"):
            with patch.object(audit_log, "_transport", self.usc_transport([stall, course])):
                client.get_course(TERM, "ECON-203")
            with patch.object(audit_log, "_transport", self.usc_transport([stall, stall])):
                with self.assertRaises(USCAPIError):
                    client.get_course(TERM, "ECON-203")
        window = self.windows(self.export())[-1]
        self.assertEqual(set(window["usc_fetches"]),
                         {"ok | tries=2", "failed:ReadTimeout | tries=2"})
        usc = window["http_out"]["classes.usc.edu/api/Courses/Course"]
        self.assertEqual(usc["status"], {"ReadTimeout": 3, "200": 1})
        self.assertIn("conn", usc)
        self.assertEqual(usc["idle_ms_before"]["error"]["n"] + usc["idle_ms_before"]["ok"]["n"], 3)

    def test_course_freshness_counts_only_poll_checks(self):
        from usc_alarm.usc_api import USCClient

        course = {"fullCourseName": "Econ", "sections": []}
        client = USCClient()
        client.min_request_gap = 0
        with patch.object(audit_log, "_transport", self.usc_transport([course])):
            client.get_sections(TERM, "ECON-203")  # a page lookup: not counted
            self.assertIsNone(self.audit.stalest_course_s())
            self.audit.local.in_poll = True
            try:
                client.get_sections(TERM, "ECON-203")
                client.get_sections(TERM, "ECON-203")
            finally:
                self.audit.local.in_poll = False
        self.assertIsNotNone(self.audit.stalest_course_s())
        doc = self.export()
        window = self.windows(doc)[-1]
        self.assertEqual(window["course_check_gaps"]["n"], 1)
        self.assertIsNotNone(window["stalest_course_s"])
        self.assertNotIn("ECON-203", json.dumps(doc))
        self.assertEqual(doc["format"], "coursepilot-audit-3")

    def test_concurrency_and_slow_storage(self):
        self.client.get("/").close()
        self.audit.record_storage("update_tracked_states", 80.0)
        self.audit.record_storage("get_setting", 1.0)
        window = self.windows(self.export())[-1]
        self.assertGreaterEqual(window["inflight_max"], 1)
        self.assertEqual([r["method"] for r in window["slow_storage"]], ["update_tracked_states"])

    def test_profiler_calls_sleeping_app_code_waiting(self):
        import threading
        import time as _time

        from usc_alarm.usc_api import USCClient

        client = USCClient()
        client._next_request_at = _time.monotonic() + 0.5  # _wait_turn sleeps
        worker = threading.Thread(target=client._wait_turn, name="usc-poller")
        worker.start()
        try:
            _time.sleep(0.05)
            self.audit.profile_tick({worker.ident: "usc-poller"})
        finally:
            worker.join()
        keys = [k for k, _ in self.windows(self.export())[-1]["profile"]["top"]]
        self.assertTrue(any(k.startswith("usc-poller | wait | usc_api.py:_wait_turn") for k in keys), keys)

    def test_system_readers_tolerate_missing_proc(self):
        self.assertEqual(audit_log._thread_kind("waitress-12"), "waitress")
        self.assertEqual(audit_log._thread_kind("usc-poller"), "usc-poller")
        self.assertIsNone(audit_log._read_psi("/nonexistent/pressure"))
        psi = Path(self.tmp.name) / "psi"
        psi.write_text("some avg10=1.00 avg60=2.50 avg300=0.10 total=1\n"
                       "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        self.assertEqual(audit_log._read_psi(str(psi)), 2.5)
        self.audit.sample()
        self.audit.sample()  # the second sample has deltas where /proc exists

    def test_root_portal_card(self):
        html = self.client.get("/root").get_data(as_text=True)
        self.assertIn("Performance audit", html)
        self.assertIn("Download audit + code", html)

    def test_expired_audit_does_not_install(self):
        audit_log.uninstall()
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.storage.set_setting("audit_until", past)
        self.assertIsNone(audit_log.install(self.app))
        self.assertIsNone(audit_log.current())

    def restart(self):
        """A fresh process: hooks can only go into an app that hasn't served."""
        audit_log.uninstall()
        self.app = create_app(storage=self.storage, usc_client=self.usc,
                              start_poller=False)
        return audit_log.install(self.app)

    def test_new_release_starts_a_new_week_and_keeps_the_last_one(self):
        self.client.get("/").close()
        self.export()
        past = datetime.now(timezone.utc) - timedelta(days=30)
        self.storage.set_setting("audit_started_at", past.isoformat())
        self.storage.set_setting("audit_until", (past + timedelta(days=7)).isoformat())
        self.storage.set_setting("audit_run", "")  # as left by 1.12
        folder = Path(self.tmp.name) / "audit"
        old = (folder / "audit.jsonl").read_text()

        audit = self.restart()
        self.assertTrue(audit.active)
        left = audit.until - datetime.now(timezone.utc)
        self.assertGreater(left, timedelta(days=6, hours=23))
        kept = folder / f"audit-{past.isoformat()[:19].replace(':', '')}.jsonl"
        self.assertEqual(kept.read_text(), old)
        self.assertEqual(len((folder / "audit.jsonl").read_text().splitlines()), 1)

        # A restart during the week carries on with the same run.
        self.assertEqual(self.restart().until, audit.until)

    def test_start_button_begins_a_new_run_after_a_restart(self):
        with patch("usc_alarm.updater.schedule_process_exit") as restart:
            self.post("/root/audit/start", {})  # one is running: refused
            restart.assert_not_called()
            self.post("/root/audit/stop", {})
            self.assertIn("Start a new one",
                          self.client.get("/root").get_data(as_text=True))
            self.post("/root/audit/start", {})
            restart.assert_called_once()
        self.assertTrue(self.restart().active)

    def test_start_is_root_only(self):
        student = self.storage.create_user("audit-student", "password123")
        other = self.app.test_client()
        other.get("/login").close()
        with other.session_transaction() as sess:
            sess["user_id"] = student.id
            token = sess["csrf_token"]
        self.assertEqual(
            other.post("/root/audit/start", data={"csrf_token": token}).status_code, 403
        )

    def test_seat_changes_alert_lag_and_cache_headers(self):
        from usc_alarm.notify import AlertDelivery, NotifyResult, Notifier
        from usc_alarm.usc_api import USCClient

        self.storage.update_user_notify_settings(
            self.root.id, ntfy_topic="secret-topic-123", alert_email="",
            reminder_interval_seconds=900,
        )
        self.storage.add_watch(self.root.id, TERM, "ECON-203", "26028")
        client = USCClient()
        client.min_request_gap = 0
        poller = Poller(self.storage, client,
                        delivery_factory=lambda: AlertDelivery(self.storage))

        def listing(registered):
            return {"fullCourseName": "Econ", "sections": [
                {"sisSectionId": "26028", "registeredSeats": registered, "totalSeats": 30}]}

        def transport(adapter, prepared, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(listing(self.registered)).encode()
            response.headers.update({"CF-Cache-Status": "DYNAMIC", "Age": "7", "ETag": "x"})
            response.url = prepared.url
            return response

        with patch.object(audit_log, "_transport", transport), \
                patch.object(Notifier, "_publish", lambda *a, **k: NotifyResult(True, "ok")):
            for self.registered in (30, 30, 29, 28):
                poller.poll_once()
        doc = self.export()
        window = self.windows(doc)[-1]
        self.assertEqual(window["seat_changes"]["changed"], 2)
        self.assertEqual(sum(window["seat_changes"]["by_minute"]), 2)
        self.assertEqual(window["seat_changes"]["gap"]["n"], 1)
        self.assertEqual(window["alert_lag"]["n"], 1)
        self.assertEqual(window["poll_shape"], {"all": 4})
        self.assertEqual(window["usc_cache"]["status"]["cf:DYNAMIC"], 5)  # 4 + re-check
        self.assertEqual(window["usc_cache"]["age_s"]["ms_max"], 7)
        for value in PRIVATE:
            self.assertNotIn(value, json.dumps(doc))

    def test_connections_are_told_apart(self):
        """The audit must watch the pool requests really uses. (It once
        looked up a different one, and called every connection reused.)"""
        opened = iter([1, 0, 0])

        def transport(adapter, prepared, **kwargs):
            pool = adapter.get_connection_with_tls_context(
                prepared, kwargs.get("verify", True),
                proxies=kwargs.get("proxies"), cert=kwargs.get("cert"))
            pool.num_connections += next(opened)
            response = requests.Response()
            response.status_code = 200
            response._content = b"{}"
            response.url = prepared.url
            return response

        with patch.object(audit_log, "_transport", transport):
            with requests.Session() as http:
                for _ in range(3):
                    http.get("https://classes.usc.edu/")
        conn = self.windows(self.export())[-1]["http_out"]["classes.usc.edu/"]["conn"]
        self.assertEqual(conn, {"new": {"200": 1}, "reused": {"200": 2}})

    def test_uninstall_restores_everything(self):
        from usc_alarm.storage import Storage as S

        wrapped = S._connect
        audit_log.uninstall()
        self.assertIsNot(S._connect, wrapped)
        self.assertEqual(audit_log._restore, [])
        self.assertIsNone(audit_log.current())


if __name__ == "__main__":
    unittest.main()
