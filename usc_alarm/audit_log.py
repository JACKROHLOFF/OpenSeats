"""Performance audit: measure the live server for a week, then stop.

A run starts by itself when a release changes ``AUDIT_RUN``, or from the Root
page. Earlier runs are kept next to it, named by the day they started.

Temporary by design. ``install`` hooks into the app from the outside (Flask
hooks, a WSGI wrapper, and wrappers around storage, outbound HTTP, SMTP, the
poller, the USC client, and alert delivery), so removing the audit means
deleting this file,
its two calls in ``web.create_app``, the beacon block in ``base.html``, and
the card in ``root.html``.

What it records is aggregate and anonymous: route names (never URLs or query
strings), counts, timings, sizes, status codes, hosts contacted, and error
*locations* (exception type plus file:line, never messages or values). No
usernames, emails, IPs, course codes, or free text are written. Course keys are held in memory only, to
time how stale each course's data gets; they are never written. Ten-minute
windows are appended to ``data/audit/audit.jsonl``; the root admin downloads
everything as one zip: audit.json, and the code this server runs.
"""

from __future__ import annotations

import io
import json
import linecache
import logging
import os
import platform
import resource
import shutil
import smtplib
import sys
import threading
import time
import traceback
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

AUDIT_DAYS = 7
# Change this in a release that should be measured: the first start afterwards
# begins a new week. Restarts within the week carry on with the same run.
AUDIT_RUN = "1.15.1"
WINDOW_SECONDS = 10 * 60
SAMPLE_SECONDS = 5 * 60
MAX_FILE_BYTES = 40 * 1024 * 1024
SLOW_KEEP = 12
# Sampling profiler: how often to look at every thread's stack, how many app
# frames to keep per sample, and how many distinct stacks to report.
# Twice a second is plenty over a week; ten times a second made the audit
# itself two thirds of the CPU it measured (Nov 2026).
PROFILE_INTERVAL_S = 0.5
PROFILE_DEPTH = 6
PROFILE_MAX_KEYS = 4000
PROFILE_TOP = 150
# Format 2 (1.11.6) adds: usc_fetches, course_check_gaps, stalest_course_s,
# inflight_max, slow_storage, per-host connection reuse and idle time, and
# per-thread CPU, CPU steal/iowait, pressure stall and disk I/O in samples.
# Format 3 (1.13.0) adds: alert_lag, seat_changes, usc_cache, poll_shape, and a
# correct new/reused split for connections (format 2 always said "reused").
EXPORT_FORMAT = "coursepilot-audit-3"
SLOW_STORAGE_MS = 50
USC_HOST = "classes.usc.edu"
# A course the poller hasn't tried for this long is no longer watched and
# stops counting toward stalest_course_s.
FRESHNESS_FORGET_S = 600
_APP_DIR = os.sep + "usc_alarm" + os.sep
_WAIT_CALLS = frozenset({
    "wait", "sleep", "select", "poll", "epoll", "recv", "recv_into", "read",
    "readinto", "readline", "accept", "acquire", "_wait_for_tstate_lock",
    "do_handshake", "connect", "getaddrinfo", "create_connection", "sendall",
    "send", "flush", "fsync",
})
_IDLE_LOOPS = frozenset({"_run_loop", "_loop", "_profile_loop"})
# Upper bounds (ms) of latency buckets; the last bucket is everything above.
BUCKETS_MS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
SAFE_SETTINGS = (
    "poll_interval_seconds", "poller_paused", "hide_schedule",
    "hide_sub_seat_alerts", "registration_open", "approval_required",
)
KNOWN_HTTP_PATHS = {
    "classes.usc.edu": ("/api/Courses/Course", "/api/Terms/Active", "/api/Terms/All"),
}

from usc_alarm import source_snapshot

logger = logging.getLogger(__name__)
_now = lambda: datetime.now(timezone.utc)  # noqa: E731


def _bucket(hist: list[int], ms: float) -> None:
    for i, bound in enumerate(BUCKETS_MS):
        if ms <= bound:
            hist[i] += 1
            return
    hist[-1] += 1


def _timing() -> dict[str, Any]:
    return {"n": 0, "ms_sum": 0.0, "ms_max": 0.0, "hist": [0] * (len(BUCKETS_MS) + 1)}


def _add(t: dict[str, Any], ms: float) -> None:
    t["n"] += 1
    t["ms_sum"] += ms
    t["ms_max"] = max(t["ms_max"], ms)
    _bucket(t["hist"], ms)


