#!/usr/bin/env python3
"""End-to-end live check: real USC data in, real ntfy.sh push out.

Run manually with:  .venv/bin/python tests/live_alarm_check.py

What it proves, using live classes.usc.edu seat counts and the public
ntfy.sh service (nothing is mocked):

  1. A watched section that is OPEN on live data (but last seen full)
     triggers a seat-open alert, delivered to a real ntfy topic.
  2. A second poll sends no duplicate alert.
  3. After lowering the reminder interval, a reminder alert is sent.
  4. A watched section that is FULL on live data (but last seen open)
     re-arms its watchers (last_notified_open cleared) without alerting.
  5. The alerts really arrived: the script reads them back from
     ntfy.sh's message cache and prints them.

Uses a throwaway SQLite database and a random ntfy topic; the real
data/alarm.db is never touched.
"""

from __future__ import annotations

import secrets
import sys
import tempfile
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from usc_alarm.poller import Poller  # noqa: E402
from usc_alarm.storage import Storage  # noqa: E402
from usc_alarm.usc_api import USCClient  # noqa: E402

CANDIDATE_COURSES = [
    "ECON-203", "BUAD-304", "CSCI-104", "MATH-125", "WRIT-150",
    "PSYC-100", "CHEM-105A", "BISC-220", "COMM-204", "ACCT-410",
]

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    CHECKS.append((name, passed, detail))
    print(f"  {'PASS' if passed else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))


def find_test_sections(client: USCClient, term_code: int):
    """Find one live-open and one live-full section, preferring one course."""
    open_sec = full_sec = None
    for course in CANDIDATE_COURSES:
        try:
            sections = client.get_sections(term_code, course)
        except Exception as exc:
            print(f"  (skipping {course}: {exc})")
            continue
        for s in sections:
            if s.is_cancelled or s.total_seats <= 0:
                continue
            if s.is_open and open_sec is None:
                open_sec = s
            elif not s.is_open and full_sec is None:
                full_sec = s
        if open_sec and full_sec:
            break
    return open_sec, full_sec


def main() -> int:
    client = USCClient()

    print("== Live USC API ==")
    terms = client.get_active_terms()
    if not terms:
        print("No active terms returned; cannot continue.")
        return 1
    term = terms[0]
    print(f"  Active terms: {', '.join(t.label for t in terms)}")
    print(f"  Using term: {term.label}")

    open_sec, full_sec = find_test_sections(client, term.term_code)
    if open_sec is None:
        print("Could not find any open section among candidates; try more courses.")
        return 1
    print(f"  Open section:  {open_sec.course_code} {open_sec.section_id} "
          f"({open_sec.registered_seats}/{open_sec.total_seats})")
    if full_sec:
        print(f"  Full section:  {full_sec.course_code} {full_sec.section_id} "
              f"({full_sec.registered_seats}/{full_sec.total_seats})")
    else:
        print("  (no full section found — re-arm check will be skipped)")

    topic = f"usc-alarm-livecheck-{secrets.token_hex(4)}"
    print(f"\n== Setup (topic: {topic}) ==")
    tmp_dir = tempfile.mkdtemp(prefix="usc-live-check-")
    storage = Storage(Path(tmp_dir) / "live.db")
    user = storage.create_user("livecheck", "livecheck-pass-123")
    storage.set_user_ntfy_topic(user.id, topic)
    storage.set_user_reminder_interval(user.id, 3600)

    storage.add_watch(user.id, term.term_code, open_sec.course_code,
                      open_sec.section_id, snapshot=open_sec)
    if full_sec:
        storage.add_watch(user.id, term.term_code, full_sec.course_code,
                          full_sec.section_id, snapshot=full_sec)

    watches = {w.section_id: w for w in storage.list_watches_for_user(user.id)}

    # Rewind the recorded state so the next live poll sees transitions:
    # the live-open section was "last seen full" (alarm armed) and the
    # live-full section was "last seen open with an alert already sent".
    open_ref = watches[open_sec.section_id].section_ref
    storage.update_tracked_state(
        open_ref,
        course_name=open_sec.course_name,
        registered_seats=open_sec.total_seats,
        total_seats=open_sec.total_seats,
        is_cancelled=False,
        is_open=False,
    )
    if full_sec:
        full_ref = watches[full_sec.section_id].section_ref
        storage.update_tracked_state(
            full_ref,
            course_name=full_sec.course_name,
            registered_seats=0,
            total_seats=full_sec.total_seats,
            is_cancelled=False,
            is_open=True,
        )
        storage.mark_watch_notified(watches[full_sec.section_id].id)
    print("  Seeded stale section state (open section armed, full section notified)")

    poller = Poller(storage, usc_client=client)

    print("\n== Poll 1: seat-open alert should fire ==")
    poller.poll_once()
    alerts = [e for e in storage.list_events(category="alert")]
    check("seat-open alert sent", len(alerts) == 1,
          alerts[0].message if alerts else "no alert events logged")

    w = storage.list_watches_for_user(user.id)
    by_id = {x.section_id: x for x in w}
    check("open watch marked notified",
          by_id[open_sec.section_id].last_notified_open is not None)
    if full_sec:
        check("full section re-armed (notified cleared, no alert)",
              by_id[full_sec.section_id].last_notified_open is None
              and by_id[full_sec.section_id].is_open is False)
        refill = [e for e in storage.list_events(category="watch")
                  if "filled up again" in e.message]
        check("refill logged", len(refill) == 1,
              refill[0].message if refill else "no refill event")

    print("\n== Poll 2: no duplicate alert ==")
    poller.poll_once()
    alerts = [e for e in storage.list_events(category="alert")]
    check("no duplicate alert", len(alerts) == 1,
          f"{len(alerts)} alert(s) total after second poll")

    print("\n== Poll 3: reminder after interval elapses ==")
    storage.set_user_reminder_interval(user.id, 1)
    time.sleep(2)
    poller.poll_once()
    alerts = [e for e in storage.list_events(category="alert")]
    reminder_ok = len(alerts) == 2 and "Reminder" in alerts[0].message
    check("reminder alert sent", reminder_ok,
          alerts[0].message if alerts else "no alert events")

    print("\n== Verify real delivery via ntfy.sh message cache ==")
    import json

    expected = 2 if reminder_ok else 1
    messages: list[dict] = []
    read_error: str | None = None
    # The cache can lag the publish by a few seconds; retry briefly.
    for _ in range(6):
        time.sleep(3)
        try:
            resp = requests.get(f"https://ntfy.sh/{topic}/json?poll=1", timeout=15)
            resp.raise_for_status()
        except requests.RequestException as exc:
            read_error = str(exc)
            continue
        read_error = None
        messages = [json.loads(line) for line in resp.text.splitlines() if line]
        messages = [m for m in messages if m.get("event") == "message"]
        if len(messages) >= expected:
            break

    if read_error is not None:
        check("ntfy delivery confirmed", False, f"could not read topic: {read_error}")
    else:
        titles = [m.get("title", "") for m in messages]
        check("ntfy delivery confirmed", len(messages) >= expected,
              f"{len(messages)} message(s) in topic cache")
        for m in messages:
            print(f"    [{m.get('priority')}] {m.get('title')}")
            for line in (m.get("message") or "").splitlines():
                print(f"        {line}")
        check("seat-open push present",
              any(": OPEN" in t and "STILL OPEN" not in t for t in titles))
        if reminder_ok:
            check("reminder push present",
                  any(": STILL OPEN" in t for t in titles))

    stats = storage.stats_since(1)
    check("poll stats recorded", stats["polls"] == 3 and stats["notifications"] >= 1,
          f"polls={stats['polls']} api_calls={stats['api_calls']} "
          f"notifications={stats['notifications']}")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n== Result: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed ==")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