def _round(obj: Any) -> Any:
    if isinstance(obj, float):
        return round(obj, 2)
    if isinstance(obj, dict):
        return {k: _round(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round(v) for v in obj]
    return obj


class _Window:
    def __init__(self) -> None:
        self.started = _now()
        self.requests: dict[str, dict[str, Any]] = {}
        self.storage: dict[str, dict[str, Any]] = {}
        self.http_out: dict[str, dict[str, Any]] = {}
        self.polls = _timing()
        self.poll_gaps = _timing()
        self.alerts: dict[str, dict[str, Any]] = {}
        self.smtp = _timing()
        self.smtp_fail = 0
        self.errors: dict[str, int] = {}
        self.rate_limits: list[dict[str, Any]] = []
        self.beacons: dict[str, dict[str, Any]] = {}
        self.clients: dict[str, int] = {}
        self.slow: list[dict[str, Any]] = []
        self.profile: dict[str, int] = {}
        self.profile_samples = 0
        self.usc_fetches: dict[str, dict[str, Any]] = {}
        self.course_check_gaps = _timing()
        self.inflight_max = 0
        self.slow_storage: list[dict[str, Any]] = []
        # USC's answer showing a change → alert accepted by ntfy or email.
        self.alert_lag = _timing()
        # How often seat numbers really change, to judge the check interval.
        self.seat_changes: dict[str, Any] = {
            "checks": 0, "changed": 0, "gap": _timing(), "by_minute": [0] * 60,
        }
        # Is USC (or its cache) serving old answers?
        self.usc_cache: dict[str, Any] = {"status": {}, "age_s": _timing()}
        # Polls by how they went: retried, stopped early, slowed down.
        self.poll_shape: dict[str, int] = {}

    def to_json(self) -> dict[str, Any]:
        return _round({
            "kind": "window",
            "start": self.started.isoformat(),
            "end": _now().isoformat(),
            "requests": self.requests,
            "storage": self.storage,
            "http_out": self.http_out,
            "polls": self.polls,
            "poll_gaps": self.poll_gaps,
            "alerts": self.alerts,
            "smtp": {**self.smtp, "failures": self.smtp_fail},
            "errors": self.errors,
            "rate_limits": self.rate_limits,
            "beacons": self.beacons,
            "clients": self.clients,
            "slowest_requests": sorted(self.slow, key=lambda r: -r["ms"]),
            "usc_fetches": self.usc_fetches,
            "course_check_gaps": self.course_check_gaps,
            "inflight_max": self.inflight_max,
            "slow_storage": sorted(self.slow_storage, key=lambda r: -r["ms"]),
            "alert_lag": self.alert_lag,
            "seat_changes": self.seat_changes,
            "usc_cache": self.usc_cache,
            "poll_shape": self.poll_shape,
            "profile": {
                "interval_ms": PROFILE_INTERVAL_S * 1000,
                "busy_samples": self.profile_samples,
                "note": "thread | cpu or wait | innermost app frame first",
                "top": sorted(self.profile.items(), key=lambda kv: -kv[1])[:PROFILE_TOP],
            },
        })


class Audit:
    """Collects into the current window; a background thread writes it out."""

    def __init__(self, storage: Any, data_dir: Path) -> None:
        self.storage = storage
        self.dir = Path(data_dir) / "audit"
        self.path = self.dir / "audit.jsonl"
        self.lock = threading.Lock()
        self.window = _Window()
        self.local = threading.local()
        self.active_users: dict[str, set[int]] = {}
        self.last_poll_start: float | None = None
        self.started_at, self.until = self._schedule()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cpu_last = self._cpu()
        self._wall_last = time.monotonic()
        self.inflight = 0
        # (term, course) -> monotonic times of the poller's last try and last
        # definitive USC answer. Memory only; never written.
        self.course_tried: dict[Any, float] = {}
        self.course_checked: dict[Any, float] = {}
        self.host_last_done: dict[str, float] = {}
        # (term, course) -> what the last listing's seats looked like, when
        # they last changed, and (poll number, time) of this poll's first
        # answer. Memory only; never written.
        self.course_seats: dict[Any, Any] = {}
        self.course_changed: dict[Any, float] = {}
        self.course_answered: dict[Any, tuple[int, float]] = {}
        self.poll_number = 0
        self._threads_last: dict[str, float] = self._thread_cpu() or {}
        self._wall_last_sample = time.monotonic()
        self._stat_last = _read_proc_stat()
        self._io_last = _read_kv("/proc/self/io")

    # ----------------------------------------------------------- schedule

    def _schedule(self) -> tuple[datetime, datetime]:
        started = self.storage.get_setting("audit_started_at", "")
        until = self.storage.get_setting("audit_until", "")
        run = self.storage.get_setting("audit_run", "")
        if not started or not until or run != AUDIT_RUN:
            self._set_aside_last_run(started)
            start = _now()
            end = start + timedelta(days=AUDIT_DAYS)
            self.storage.set_setting("audit_run", AUDIT_RUN)
            self.storage.set_setting("audit_started_at", start.isoformat())
            self.storage.set_setting("audit_until", end.isoformat())
            return start, end
        return datetime.fromisoformat(started), datetime.fromisoformat(until)

    def _set_aside_last_run(self, started: str | None) -> None:
        try:
            if not self.path.exists():
                return
            if not started:  # the Start button clears it; the file remembers
                written = datetime.fromtimestamp(
                    self.path.stat().st_mtime, timezone.utc)
                started = written.isoformat()
            kept = self.dir / f"audit-{started[:19].replace(':', '')}.jsonl"
            self.path.replace(kept)
        except OSError:
            logger.exception("Could not set the last audit aside")

    @property
    def active(self) -> bool:
        return _now() < self.until

    def stop(self) -> None:
        self.until = _now()
        self.storage.set_setting("audit_until", self.until.isoformat())
        self.flush()

    # ------------------------------------------------------------ records

    def record_request(self, endpoint: str, method: str, status: int, ms: float,
                       sent_bytes: int, db_calls: int, db_ms: float,
                       out_calls: int, out_ms: float) -> None:
        key = f"{method} {endpoint}"
        with self.lock:
            r = self.window.requests.get(key)
            if r is None:
                r = self.window.requests[key] = {
                    **_timing(), "status": {}, "bytes_sum": 0, "bytes_max": 0,
                    "db_calls": 0, "db_ms": 0.0, "out_calls": 0, "out_ms": 0.0,
                }
            _add(r, ms)
            cls = f"{status // 100}xx"
            r["status"][cls] = r["status"].get(cls, 0) + 1
            r["bytes_sum"] += sent_bytes
            r["bytes_max"] = max(r["bytes_max"], sent_bytes)
            r["db_calls"] += db_calls
            r["db_ms"] += db_ms
            r["out_calls"] += out_calls
            r["out_ms"] += out_ms
            slow = self.window.slow
            if len(slow) < SLOW_KEEP or ms > slow[-1]["ms"]:
                slow.append({"route": key, "ms": ms, "status": status,
                             "db_calls": db_calls, "db_ms": db_ms,
                             "out_calls": out_calls, "out_ms": out_ms,
                             "bytes": sent_bytes})
                slow.sort(key=lambda row: -row["ms"])
                del slow[SLOW_KEEP:]

    def record_storage(self, method: str, ms: float) -> None:
        req = getattr(self.local, "req", None)
        if req is not None:
            req["db_calls"] += 1
            req["db_ms"] += ms
        with self.lock:
            t = self.window.storage.get(method)
            if t is None:
                t = self.window.storage[method] = _timing()
            _add(t, ms)
            if ms >= SLOW_STORAGE_MS:
                slow = self.window.slow_storage
                if len(slow) < SLOW_KEEP or ms > min(r["ms"] for r in slow):
                    slow.append({"method": method, "ms": ms, "at": _now().isoformat(),
                                 "thread": _thread_kind(threading.current_thread().name),
                                 "inflight": self.inflight})
                    slow.sort(key=lambda r: -r["ms"])
                    del slow[SLOW_KEEP:]

    def record_http(self, host: str, path: str, status: str, ms: float,
                    size: int | None, caller: str, reused: bool | None = None,
                    idle_ms: float | None = None) -> None:
        req = getattr(self.local, "req", None)
        if req is not None:
            req["out_calls"] += 1
            req["out_ms"] += ms
        key = f"{host}{path}"
        with self.lock:
            h = self.window.http_out.get(key)
            if h is None:
                h = self.window.http_out[key] = {
                    **_timing(), "status": {}, "bytes_sum": 0, "callers": {},
                }
            _add(h, ms)
            h["status"][status] = h["status"].get(status, 0) + 1
            h["bytes_sum"] += size or 0
            h["callers"][caller] = h["callers"].get(caller, 0) + 1
            # Did a stall happen on a kept-alive connection, and how long had
            # this host been idle? (Stale keep-alive connections can hang.)
            if reused is not None:
                conn = h.setdefault("conn", {"reused": {}, "new": {}})
                side = conn["reused" if reused else "new"]
                side[status] = side.get(status, 0) + 1
            if idle_ms is not None:
                idle = h.setdefault("idle_ms_before", {})
                outcome = "ok" if status.isdigit() and int(status) < 500 else "error"
                if outcome not in idle:
                    idle[outcome] = _timing()
                _add(idle[outcome], idle_ms)

    def record_alert(self, kind: str, ok: bool, ms: float) -> None:
        with self.lock:
            a = self.window.alerts.get(kind)
            if a is None:
                a = self.window.alerts[kind] = {**_timing(), "ok": 0, "fail": 0}
            _add(a, ms)
            a["ok" if ok else "fail"] += 1

    def record_usc_fetch(self, outcome: str, attempts: int, ms: float) -> None:
        """One USC lookup as the app sees it: retries and backoff included."""
        key = f"{outcome} | tries={attempts}"
        with self.lock:
            t = self.window.usc_fetches.get(key)
            if t is None:
                t = self.window.usc_fetches[key] = _timing()
            _add(t, ms)

    def record_course_tried(self, key: Any) -> None:
        with self.lock:
            self.course_tried[key] = time.monotonic()

    def record_course_checked(self, key: Any) -> None:
        """A definitive USC answer for one course: time since the previous one."""
        now = time.monotonic()
        with self.lock:
            last = self.course_checked.get(key)
            self.course_checked[key] = now
            if last is not None:
                _add(self.window.course_check_gaps, (now - last) * 1000)

    def record_listing(self, key: Any, sections: Any) -> None:
        """Did this course's seats change since the poller last looked?"""
        seats = hash(tuple(
            (s.section_id, s.registered_seats, s.total_seats, s.is_cancelled)
            for s in sections
        ))
        now = time.monotonic()
        with self.lock:
            changes = self.window.seat_changes
            changes["checks"] += 1
            before = self.course_seats.get(key)
            self.course_seats[key] = seats
            if before is None or before == seats:
                return
            changes["changed"] += 1
            changes["by_minute"][_now().minute] += 1
            last = self.course_changed.get(key)
            self.course_changed[key] = now
            if last is not None:
                _add(changes["gap"], (now - last) * 1000)

    def record_alert_lag(self, term_code: Any, section: Any) -> None:
        try:
            key = (int(term_code), str(section.course_code))
        except (AttributeError, TypeError, ValueError):
            return
        with self.lock:
            seen = self.course_answered.get(key)
            if seen is not None and seen[0] == self.poll_number:
                _add(self.window.alert_lag, (time.monotonic() - seen[1]) * 1000)

    def record_usc_cache(self, headers: Any) -> None:
        state = str(headers.get("CF-Cache-Status") or "none").upper()[:12]
        age = str(headers.get("Age") or "")
        facts = [f"cf:{state}"]
        for name in ("ETag", "Last-Modified"):
            if headers.get(name):
                facts.append(f"has:{name}")
        with self.lock:
            cache = self.window.usc_cache
            for fact in facts:
                cache["status"][fact] = cache["status"].get(fact, 0) + 1
            if age.isdigit():
                _add(cache["age_s"], float(age))

    def stalest_course_s(self) -> float | None:
        """Longest any watched course has gone without a good check, right now."""
        now = time.monotonic()
        with self.lock:
            for key, at in list(self.course_tried.items()):
                if now - at > FRESHNESS_FORGET_S:
                    del self.course_tried[key]
                    for table in (self.course_checked, self.course_seats,
                                  self.course_changed, self.course_answered):
                        table.pop(key, None)
            ages = [now - self.course_checked[k] for k in self.course_tried
                    if k in self.course_checked]
            return max(ages) if ages else None

    def request_started(self) -> None:
        with self.lock:
            self.inflight += 1
            self.window.inflight_max = max(self.window.inflight_max, self.inflight)

    def request_finished(self) -> None:
        with self.lock:
            self.inflight = max(0, self.inflight - 1)

    def profile_tick(self, thread_names: dict[int, str]) -> None:
        """Sample every thread's stack once (the sampling profiler)."""
        me = threading.get_ident()
        keys = []
        for ident, frame in sys._current_frames().items():
            if ident == me:
                continue
            innermost = frame
            app_frames = []
            while frame is not None and len(app_frames) < PROFILE_DEPTH:
                filename = frame.f_code.co_filename
                if _APP_DIR in filename:
                    app_frames.append(frame)
                frame = frame.f_back
            if not app_frames:
                continue  # idle server thread, nothing of ours on the stack
            leaf = app_frames[0]
            state = "wait" if (
                innermost.f_code.co_name in _WAIT_CALLS
                # time.sleep and friends are C calls with no Python frame, so
                # the innermost frame is the app line that called them.
                or (innermost is leaf and _calls_wait(leaf))
            ) else "cpu"
            if state == "wait" and leaf.f_code.co_name in _IDLE_LOOPS:
                continue  # a background loop sleeping between runs
            parts = [f"{Path(leaf.f_code.co_filename).name}:{leaf.f_code.co_name}:{leaf.f_lineno}"]
            parts += [f"{Path(f.f_code.co_filename).name}:{f.f_code.co_name}" for f in app_frames[1:]]
            kind = _thread_kind(thread_names.get(ident, "?"))
            keys.append(f"{kind} | {state} | " + " < ".join(parts))
        if not keys:
            return
        with self.lock:
            profile = self.window.profile
            for key in keys:
                self.window.profile_samples += 1
                if key in profile or len(profile) < PROFILE_MAX_KEYS:
                    profile[key] = profile.get(key, 0) + 1
                else:
                    profile["(other stacks)"] = profile.get("(other stacks)", 0) + 1

    def _profile_loop(self) -> None:
        names: dict[int, str] = {}
        refreshed = 0.0
        while not self._stop.wait(PROFILE_INTERVAL_S):
            if not self.active:
                return
            now = time.monotonic()
            if now - refreshed > 2:
                names = {t.ident: t.name for t in threading.enumerate() if t.ident}
                refreshed = now
            try:
                self.profile_tick(names)
            except Exception:  # never let measuring break the server
                logger.debug("profile tick failed", exc_info=True)

    def record_smtp(self, ms: float, ok: bool) -> None:
        with self.lock:
            _add(self.window.smtp, ms)
            if not ok:
                self.window.smtp_fail += 1

    def record_error(self, signature: str) -> None:
        with self.lock:
            self.window.errors[signature] = self.window.errors.get(signature, 0) + 1

    def record_beacon(self, endpoint: str, m: dict[str, Any]) -> None:
        with self.lock:
            b = self.window.beacons.get(endpoint)
            if b is None:
                b = self.window.beacons[endpoint] = {
                    "ttfb": _timing(), "dom_ready": _timing(), "load": _timing(),
                    "transfer_sum": 0, "css_from_cache": 0, "css_fetched": 0,
                    "narrow_screens": 0, "connection": {}, "low_memory_devices": 0,
                }
            for field, key in (("ttfb", "ttfb"), ("dcl", "dom_ready"), ("load", "load")):
                value = m.get(field)
                if isinstance(value, (int, float)) and 0 <= value < 600000:
                    _add(b[key], float(value))
            tx = m.get("tx")
            if isinstance(tx, (int, float)) and 0 <= tx < 50_000_000:
                b["transfer_sum"] += int(tx)
            css = m.get("css")
            if css == "cache":
                b["css_from_cache"] += 1
            elif css == "net":
                b["css_fetched"] += 1
            if isinstance(m.get("w"), (int, float)) and m["w"] < 700:
                b["narrow_screens"] += 1
            ct = str(m.get("ct") or "unknown")[:8]
            if ct in {"slow-2g", "2g", "3g", "4g", "unknown"}:
                b["connection"][ct] = b["connection"].get(ct, 0) + 1
            if isinstance(m.get("dm"), (int, float)) and 0 < m["dm"] <= 2:
                b["low_memory_devices"] += 1

    def record_client(self, environ: dict[str, Any]) -> None:
        ua = str(environ.get("HTTP_USER_AGENT", "")).lower()
        if "bot" in ua or "crawl" in ua or "spider" in ua or not ua:
            kind = "bot_or_none"
        elif "iphone" in ua or "android" in ua or "mobile" in ua:
            kind = "mobile"
        else:
            kind = "desktop"
        facts = [f"ua:{kind}"]
        encoding = str(environ.get("HTTP_ACCEPT_ENCODING", "")).lower()
        facts.append("accepts:" + ("br" if "br" in encoding else "gzip" if "gzip" in encoding else "none"))
        if environ.get("HTTP_X_FORWARDED_FOR"):
            facts.append("via:proxy")
        if environ.get("HTTP_CF_CONNECTING_IP"):
            facts.append("via:cloudflare")
        with self.lock:
            for fact in facts:
                self.window.clients[fact] = self.window.clients.get(fact, 0) + 1

    def note_user(self, user_id: int | None) -> None:
        if not user_id:
            return
        day = _now().date().isoformat()
        with self.lock:
            self.active_users.setdefault(day, set()).add(int(user_id))

    # ------------------------------------------------------- write / read

    def _write(self, record: dict[str, Any]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > MAX_FILE_BYTES:
                return
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError:
            logger.exception("Audit write failed")

    def flush(self) -> None:
        stalest = self.stalest_course_s()
        with self.lock:
            window, self.window = self.window, _Window()
            days = {day: len(ids) for day, ids in self.active_users.items()}
        record = window.to_json()
        record["active_users_by_day"] = days
        record["stalest_course_s"] = None if stalest is None else round(stalest, 1)
        self._write(record)

    @staticmethod
    def _cpu() -> float:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return usage.ru_utime + usage.ru_stime

    def sample(self) -> None:
        cpu, wall = self._cpu(), time.monotonic()
        cpu_pct = 100 * (cpu - self._cpu_last) / max(wall - self._wall_last, 1e-6)
        self._cpu_last, self._wall_last = cpu, wall
        row: dict[str, Any] = {"kind": "sample", "at": _now().isoformat(),
                               "cpu_percent": cpu_pct,
                               "threads": threading.active_count()}
        status = _read_kv("/proc/self/status")
        if status:
            row["rss_mb"] = _kb_to_mb(status.get("VmRSS"))
            row["rss_peak_mb"] = _kb_to_mb(status.get("VmHWM"))
        else:
            row["rss_peak_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
        meminfo = _read_kv("/proc/meminfo")
        if meminfo:
            row["mem_available_mb"] = _kb_to_mb(meminfo.get("MemAvailable"))
            row["swap_free_mb"] = _kb_to_mb(meminfo.get("SwapFree"))
        try:
            row["load_avg"] = list(os.getloadavg())
        except OSError:
            pass
        try:
            row["open_fds"] = len(os.listdir("/proc/self/fd"))
        except OSError:
            pass
        db = Path(self.storage.db_path)
        for suffix, key in (("", "db_mb"), ("-wal", "wal_mb")):
            p = Path(str(db) + suffix)
            row[key] = p.stat().st_size / 1e6 if p.exists() else 0
        try:
            row["disk_free_mb"] = shutil.disk_usage(db.parent).free / 1e6
        except OSError:
            pass
        row["idle_db_connections"] = len(getattr(self.storage, "_pool", []))
        elapsed = max(wall - self._wall_last_sample, 1e-6)
        self._wall_last_sample = wall
        threads = self._thread_cpu()
        if threads is not None:
            row["cpu_by_thread"] = {
                kind: 100 * max(0.0, secs - self._threads_last.get(kind, 0.0)) / elapsed
                for kind, secs in threads.items()
                if secs - self._threads_last.get(kind, 0.0) > 0
            }
        if threads is not None:
            self._threads_last = threads
        stat = _read_proc_stat()
        if stat and self._stat_last:
            total = sum(stat.values()) - sum(self._stat_last.values())
            if total > 0:
                for field in ("steal", "iowait"):
                    row[f"{field}_pct"] = 100 * (stat[field] - self._stat_last[field]) / total
        self._stat_last = stat
        psi = {}
        for res in ("cpu", "io", "memory"):
            kv = _read_psi(f"/proc/pressure/{res}")
            if kv is not None:
                psi[res] = kv
        if psi:
            row["pressure_some_avg60"] = psi
        io = _read_kv("/proc/self/io")
        if io and self._io_last:
            for field, key in (("read_bytes", "disk_read_mb"), ("write_bytes", "disk_write_mb")):
                try:
                    row[key] = (int(io[field]) - int(self._io_last[field])) / 1e6
                except (KeyError, ValueError):
                    pass
        self._io_last = io
        self._write(_round(row))

    @staticmethod
    def _thread_cpu() -> dict[str, float] | None:
        """CPU seconds used so far by each kind of thread (Linux only)."""
        tick = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        out: dict[str, float] = {}
        seen = False
        for thread in threading.enumerate():
            tid = getattr(thread, "native_id", None)
            if not tid:
                continue
            try:
                with open(f"/proc/self/task/{tid}/stat", encoding="utf-8") as handle:
                    fields = handle.read().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            seen = True
            secs = (int(fields[11]) + int(fields[12])) / tick
            kind = _thread_kind(thread.name)
            out[kind] = out.get(kind, 0.0) + secs
        return out if seen else None

    def _loop(self) -> None:
        next_flush = time.monotonic() + WINDOW_SECONDS
        next_sample = time.monotonic()
        while not self._stop.wait(30):
            if not self.active:
                self.flush()
                return
            now = time.monotonic()
            if now >= next_sample:
                self.sample()
                next_sample = now + SAMPLE_SECONDS
            if now >= next_flush:
                self.flush()
                next_flush = now + WINDOW_SECONDS

    def start(self) -> None:
        self._write(_round({"kind": "start", **static_facts(self.storage)}))
        self._thread = threading.Thread(target=self._loop, name="audit", daemon=True)
        self._thread.start()
        threading.Thread(
            target=self._profile_loop, name="audit-profiler", daemon=True
        ).start()

    def export(self) -> bytes:
        self.flush()
        return export(self.storage)


def export(storage: Any) -> bytes:
    """A zip of ``audit.json`` (everything recorded so far plus a fresh database
    snapshot), ``code/`` and ``code-check.json`` (see source_snapshot)."""
    path = Path(storage.db_path).parent / "audit" / "audit.jsonl"
    lines: list[Any] = []
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    continue
    doc = {
        "format": EXPORT_FORMAT,
        "exported_at": _now().isoformat(),
        "audit_started_at": storage.get_setting("audit_started_at", ""),
        "audit_until": storage.get_setting("audit_until", ""),
        "now": {**static_facts(storage), "database": database_facts(storage)},
        "records": lines,
    }
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("audit.json", json.dumps(doc, separators=(",", ":")))
        try:
            check, files = source_snapshot.snapshot()
        except Exception:  # the measurements are still worth having
            logger.exception("Could not copy the running code")
        else:
            out.writestr("code-check.json", json.dumps(check, indent=1))
            for name, data in files.items():
                out.writestr(f"code/{name}", data)
    return bundle.getvalue()


def _read_kv(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as handle:
            return {
                k.strip(): v.strip()
                for k, _, v in (line.partition(":") for line in handle)
            }
    except OSError:
        return {}


def _kb_to_mb(value: str | None) -> float | None:
    try:
        return int(str(value).split()[0]) / 1024
    except (TypeError, ValueError, IndexError):
        return None


def _thread_kind(name: str) -> str:
    head, _, tail = name.rpartition("-")
    return head if head and tail.isdigit() else name


def _calls_wait(frame: Any) -> bool:
    line = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
    return "sleep(" in line or ".wait(" in line


def _read_proc_stat() -> dict[str, int]:
    names = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
    try:
        with open("/proc/stat", encoding="utf-8") as handle:
            first = handle.readline().split()
    except OSError:
        return {}
    if not first or first[0] != "cpu":
        return {}
    return {name: int(value) for name, value in zip(names, first[1:9])}


def _read_psi(path: str) -> float | None:
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("some "):
                    for part in line.split():
                        if part.startswith("avg60="):
                            return float(part[6:])
    except (OSError, ValueError):
        return None
    return None


def static_facts(storage: Any) -> dict[str, Any]:
    from usc_alarm import __version__

    meminfo = _read_kv("/proc/meminfo")
    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "mem_total_mb": _kb_to_mb(meminfo.get("MemTotal")) if meminfo else None,
        "settings": {k: storage.get_setting(k, None) for k in SAFE_SETTINGS},
        "force_https": os.environ.get("FORCE_HTTPS", "") != "",
    }


def database_facts(storage: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {"tables": {}}
    with storage._connect() as conn:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )]
        for name in names:
            facts["tables"][name] = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        for pragma in ("page_size", "page_count", "freelist_count", "user_version", "journal_mode"):
            facts[pragma] = conn.execute(f"PRAGMA {pragma}").fetchone()[0]
        facts["indexes"] = sorted(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ))
    return facts


def _error_signature(exc_type: type | None, tb: Any, label: str) -> str:
    where = "?"
    for frame in traceback.extract_tb(tb) if tb else []:
        if "usc_alarm" in frame.filename:
            where = f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
    return f"{label} | {exc_type.__name__ if exc_type else '-'} | {where}"


class _ErrorLogHandler(logging.Handler):
    """Counts ERROR records by logger, message template, and code location."""

    def __init__(self, audit: Audit) -> None:
        super().__init__(level=logging.ERROR)
        self.audit = audit

    def emit(self, record: logging.LogRecord) -> None:
        if not self.audit.active:
            return
        exc_type, _, tb = record.exc_info or (None, None, None)
        label = f"{record.name}: {str(record.msg)[:80]}"
        self.audit.record_error(_error_signature(exc_type, tb, label))


# ------------------------------------------------------------------ install


class _CountingBody:
    """Pass a WSGI body through, counting bytes; report when the server closes it."""

    def __init__(self, body: Any, on_close: Any) -> None:
        self.body, self.on_close, self.sent, self.done = body, on_close, 0, False

    def __iter__(self):
        for chunk in self.body:
            self.sent += len(chunk)
            yield chunk

    def close(self) -> None:
        try:
            close = getattr(self.body, "close", None)
            if close:
                close()
        finally:
            if not self.done:
                self.done = True
                self.on_close(self.sent)

_installed: Audit | None = None
_transport: Any = None  # the real HTTPAdapter.send, called by the wrapper
_restore: list[tuple[Any, str, Any]] = []


def current() -> Audit | None:
    return _installed


def _patch(owner: Any, name: str, value: Any) -> None:
    _restore.append((owner, name, getattr(owner, name)))
    setattr(owner, name, value)


def uninstall() -> None:
    """Undo every wrapper and stop collecting (tests; or to switch off early)."""
    global _installed
    audit = _installed
    _installed = None
    while _restore:
        owner, name, original = _restore.pop()
        setattr(owner, name, original)
    if audit is not None:
        audit._stop.set()
        for log in (logging.getLogger("usc_alarm"),):
            for handler in list(log.handlers):
                if isinstance(handler, _ErrorLogHandler):
                    log.removeHandler(handler)


def install(app: Any) -> Audit | None:
    """Start the audit for this process (production only; see web.create_app)."""
    global _installed
    if _installed is not None:
        return _installed
    from flask import has_request_context, request, session

    from usc_alarm.notify import AlertDelivery
    from usc_alarm.poller import FAILED_POLLS_BEFORE_BACKOFF, Poller
    from usc_alarm.storage import Storage
    from usc_alarm.usc_api import USCClient

    audit = Audit(app.storage, Path(app.storage.db_path).parent)
    if not audit.active:
        return None
    _installed = audit

    # Requests: a WSGI wrapper sees the final status and bytes after gzip.
    inner = app.wsgi_app

    def timed_app(environ, start_response):
        if not audit.active:
            return inner(environ, start_response)
        req = {"db_calls": 0, "db_ms": 0.0, "out_calls": 0, "out_ms": 0.0}
        audit.local.req = req
        audit.request_started()
        started = time.perf_counter()
        status_box = [0]

        def capture(status, headers, exc_info=None):
            status_box[0] = int(str(status).split()[0])
            return start_response(status, headers, exc_info)

        try:
            body = inner(environ, capture)
        except BaseException:
            audit.local.req = None
            audit.request_finished()
            raise

        def finish(sent: int) -> None:
            audit.local.req = None
            audit.request_finished()
            endpoint = environ.get("cp.audit.endpoint") or "(unmatched)"
            if endpoint not in {"audit_beacon", "static"}:
                audit.record_client(environ)
            audit.record_request(
                endpoint, environ.get("REQUEST_METHOD", "?"), status_box[0],
                (time.perf_counter() - started) * 1000, sent,
                req["db_calls"], req["db_ms"], req["out_calls"], req["out_ms"],
            )

        return _CountingBody(body, finish)

    _patch(app, "wsgi_app", timed_app)

    @app.before_request
    def audit_route_name():
        if audit.active:
            request.environ["cp.audit.endpoint"] = request.endpoint or "(none)"
            audit.note_user(session.get("user_id"))

    @app.context_processor
    def audit_context():
        return {"audit_beacon": audit.active}

    from flask import got_request_exception

    def on_exception(sender, exception, **extra):
        if audit.active:
            audit.record_error(_error_signature(
                type(exception), exception.__traceback__, f"request {request.endpoint}"
            ))

    got_request_exception.connect(on_exception, app, weak=False)

    # Storage: time every unit of work, named after the calling method.
    original_connect = Storage._connect

    class _Timed:
        __slots__ = ("cm", "name", "t")

        def __init__(self, cm, name):
            self.cm, self.name = cm, name

        def __enter__(self):
            self.t = time.perf_counter()
            return self.cm.__enter__()

        def __exit__(self, *exc):
            try:
                return self.cm.__exit__(*exc)
            finally:
                audit.record_storage(self.name, (time.perf_counter() - self.t) * 1000)

    def timed_connect(self):
        cm = original_connect(self)
        if not audit.active:
            return cm
        return _Timed(cm, sys._getframe(1).f_code.co_name)

    _patch(Storage, "_connect", timed_connect)

    # Outbound HTTP (USC, Rate My Professors, ntfy): host, route, status, time.
    import requests.adapters

    global _transport
    _transport = requests.adapters.HTTPAdapter.send

    def timed_send(self, prepared, **kwargs):
        if not audit.active:
            return _transport(self, prepared, **kwargs)
        parts = urlsplit(prepared.url)
        host = parts.hostname or "?"
        known = KNOWN_HTTP_PATHS.get(host, ())
        path = parts.path if parts.path in known else ("/…" if parts.path not in ("", "/") else "/")
        caller = (
            f"route:{request.endpoint}" if has_request_context()
            else f"thread:{threading.current_thread().name.split('-')[0]}"
        )
        if host == USC_HOST:
            audit.local.usc_attempts = getattr(audit.local, "usc_attempts", 0) + 1
        pool = None
        made_before = None
        try:
            # The pool this request will really use: requests keys pools by
            # TLS settings too, so a lookup by URL alone finds a different one.
            pool = self.get_connection_with_tls_context(
                prepared, kwargs.get("verify", True),
                proxies=kwargs.get("proxies"), cert=kwargs.get("cert"),
            )
            made_before = pool.num_connections
        except Exception:  # never let measuring break a request
            pool = None
        last_done = audit.host_last_done.get(host)
        started = time.perf_counter()
        idle_ms = (time.monotonic() - last_done) * 1000 if last_done is not None else None

        def note(status: str, size: int | None) -> None:
            reused = None
            if pool is not None and made_before is not None:
                reused = getattr(pool, "num_connections", made_before) == made_before
            audit.host_last_done[host] = time.monotonic()
            audit.record_http(host, path, status, (time.perf_counter() - started) * 1000,
                              size, caller, reused=reused, idle_ms=idle_ms)

        try:
            response = _transport(self, prepared, **kwargs)
        except Exception as exc:
            note(type(exc).__name__, None)
            raise
        size = response.headers.get("Content-Length")
        note(str(response.status_code), int(size) if size and size.isdigit() else None)
        if host == USC_HOST:
            audit.record_usc_cache(response.headers)
        return response

    _patch(requests.adapters.HTTPAdapter, "send", timed_send)

    # Email delivery.
    original_send_message = smtplib.SMTP.send_message

    def timed_send_message(self, *args, **kwargs):
        started = time.perf_counter()
        ok = False
        try:
            result = original_send_message(self, *args, **kwargs)
            ok = True
            return result
        finally:
            if audit.active:
                audit.record_smtp((time.perf_counter() - started) * 1000, ok)

    _patch(smtplib.SMTP, "send_message", timed_send_message)

    # Alert delivery outcomes by kind.
    for name in dir(AlertDelivery):
        if not (name.startswith("notify_") or name.startswith("send_")):
            continue
        original = getattr(AlertDelivery, name)

        def wrapper(self, *args, __original=original, __name=name, **kwargs):
            started = time.perf_counter()
            ok = False
            try:
                result = __original(self, *args, **kwargs)
                ok = bool(getattr(result, "success", result))
                return result
            finally:
                if audit.active:
                    audit.record_alert(__name, ok, (time.perf_counter() - started) * 1000)
                    if ok and __name == "notify_seat_open" and len(args) >= 3:
                        audit.record_alert_lag(args[2], args[1])

        _patch(AlertDelivery, name, wrapper)

    # Poll cycles: duration and the real gap between starts.
    original_poll = Poller.poll_once

    def timed_poll(self):
        started = time.perf_counter()
        if audit.active and audit.last_poll_start is not None:
            with audit.lock:
                _add(audit.window.poll_gaps, (time.monotonic() - audit.last_poll_start) * 1000)
        audit.last_poll_start = time.monotonic()
        audit.poll_number += 1
        audit.local.in_poll = True
        try:
            return original_poll(self)
        finally:
            audit.local.in_poll = False
            if audit.active:
                facts = ["all"]
                if getattr(self, "last_poll_quiet", False):
                    facts.append("nothing_new")
                if getattr(self, "_resume_from", None) is not None:
                    facts.append("stopped_early")
                if getattr(self, "_failing", None):
                    facts.append("course_unanswered")
                if getattr(self, "_error_backoff", 0) > FAILED_POLLS_BEFORE_BACKOFF:
                    facts.append("slowed_down")
                if getattr(self, "_missing_recheck_at", None):
                    facts.append("course_missing")
                with audit.lock:
                    _add(audit.window.polls, (time.perf_counter() - started) * 1000)
                    shape = audit.window.poll_shape
                    for fact in facts:
                        shape[fact] = shape.get(fact, 0) + 1

    _patch(Poller, "poll_once", timed_poll)

    # One USC lookup end to end (all tries and backoff), by outcome.
    from usc_alarm.usc_api import USCCourseNotFound, USCRateLimited

    original_get = USCClient._get

    def counted_get(self, path, params=None, **kwargs):
        if not audit.active:
            return original_get(self, path, params, **kwargs)
        audit.local.usc_attempts = 0
        started = time.perf_counter()
        outcome = "ok"
        try:
            return original_get(self, path, params, **kwargs)
        except USCCourseNotFound:
            outcome = "absent"
            raise
        except USCRateLimited:
            outcome = "rate_limited"
            raise
        except Exception as exc:
            cause = exc.__cause__ or exc
            outcome = f"failed:{type(cause).__name__}"
            raise
        finally:
            attempts = getattr(audit.local, "usc_attempts", 0)
            audit.record_usc_fetch(outcome, attempts,
                                   (time.perf_counter() - started) * 1000)

    _patch(USCClient, "_get", counted_get)

    # How stale each course's data gets between the poller's definitive
    # answers. Keys stay in memory.
    original_get_sections = USCClient.get_sections

    def freshness_get_sections(self, term_code, course_code, **request):
        if not (audit.active and getattr(audit.local, "in_poll", False)):
            return original_get_sections(self, term_code, course_code, **request)
        key = (int(term_code), str(course_code))
        audit.record_course_tried(key)
        try:
            result = original_get_sections(self, term_code, course_code, **request)
        except USCCourseNotFound:
            audit.record_course_checked(key)
            raise
        audit.record_course_checked(key)
        # A second fetch in the same poll is the re-check before an alert; the
        # clock for that alert started at the first.
        if audit.course_answered.get(key, (0, 0.0))[0] != audit.poll_number:
            audit.course_answered[key] = (audit.poll_number, time.monotonic())
        audit.record_listing(key, result)
        return result

    _patch(USCClient, "get_sections", freshness_get_sections)

    # USC asking us to slow down.
    original_rate_limited = USCClient._note_rate_limited

    def noted_rate_limited(self, response, path):
        exc = original_rate_limited(self, response, path)
        if audit.active:
            with audit.lock:
                audit.window.rate_limits.append({
                    "at": _now().isoformat(), "status": response.status_code,
                    "path": path, "pause_s": exc.retry_after,
                })
        return exc

    _patch(USCClient, "_note_rate_limited", noted_rate_limited)

    handler = _ErrorLogHandler(audit)
    logging.getLogger("usc_alarm").addHandler(handler)

    audit.start()
    logger.info("Performance audit running until %s", audit.until.isoformat())
    return audit


def register_routes(app: Any, root_admin_required: Any) -> None:
    """Download/stop for the root admin, and the page-timing beacon."""
    from flask import Response, flash, redirect, request, url_for

    @app.route("/root/audit/download")
    @root_admin_required
    def audit_download():
        audit = current()
        payload = audit.export() if audit is not None else export(app.storage)
        stamp = _now().strftime("%Y%m%d-%H%M")
        return Response(
            payload,
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="coursepilot-audit-{stamp}.zip"'},
        )

    @app.route("/root/audit/stop", methods=["POST"])
    @root_admin_required
    def audit_stop():
        audit = current()
        if audit is not None:
            audit.stop()
        flash("Performance audit stopped. Download the file whenever you're ready.", "success")
        return redirect(url_for("root_portal") + "#audit")

    @app.route("/root/audit/start", methods=["POST"])
    @root_admin_required
    def audit_start():
        """Begin a new week. Measuring hooks go in at startup, so restart."""
        from usc_alarm import updater

        audit = current()
        if audit is not None and audit.active:
            flash("A performance audit is already running.", "error")
            return redirect(url_for("root_portal") + "#audit")
        app.storage.set_setting("audit_started_at", "")
        app.storage.set_setting("audit_until", "")
        flash("Starting a new 7-day audit. The site restarts for a few "
              "seconds; refresh to see it running.", "success")
        updater.schedule_process_exit()
        return redirect(url_for("root_portal") + "#audit")

    @app.route("/audit/beacon", methods=["POST"])
    def audit_beacon():
        audit = current()
        raw = request.form.get("m", "")
        if audit is not None and audit.active and len(raw) <= 2048:
            try:
                metrics = json.loads(raw)
            except ValueError:
                metrics = None
            endpoint = str((metrics or {}).get("e") or "")[:64]
            if isinstance(metrics, dict) and endpoint in app.view_functions:
                audit.record_beacon(endpoint, metrics)
        return ("", 204)


def status(app: Any) -> dict[str, Any]:
    """For the root portal card."""
    started = app.storage.get_setting("audit_started_at", "")
    until = app.storage.get_setting("audit_until", "")
    data_file = Path(app.storage.db_path).parent / "audit" / "audit.jsonl"
    info: dict[str, Any] = {
        "running": current() is not None and current().active,
        "started_at": started,
        "until": until,
        "file_kb": round(data_file.stat().st_size / 1024) if data_file.exists() else 0,
    }
    try:
        check, _ = source_snapshot.snapshot()
        info["code"], info["code_ok"] = source_snapshot.describe(check)
    except Exception:
        logger.exception("Could not check the running code")
    if until:
        left = datetime.fromisoformat(until) - _now()
        info["days_left"] = max(0.0, round(left.total_seconds() / 86400, 1))
    return info
