"""Background poller: checks watched sections and alerts every watcher.

Two kinds of watch share one USC fetch per course per poll: section watches
(seat opens, cancellation, D-clearance) and course watches (a section that
was not on the schedule before shows up).
"""

from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable

from usc_alarm.memory import release_free_memory
from usc_alarm.notify import AlertDelivery, NotifyResult
from usc_alarm.storage import (
    MissingSection,
    Storage,
    TrackedSection,
    Watcher,
    plan_notification,
)
from usc_alarm.usc_api import (
    QUICK_TIMEOUT,
    SectionInfo,
    USCAPIError,
    USCBadReply,
    USCClient,
    USCClientError,
    USCCourseNotFound,
    USCRateLimited,
)

logger = logging.getLogger(__name__)

MIN_POLL_INTERVAL = 15
PURGE_EVERY_SECONDS = 3600
# USC answers a single-course request with an empty 204 both for a course it
# has not posted and, briefly, while its schedule data reloads. Recording an
# empty starting list from one such answer would make every existing section
# look new on the next poll, so the absence has to repeat this many times in
# a row (the lookup that created the watch counts) before a new-section watch
# treats the course as unposted.
ABSENT_POLLS_TO_CONFIRM = 3
# A reload lasts seconds. An absence first seen this long ago is treated as
# real even if fewer checks ran since (poller paused, server restarted), so a
# course posted in that gap still alerts instead of becoming the start list.
ABSENT_CONFIRM_SECONDS = 10 * 60
# USC is down or refusing us if this many requests in a row fail; stop the
# poll there instead of sending every remaining request into the outage. USC's
# whole site hangs for about 8 s at a time, several times an hour (both 2026
# audits), and trying a little longer usually sees the end of it.
CONSECUTIVE_FAILURES_TO_STOP = 5
# Leave a course that failed alone for this long before its second try.
RETRY_PAUSE_SECONDS = 1.0
# Checks are timed from start to start, but never closer together than this.
MIN_PAUSE_SECONDS = 5
# Extra wait per failed poll in a row, up to 25 s. The first few cost nothing:
# back-to-back hangs are common, and slowing down for those only delays the
# check that would have worked. A rate limit has its own, stricter pause.
FAILED_POLLS_BEFORE_BACKOFF = 4
BACKOFF_STEP_SECONDS = 5
MAX_BACKOFF_STEPS = FAILED_POLLS_BEFORE_BACKOFF + 5
# One missed check fixes itself 15 s later and isn't worth a log line. A course
# that fails this many in a row is logged, and then once per this long.
FAILURES_TO_LOG = 3
FAILURE_LOG_SECONDS = 3600
# A watched section has to be gone from USC's schedule for this many checks
# and this long before its watchers are told. A reload lasts seconds.
MISSING_CHECKS_TO_CONFIRM = 3
MISSING_CONFIRM_SECONDS = 10 * 60
# Stop retrying an undeliverable "no longer listed" alert after this long.
MISSING_ALERT_TTL_SECONDS = 2 * 24 * 3600
# How often to look for a whole course once it is confirmed gone.
MISSING_RECHECK_SECONDS = 120
# How often to check a course when every watch on it is paused.
PAUSED_RECHECK_SECONDS = 120
# When USC's reply and the database are both unchanged, a course needs no work.
# It still gets the full treatment this often, in case something was missed.
FULL_CHECK_SECONDS = 300
# Alerts for one section go out side by side, this many at a time.
ALERT_WORKERS = 4

CourseKey = tuple[int, str]


@dataclass
class _Pass:
    """What one poll has seen so far."""

    api_calls: int = 0
    api_errors: int = 0
    notifications: int = 0
    answered: int = 0
    stopped: bool = False
    # A course known to exist answering "no such course" means USC is
    # mid-reload, so no absence seen in this poll counts as evidence.
    reload_suspected: bool = False
    absent: list[CourseKey] = field(default_factory=list)
    # Something was new enough to need the database.
    worked: bool = False


@dataclass
class _Failing:
    since: float
    checks: int = 0
    logged_at: float | None = None


@dataclass
class _Watched:
    """What people are watching, loaded again only when the database changes."""

    seat_courses: set[CourseKey]
    new_section_courses: set[CourseKey]
    listened: set[CourseKey]
    absences: dict[CourseKey, str]
    missing: dict[int, MissingSection]


@dataclass
class _Settled:
    """A course fully handled, with nothing to do until something changes."""

    sections: list[SectionInfo]
    section_refs: list[int]
    until: float


def _age_seconds(stamp: str) -> float:
    at = datetime.fromisoformat(stamp)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - at).total_seconds()


class Poller:
    def __init__(
        self,
        storage: Storage,
        usc_client: USCClient | None = None,
        delivery_factory: Callable[[], AlertDelivery] | None = None,
    ) -> None:
        self.storage = storage
        self.usc_client = usc_client or USCClient()
        self._delivery_factory = delivery_factory or (
            lambda: AlertDelivery(self.storage)
        )
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # One poll at a time, even while an old thread is still winding down.
        self._pass_lock = threading.Lock()
        # Polls in a row in which USC looked down (not just one slow course).
        self._error_backoff = 0
        self._failing: dict[CourseKey, _Failing] = {}
        # Checks since this process started that a section was missing, and
        # watches already told about it while others are still being retried.
        self._missing_checks: dict[int, int] = {}
        self._missing_told: set[int] = set()
        # Courses confirmed gone → when to look for them again.
        self._missing_recheck_at: dict[CourseKey, float] = {}
        self._last_purge = 0.0
        self._watched: _Watched | None = None
        self._watched_version: int | None = None
        self._settled: dict[CourseKey, _Settled] = {}
        # Unposted courses already on record as such.
        self._settled_absent: set[CourseKey] = set()
        self._tried_at: dict[CourseKey, float] = {}
        # Counters not saved yet; quiet polls are saved together.
        self._stats: dict[str, int] = {}
        self._stats_lock = threading.Lock()
        self._saved_at = 0.0
        self.last_poll_quiet = False
        # When the next sign of life is due; the guardian acts if it never
        # comes. And since when USC has answered nothing at all.
        self._expected_by = time.monotonic()
        self._silent_since: float | None = None
        self._delivery_problem: str | None = None
        # Where the last poll stopped early, so the next one starts there and
        # courses late in the list are not starved by repeated outages.
        self._resume_from: tuple[int, str] | None = None
        # Pre-alert re-checks share one fresh fetch per course per poll.
        self._recheck_cache: dict[
            tuple[int, str], list[SectionInfo] | USCAPIError
        ] = {}
        self.last_poll_at: datetime | None = None
        self.last_poll_ms: int | None = None
        self.started_at: datetime | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def paused(self) -> bool:
        return (
            self.storage.get_setting("poller_paused", "0") == "1"
            or self.storage.get_setting("hide_schedule", "0") == "1"
            or self.storage.get_setting("hide_sub_seat_alerts", "0") == "1"
        )

    def start(self) -> None:
        if self.running:
            return
        # A fresh event each time: clearing a shared one would bring back to
        # life a slow old thread that was told to stop, and two would run.
        self._stop_event = threading.Event()
        self._expected_by = time.monotonic()
        self._thread = threading.Thread(
            target=self._run_loop, args=(self._stop_event,),
            name="usc-poller", daemon=True,
        )
        self._thread.start()
        self.started_at = datetime.now(timezone.utc)
        logger.info("Poller started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self.save_progress()
        logger.info("Poller stopped")

    # ------------------------------------------------- what others can ask

    def overdue_seconds(self) -> float:
        """How late the next sign of life from the poll thread is."""
        return max(0.0, time.monotonic() - self._expected_by)

    def usc_silent_seconds(self) -> float:
        """How long USC has answered none of our requests."""
        since = self._silent_since
        return 0.0 if since is None else time.monotonic() - since

    def courses_unanswered(self, seconds: float) -> list[str]:
        """Courses without one usable answer for at least this long."""
        now = time.monotonic()
        return sorted(
            f"{code} (term {term})"
            for (term, code), state in list(self._failing.items())
            if now - state.since >= seconds
        )

    def take_delivery_problem(self) -> str | None:
        """The latest alert that failed to get through, once."""
        problem, self._delivery_problem = self._delivery_problem, None
        return problem

    def _alive(self) -> None:
        self._expected_by = max(self._expected_by, time.monotonic())

    def _log_event(self, *args, **kwargs) -> None:
        """The log is a convenience; failing to write it must not cost an
        alert or end a poll. Every delivery logs, so it also shows progress."""
        self._alive()
        try:
            self.storage.log_event(*args, **kwargs)
        except Exception:
            logger.exception("Could not write to the event log")

    def poll_once(self) -> None:
        started = time.monotonic()
        watched = self._load_watched()
        seat_courses = watched.seat_courses
        new_section_courses = watched.new_section_courses
        missing = watched.missing
        run = _Pass()
        self._recheck_cache = {}

        # Every course gets one short try. One that fails goes to the back of
        # the line for a second, so a stalled request holds up nobody else.
        queue: deque[tuple[CourseKey, float | None]] = deque(
            (key, None)
            for key in self._courses_due(watched)
        )
        failures_in_a_row = 0
        while queue:
            key, failed_at = queue.popleft()
            if failed_at is not None:
                pause = failed_at + RETRY_PAUSE_SECONDS - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
            self._tried_at[key] = time.monotonic()
            self._alive()
            try:
                run.api_calls += 1
                sections = self._fetch(key, quick=failed_at is None)
            except USCCourseNotFound:
                failures_in_a_row = 0
                run.answered += 1
                self._settled.pop(key, None)
                if key in seat_courses:
                    run.worked = True
                    self._guarded(
                        key, run,
                        lambda: self._process_missing_course(
                            key, missing, run,
                            also_watched_for_new=key in new_section_courses,
                        ),
                    )
                else:
                    # A new-section watch on a course USC hasn't posted yet
                    # is expected.
                    self._failing.pop(key, None)
                    run.absent.append(key)
                continue
            except USCRateLimited as exc:
                self._note_failed(key, exc, run)
                self._stop_pass(key, run)
                break
            except USCBadReply as exc:
                # USC is up; this one answer is no good, and asking again
                # would only get it again.
                failures_in_a_row = 0
                run.answered += 1
                self._note_failed(key, exc, run)
                continue
            except USCAPIError as exc:
                failures_in_a_row += 1
                final = failed_at is not None or isinstance(exc, USCClientError)
                if final:
                    self._note_failed(key, exc, run)
                if failures_in_a_row >= CONSECUTIVE_FAILURES_TO_STOP:
                    if not final:
                        self._note_failed(key, exc, run)
                    self._stop_pass(key, run)
                    if self._error_backoff == 0:
                        self._log_event(
                            "warning",
                            "poll",
                            f"Stopped this check after {failures_in_a_row} "
                            "failed USC requests in a row.",
                        )
                    break
                if not final:
                    queue.append((key, time.monotonic()))
                continue
            failures_in_a_row = 0
            run.answered += 1
            self._guarded(
                key, run,
                lambda: self._process_listing(
                    key, sections, watched, run
                ),
            )

        for term_code, course_code in run.absent:
            if (term_code, course_code) in self._settled_absent:
                continue
            run.worked = True
            self._note_absent_course(
                term_code, course_code, reload_suspected=run.reload_suspected
            )

        now = time.monotonic()
        if run.answered or not run.api_calls:
            self._silent_since = None
        elif self._silent_since is None:
            self._silent_since = now

        # Forget sections and courses nobody watches any more.
        if self._missing_checks:
            live = self.storage.tracked_section_ids()
            for ref in self._missing_checks.keys() - live:
                del self._missing_checks[ref]
        courses = seat_courses | new_section_courses
        for table in (self._failing, self._missing_recheck_at, self._tried_at):
            for key in table.keys() - courses:
                del table[key]

        # Slow down only when USC itself looks down. One slow or vanished
        # course must not delay the alerts for all the others.
        if run.stopped or (run.api_errors and not run.answered):
            self._error_backoff = min(self._error_backoff + 1, MAX_BACKOFF_STEPS)
        else:
            self._error_backoff = 0

        elapsed_ms = int((time.monotonic() - started) * 1000)
        self.last_poll_at = datetime.now(timezone.utc)
        self.last_poll_ms = elapsed_ms
        self.last_poll_quiet = not (run.worked or run.api_errors)
        with self._stats_lock:
            for name, count in {
                "polls": 1,
                "api_calls": run.api_calls,
                "api_errors": run.api_errors,
                "notifications": run.notifications,
                "latency_ms": elapsed_ms,
            }.items():
                self._stats[name] = self._stats.get(name, 0) + count
        if (
            not self.last_poll_quiet
            or time.monotonic() - self._saved_at >= FULL_CHECK_SECONDS
        ):
            try:
                self.save_progress()
            except sqlite3.Error:
                logger.exception("Could not save poll counters")

    def _guarded(
        self, key: CourseKey, run: _Pass, work: Callable[[], None]
    ) -> None:
        """Do one course's work. If it breaks, only that course is affected,
        and the next check does it again from the start."""
        try:
            work()
        except Exception as exc:
            logger.exception("Processing failed for %s term %s", key[1], key[0])
            self._settled.pop(key, None)
            self._note_failed(key, exc, run)
            return
        if key in getattr(self.usc_client, "partly_unreadable", ()):
            self._note_failed(
                key, USCBadReply("some sections could not be read"), run
            )
        else:
            self._failing.pop(key, None)

    def _process_listing(
        self,
        key: CourseKey,
        sections: list[SectionInfo],
        watched: _Watched,
        run: _Pass,
    ) -> None:
        self._missing_recheck_at.pop(key, None)
        settled = self._settled.get(key)
        if (
            settled is not None
            and time.monotonic() < settled.until
            and settled.sections == sections
        ):
            self.storage.touch_checked(settled.section_refs)
            return
        self._settled.pop(key, None)
        run.worked = True
        settled = self._process_course(key, sections, watched.missing, run)
        if key in watched.new_section_courses:
            since = watched.absences.get(key)
            if since is not None:
                self._settle_absence(*key, since)
            run.notifications += self._process_new_sections(*key, sections)
        if settled is not None:
            self._settled[key] = settled

    def save_progress(self) -> None:
        """Write counters and check times held in memory. Safe to call from
        any thread, before reading them back from the database."""
        with self._stats_lock:
            stats, self._stats = self._stats, {}
        if stats:
            self._saved_at = time.monotonic()
            self.storage.save_poll_progress(stats)

    def _load_watched(self) -> _Watched:
        try:
            # Read the version first: a change that lands while we are loading,
            # or any time later, makes the next poll load again.
            version = self.storage.data_version()
            if self._watched is not None and version == self._watched_version:
                return self._watched
            new_section_courses = set(self.storage.course_watch_courses())
            watched = _Watched(
                seat_courses=set(self.storage.tracked_courses()),
                new_section_courses=new_section_courses,
                listened=self.storage.listened_courses(),
                absences=(
                    self.storage.course_absences() if new_section_courses else {}
                ),
                missing=self.storage.missing_sections(),
            )
        except sqlite3.Error:
            if self._watched is None:
                raise
            # Busy or briefly unreadable. The list from last time is far
            # better than not checking; look again next time.
            logger.exception("Could not load watches; using the last list")
            self._watched_version = None
            self._settled.clear()
            return self._watched
        self._watched, self._watched_version = watched, version
        self._settled.clear()
        self._settled_absent.clear()
        return watched

    def _courses_due(self, watched: _Watched) -> list[CourseKey]:
        """Courses to check now, starting where an interrupted poll stopped."""
        now = time.monotonic()

        def due(key: CourseKey) -> bool:
            if key not in watched.listened:
                last = self._tried_at.get(key)
                if last is not None and now - last < PAUSED_RECHECK_SECONDS:
                    return False
            return (
                key in watched.new_section_courses
                or now >= self._missing_recheck_at.get(key, 0.0)
            )

        courses = sorted(
            filter(due, watched.seat_courses | watched.new_section_courses)
        )
        if self._resume_from is not None:
            start = next(
                (i for i, key in enumerate(courses) if key >= self._resume_from),
                0,
            )
            courses = courses[start:] + courses[:start]
            self._resume_from = None
        return courses

    def _fetch(self, key: CourseKey, *, quick: bool) -> list[SectionInfo]:
        """One request to USC; the poll decides when to try again."""
        if isinstance(self.usc_client, USCClient):
            return self.usc_client.get_sections(
                *key, attempts=1, timeout=QUICK_TIMEOUT if quick else None
            )
        return self.usc_client.get_sections(*key)

    def _stop_pass(self, key: CourseKey, run: _Pass) -> None:
        """Stop here; the next poll (after any cooldown) resumes at ``key``."""
        run.stopped = True
        self._resume_from = key

    def _note_failed(
        self, key: CourseKey, exc: Exception, run: _Pass
    ) -> None:
        """This poll got no answer for a course. Log it if it keeps happening,
        or at once if USC answered nothing at all."""
        run.api_errors += 1
        term_code, course_code = key
        logger.warning(
            "Fetch failed for %s term %s: %s", course_code, term_code, exc
        )
        now = time.monotonic()
        state = self._failing.setdefault(key, _Failing(since=now))
        state.checks += 1
        if state.logged_at is None:
            if state.checks < FAILURES_TO_LOG and run.answered:
                return
        elif now - state.logged_at < FAILURE_LOG_SECONDS:
            return
        state.logged_at = now
        repeated = (
            f" ({state.checks} checks in a row)" if state.checks > 1 else ""
        )
        self._log_event(
            "error",
            "poll",
            f"USC API error for {course_code} (term {term_code}){repeated}: "
            f"{exc}",
        )

    def _process_course(
        self,
        key: CourseKey,
        sections: list[SectionInfo],
        missing: dict[int, MissingSection],
        run: _Pass,
    ) -> _Settled | None:
        """Compare every watched section of one course with a fresh listing.

        Returns how long the result stands if USC keeps sending this listing
        and the database doesn't change, or None if it needs another look.
        """
        full_check_at = time.monotonic() + FULL_CHECK_SECONDS
        tracked_sections = self.storage.sections_for_course(*key)
        if not tracked_sections:
            return _Settled(sections, [], full_check_at)
        by_id = {section.section_id: section for section in sections}
        # One watcher query and one state write per course, not several per
        # section: on a small VM the per-call database cost dominates.
        watchers_by_ref = self.storage.watchers_for_course(*key)
        states: list[dict] = []
        unlisted: list[TrackedSection] = []
        returned: list[int] = []
        try:
            for tracked in tracked_sections:
                section = by_id.get(tracked.section_id)
                if section is None:
                    unlisted.append(tracked)
                    continue
                if tracked.id in missing:
                    returned.append(tracked.id)
                run.notifications += self._process_section(
                    tracked, section,
                    watchers=watchers_by_ref.get(tracked.id, []),
                    states=states,
                )
        finally:
            self.storage.update_tracked_states(states)
        if returned:
            self._sections_returned(key, returned, missing)
        if unlisted:
            run.notifications += self._process_missing(
                key, unlisted, missing, watchers_by_ref, course_gone=False
            )
            return None
        # What was stored can differ from this listing: a re-check saw newer
        # numbers, or failed and left a change to confirm. Then look again.
        stored = {state["section_ref"]: state for state in states}
        for tracked in tracked_sections:
            state, section = stored[tracked.id], by_id[tracked.section_id]
            if any(
                state[name] != getattr(section, name)
                for name in (
                    "registered_seats", "total_seats", "is_cancelled",
                    "is_open", "has_d_clearance",
                )
            ):
                return None
        until = full_check_at
        for tracked in tracked_sections:
            wait = self._seconds_until_due(
                by_id[tracked.section_id], watchers_by_ref.get(tracked.id, [])
            )
            until = min(until, time.monotonic() + wait)
        return _Settled(sections, [t.id for t in tracked_sections], until)

    @staticmethod
    def _seconds_until_due(
        section: SectionInfo, watchers: list[Watcher]
    ) -> float:
        """When time alone (a reminder, a retry) next calls for an alert.

        Everything else that could, such as a sent alert, a new watch or a
        changed setting, is a database change and starts a fresh check.
        """
        wait = float(FULL_CHECK_SECONDS)
        for watcher in watchers:
            if watcher.paused or watcher.user_disabled:
                continue
            if watcher.cancel_alert_pending or watcher.d_clearance_alert_pending:
                return 0.0
            if (
                section.is_open
                and watcher.last_notified_open
                and watcher.reminder_interval_seconds > 0
            ):
                wait = min(
                    wait,
                    watcher.reminder_interval_seconds
                    - _age_seconds(watcher.last_notified_open),
                )
        return max(0.0, wait)

    # ------------------------------------------------- no longer listed

    def _process_missing_course(
        self,
        key: CourseKey,
        missing: dict[int, MissingSection],
        run: _Pass,
        *,
        also_watched_for_new: bool,
    ) -> None:
        """USC has no listing at all for a course with watched sections."""
        tracked = self.storage.sections_for_course(*key)
        run.notifications += self._process_missing(
            key, tracked, missing, self.storage.watchers_for_course(*key),
            course_gone=True,
        )
        if not all(self._missing_confirmed(t.id, missing) for t in tracked):
            run.reload_suspected = True
        elif not also_watched_for_new:
            self._missing_recheck_at[key] = (
                time.monotonic() + MISSING_RECHECK_SECONDS
            )

    def _missing_confirmed(
        self, section_ref: int, missing: dict[int, MissingSection]
    ) -> bool:
        row = missing.get(section_ref)
        if row is None:
            return False
        if row.alerted_at:
            return True
        return (
            self._missing_checks.get(section_ref, 0) >= MISSING_CHECKS_TO_CONFIRM
            and _age_seconds(row.missing_since) >= MISSING_CONFIRM_SECONDS
        )

    def _process_missing(
        self,
        key: CourseKey,
        tracked_sections: list[TrackedSection],
        missing: dict[int, MissingSection],
        watchers_by_ref: dict[int, list[Watcher]],
        *,
        course_gone: bool,
    ) -> int:
        """Track watched sections USC no longer lists; tell their watchers
        once it is clearly not a reload. Returns sends."""
        term_code, course_code = key
        for tracked in tracked_sections:
            self._missing_checks[tracked.id] = (
                self._missing_checks.get(tracked.id, 0) + 1
            )
        fresh = [t for t in tracked_sections if t.id not in missing]
        if fresh:
            self.storage.note_sections_missing([t.id for t in fresh])
            what = (
                f"{course_code} (term {term_code}) is" if course_gone
                else f"{course_code} section(s) "
                f"{', '.join(t.section_id for t in fresh)} "
                f"(term {term_code}) are"
            )
            message = f"{what} no longer listed by USC."
            logger.warning(message)
            self._log_event("warning", "poll", message)
        due = [
            t for t in tracked_sections
            if self._missing_confirmed(t.id, missing)
            and not missing[t.id].alerted_at
        ]
        if not due:
            return 0
        try:
            return self._alert_missing(key, due, missing, watchers_by_ref)
        except Exception:
            logger.exception(
                "No-longer-listed alert failed for %s term %s",
                course_code, term_code,
            )
            return 0

    def _alert_missing(
        self,
        key: CourseKey,
        due: list[TrackedSection],
        missing: dict[int, MissingSection],
        watchers_by_ref: dict[int, list[Watcher]],
    ) -> int:
        """One message per person per course, however many sections."""
        term_code, course_code = key
        by_user: dict[int, list[tuple[Watcher, TrackedSection]]] = {}
        for tracked in due:
            for watcher in watchers_by_ref.get(tracked.id, []):
                if (
                    watcher.paused or watcher.user_disabled
                    or watcher.watch_id in self._missing_told
                ):
                    continue
                by_user.setdefault(watcher.user_id, []).append((watcher, tracked))
        delivery = self._delivery_factory()
        sent = 0
        undelivered = False
        for rows in by_user.values():
            watcher = rows[0][0]
            if not delivery.watcher_has_channel(watcher):
                continue
            ids = [tracked.section_id for _, tracked in rows]
            result = delivery.notify_no_longer_listed(
                watcher, course_code, ids, term_code
            )
            if result.success:
                sent += 1
                self._missing_told.update(w.watch_id for w, _ in rows)
                self._log_event(
                    "info",
                    "alert",
                    f"No-longer-listed alert sent for {course_code} "
                    f"{', '.join(ids)}.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                undelivered = True
                logger.warning(
                    "No-longer-listed alert not delivered: %s", result.message
                )
        oldest = max(_age_seconds(missing[t.id].missing_since) for t in due)
        if undelivered and oldest < MISSING_ALERT_TTL_SECONDS:
            return sent  # the next check retries whoever was missed
        # Also re-arms the seat alarm: whatever was sent before the section
        # vanished is history if it comes back open.
        self.storage.mark_missing_alerted([t.id for t in due])
        for tracked in due:
            self._missing_told.difference_update(
                w.watch_id for w in watchers_by_ref.get(tracked.id, [])
            )
        return sent

    def _sections_returned(
        self,
        key: CourseKey,
        section_refs: Iterable[int],
        missing: dict[int, MissingSection],
    ) -> None:
        refs = list(section_refs)
        self.storage.clear_sections_missing(refs)
        for ref in refs:
            self._missing_checks.pop(ref, None)
        if any(missing[ref].alerted_at for ref in refs):
            term_code, course_code = key
            self._log_event(
                "info", "poll",
                f"{course_code} (term {term_code}) is listed by USC again.",
            )

    def _open_alert_due(self, watchers: list[Watcher]) -> bool:
        """True if any watcher would get a seat-open / reminder alert."""
        delivery = None
        for watcher in watchers:
            if watcher.paused or watcher.user_disabled:
                continue
            if plan_notification(
                watcher.last_notified_open, watcher.reminder_interval_seconds
            ) is None:
                continue
            delivery = delivery or self._delivery_factory()
            if delivery.watcher_has_channel(watcher):
                return True
        return False

    @staticmethod
    def _d_clearance_interested(watchers: list[Watcher]) -> bool:
        """True if any watcher is opted in (or already queued) for D → R."""
        for watcher in watchers:
            if watcher.user_disabled:
                continue
            if (
                watcher.alert_on_d_clearance_removal
                or watcher.d_clearance_alert_pending
            ):
                return True
        return False

    def _recheck_section(
        self, tracked: TrackedSection, section: SectionInfo
    ) -> SectionInfo | None:
        """Fresh USC snapshot right before alerting.

        Returns ``None`` when the confirmation fetch fails so callers can decide
        whether to keep the first read (seat-open) or refuse the transition
        (D → R).
        """
        try:
            if isinstance(self.usc_client, USCClient):
                fresh = self._recheck_from_shared_listing(tracked)
            else:
                fresh = self.usc_client.get_section(
                    tracked.term_code, tracked.course_code, tracked.section_id
                )
        except USCAPIError as exc:
            logger.warning(
                "Pre-alert re-check failed for %s %s: %s",
                tracked.course_code,
                tracked.section_id,
                exc,
            )
            return None
        if fresh is None:
            logger.warning(
                "Pre-alert re-check: %s %s missing from USC response",
                tracked.course_code,
                tracked.section_id,
            )
            return None
        return fresh

    def _recheck_from_shared_listing(
        self, tracked: TrackedSection
    ) -> SectionInfo | None:
        """One fresh course fetch serves every re-check in that course."""
        key = (tracked.term_code, tracked.course_code)
        listing = self._recheck_cache.get(key)
        if listing is None:
            try:
                # Short on purpose: a stalled re-check would hold back an alert
                # the first read already justifies.
                listing = self._fetch(key, quick=True)
            except USCAPIError as exc:
                listing = exc
            self._recheck_cache[key] = listing
        if isinstance(listing, USCAPIError):
            raise listing
        return next(
            (s for s in listing if s.section_id == str(tracked.section_id)),
            None,
        )

    def _process_section(
        self,
        tracked: TrackedSection,
        section: SectionInfo,
        *,
        watchers: list[Watcher] | None = None,
        states: list[dict] | None = None,
    ) -> int:
        """Compare with previous state, notify watchers. Returns sends.

        ``watchers`` is this section's watcher list if the caller already
        loaded it; it is reloaded here after any change to watch state.
        ``states`` collects the new section state for the caller to write in
        one batch; without it the state is written immediately.
        """
        if watchers is None:
            watchers = self.storage.watchers_for_section(tracked.id)
        was_cancelled = bool(tracked.is_cancelled)
        was_open = bool(tracked.is_open)
        had_d_clearance = bool(tracked.has_d_clearance)
        first_check = tracked.last_checked is None
        fetched_open = section.is_open
        sent = 0
        # When a D → R confirmation fetch fails, keep the prior clearance flag
        # so a later poll can confirm instead of silently consuming the event.
        store_has_d_clearance = section.has_d_clearance

        # Always refresh last_checked, even if notifying throws — otherwise a
        # broken alert path (e.g. non-latin1 ntfy Title) freezes the UI clock.
        try:
            clearance_removal_candidate = (
                had_d_clearance
                and not section.has_d_clearance
                and not section.is_cancelled
                and not first_check
            )
            needs_open_recheck = section.is_open and self._open_alert_due(watchers)
            needs_clearance_recheck = (
                clearance_removal_candidate
                and self._d_clearance_interested(watchers)
            )
            if needs_open_recheck or needs_clearance_recheck:
                fresh = self._recheck_section(tracked, section)
                if fresh is None:
                    if needs_clearance_recheck:
                        clearance_removal_candidate = False
                        store_has_d_clearance = had_d_clearance
                    # Seat-open keeps the first read (existing behavior).
                else:
                    section = fresh
                    store_has_d_clearance = section.has_d_clearance
                    clearance_removal_candidate = (
                        had_d_clearance
                        and not section.has_d_clearance
                        and not section.is_cancelled
                        and not first_check
                    )

            if clearance_removal_candidate:
                self._log_event(
                    "info",
                    "watch",
                    f"{section.course_code} section {section.section_id} "
                    f"(term {tracked.term_code}) changed from D-clearance "
                    "to R registration.",
                )
                self.storage.mark_d_clearance_alert_pending(tracked.id)
                watchers = self.storage.watchers_for_section(tracked.id)

            if section.has_d_clearance:
                # D returned — drop undelivered removals and re-arm next time.
                if any(w.d_clearance_alert_pending for w in watchers):
                    self.storage.clear_d_clearance_alert_pending_for_section(
                        tracked.id
                    )
            elif not section.is_cancelled:
                sent += self._deliver_pending_d_clearance_alerts(
                    tracked, section, watchers
                )

            if section.is_cancelled and not was_cancelled:
                self._log_event(
                    "warning",
                    "watch",
                    f"{section.course_code} section {section.section_id} "
                    f"(term {tracked.term_code}) was cancelled.",
                )
                self.storage.mark_cancel_alert_pending(tracked.id)
                watchers = self.storage.watchers_for_section(tracked.id)
            elif was_cancelled and not section.is_cancelled:
                # Reinstated: whatever was sent before the cancellation is
                # history, so the seat alarm is armed again.
                self.storage.clear_cancel_alert_pending_for_section(tracked.id)
                self.storage.clear_notified_for_section(tracked.id)
                watchers = self.storage.watchers_for_section(tracked.id)
                self._log_event(
                    "info",
                    "watch",
                    f"{section.course_code} section {section.section_id} "
                    f"(term {tracked.term_code}) is no longer cancelled.",
                )

            if section.is_cancelled:
                # Retried every poll until it goes out (or expires).
                sent += self._deliver_pending_cancel_alerts(
                    tracked, section, watchers
                )

            elif section.is_open:
                if not was_open and not first_check:
                    self._log_event(
                        "info",
                        "watch",
                        f"Seat opened in {section.course_code} section "
                        f"{section.section_id} (term {tracked.term_code}): "
                        f"{section.registered_seats}/{section.total_seats}.",
                    )
                sent += self._notify_watchers_open(tracked, section, watchers)

            elif was_open and not section.is_open:
                if any(w.last_notified_open for w in watchers):
                    self.storage.clear_notified_for_section(tracked.id)
                self._log_event(
                    "info",
                    "watch",
                    f"{section.course_code} section {section.section_id} "
                    f"(term {tracked.term_code}) filled up again "
                    f"({section.registered_seats}/{section.total_seats}).",
                )
            elif fetched_open:
                self._log_event(
                    "info",
                    "watch",
                    f"Seat in {section.course_code} {section.section_id} "
                    f"filled before alert "
                    f"({section.registered_seats}/{section.total_seats}); "
                    f"skipped notify.",
                )
        except Exception:
            logger.exception(
                "Notify failed for %s section %s — state will still update",
                section.course_code,
                section.section_id,
            )
            self._log_event(
                "error",
                "alert",
                f"Unexpected notify error for {section.course_code} "
                f"{section.section_id}.",
            )
        finally:
            state = dict(
                course_name=section.course_name,
                registered_seats=section.registered_seats,
                total_seats=section.total_seats,
                is_cancelled=section.is_cancelled,
                is_open=section.is_open,
                has_d_clearance=store_has_d_clearance,
                instructors=section.instructors,
                schedule_text=section.schedule_text,
            )
            if states is None:
                self.storage.update_tracked_state(tracked.id, **state)
            else:
                states.append({"section_ref": tracked.id, **state})
        return sent

    def _notify_watchers_open(
        self,
        tracked: TrackedSection,
        section: SectionInfo,
        watchers: list[Watcher] | None = None,
    ) -> int:
        if watchers is None:
            watchers = self.storage.watchers_for_section(tracked.id)
        delivery = self._delivery_factory()
        due: list[tuple[Watcher, str]] = []
        for watcher in watchers:
            if watcher.paused or watcher.user_disabled:
                continue
            kind = plan_notification(
                watcher.last_notified_open, watcher.reminder_interval_seconds
            )
            if kind is None or not delivery.watcher_has_channel(watcher):
                continue
            due.append((watcher, kind))
        # Priority watches first; otherwise the order people started watching.
        due.sort(key=lambda row: not row[0].priority)

        def send(row: tuple[Watcher, str]) -> NotifyResult:
            watcher, kind = row
            try:
                return delivery.notify_seat_open(
                    watcher,
                    section,
                    tracked.term_code,
                    reminder=(kind == "reminder"),
                )
            except Exception as exc:
                logger.exception(
                    "Seat-open notify crashed for watch %s", watcher.watch_id
                )
                return NotifyResult(False, str(exc))

        sent = 0
        for (watcher, kind), result in self._send_side_by_side(send, due):
            self._alive()
            if result.problem or not result.success:
                self._delivery_problem = (
                    f"The seat alert for {section.course_code} "
                    f"{section.section_id} to {watcher.username}: "
                    f"{result.problem or result.message}"
                )
            if result.success:
                sent += 1
                self.storage.mark_watch_notified(watcher.watch_id)
                self._log_event(
                    "info",
                    "alert",
                    f"{'Reminder' if kind == 'reminder' else 'Seat-open alert'} "
                    f"sent for {section.course_code} {section.section_id} "
                    f"({section.seats_available} seat(s) free)."
                    + (f" But {result.problem}" if result.problem else ""),
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self._log_event(
                    "error",
                    "alert",
                    f"Failed to send alert for {section.course_code} "
                    f"{section.section_id}: {result.message}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

    @staticmethod
    def _send_side_by_side(send, due):
        """Yield (row, result) in order. An email takes a second or two, so
        several people waiting on one seat shouldn't queue behind each other."""
        if len(due) < 2:
            for row in due:
                yield row, send(row)
            return
        with ThreadPoolExecutor(
            max_workers=min(ALERT_WORKERS, len(due)), thread_name_prefix="alert"
        ) as pool:
            yield from zip(due, pool.map(send, due))

    def _deliver_pending_cancel_alerts(
        self,
        tracked: TrackedSection,
        section: SectionInfo,
        watchers: list[Watcher] | None = None,
    ) -> int:
        """Deliver queued cancellation alerts; leave pending until success."""
        if watchers is None:
            watchers = self.storage.watchers_for_section(tracked.id)
        watchers = [
            w for w in watchers
            if w.cancel_alert_pending and not w.paused and not w.user_disabled
        ]
        if not watchers:
            return 0
        delivery = self._delivery_factory()
        sent = 0
        for watcher in watchers:
            if not delivery.watcher_has_channel(watcher):
                continue
            try:
                result = delivery.notify_cancelled(
                    watcher, section, tracked.term_code
                )
            except Exception as exc:
                logger.exception(
                    "Cancel notify crashed for watch %s", watcher.watch_id
                )
                ok, message = False, str(exc)
            else:
                ok, message = result.success, result.message
            if ok:
                sent += 1
                self.storage.clear_cancel_alert_pending(watcher.watch_id)
                self._log_event(
                    "info",
                    "alert",
                    f"Cancellation alert sent for {section.course_code} "
                    f"{section.section_id}.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self._log_event(
                    "error",
                    "alert",
                    f"Failed to send cancel alert for {section.course_code} "
                    f"{section.section_id}: {message} (will retry)",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

    def _deliver_pending_d_clearance_alerts(
        self,
        tracked: TrackedSection,
        section: SectionInfo,
        watchers: list[Watcher] | None = None,
    ) -> int:
        """Deliver queued D → R alerts; leave pending until success."""
        if watchers is None:
            watchers = self.storage.watchers_for_section(tracked.id)
        queued = [
            w for w in watchers
            if not w.paused
            and not w.user_disabled
            and w.d_clearance_alert_pending
            and w.alert_on_d_clearance_removal
        ]
        if not queued:
            return 0
        delivery = self._delivery_factory()
        sent = 0
        for watcher in queued:
            if not delivery.watcher_has_channel(watcher):
                continue
            try:
                result = delivery.notify_d_clearance_removed(
                    watcher, section, tracked.term_code
                )
            except Exception as exc:
                logger.exception(
                    "D-clearance notify crashed for watch %s", watcher.watch_id
                )
                self._log_event(
                    "error",
                    "alert",
                    f"Failed to send D-clearance removal alert for "
                    f"{section.course_code} {section.section_id}: {exc}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
                continue
            if result.success:
                sent += 1
                self.storage.clear_d_clearance_alert_pending(watcher.watch_id)
                self._log_event(
                    "info",
                    "alert",
                    f"D-clearance removal alert sent for "
                    f"{section.course_code} {section.section_id}; now R.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self._log_event(
                    "error",
                    "alert",
                    f"Failed to send D-clearance removal alert for "
                    f"{section.course_code} {section.section_id}: "
                    f"{result.message}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

    def _note_absent_course(
        self, term_code: int, course_code: str, *, reload_suspected: bool
    ) -> None:
        """USC has no listing for a course that is watched for new sections.

        A course with a starting list keeps it: an absence teaches nothing
        new, and queued alerts wait for the listing to come back. A course
        without one is recorded as unposted (so its first sections alert)
        once the absence has repeated enough times in a row.
        """
        try:
            if self.storage.course_baselined(term_code, course_code):
                self.storage.clear_course_absence(term_code, course_code)
                self._settled_absent.add((term_code, course_code))
                return
            if reload_suspected:
                return
            checks, _ = self.storage.note_course_absent(term_code, course_code)
            if checks < ABSENT_POLLS_TO_CONFIRM:
                return
            self.storage.record_empty_course_baseline(term_code, course_code)
            self.storage.clear_course_absence(term_code, course_code)
        except Exception:
            logger.exception(
                "Absent-course check failed for %s term %s",
                course_code, term_code,
            )

    def _settle_absence(
        self, term_code: int, course_code: str, since: str
    ) -> None:
        """A listing arrived; resolve any unconfirmed run of absences.

        Usually the absences were a reload and the listing becomes the
        starting list. But an absence that began long enough ago was real:
        the course was posted while we could not check, so it starts from
        an empty list and every section in this listing alerts.
        """
        try:
            if not self.storage.course_baselined(term_code, course_code):
                first = datetime.fromisoformat(since)
                if first.tzinfo is None:
                    first = first.replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - first).total_seconds()
                if age >= ABSENT_CONFIRM_SECONDS:
                    self.storage.record_empty_course_baseline(
                        term_code, course_code
                    )
            self.storage.clear_course_absence(term_code, course_code)
        except Exception:
            logger.exception(
                "Absence settle failed for %s term %s", course_code, term_code
            )

    def _process_new_sections(
        self, term_code: int, course_code: str, sections: list[SectionInfo]
    ) -> int:
        """Record newly listed sections and alert course watchers. Returns sends."""
        try:
            course_name = sections[0].course_name if sections else None
            new_ids = self.storage.record_course_sections(
                term_code, course_code, sections, course_name=course_name
            )
            if new_ids:
                self._log_event(
                    "info",
                    "watch",
                    f"New section(s) in {course_code} (term {term_code}): "
                    f"{', '.join(new_ids)}.",
                )
            return self._deliver_new_section_alerts(
                term_code, course_code, sections
            )
        except Exception:
            logger.exception(
                "New-section check failed for %s term %s", course_code, term_code
            )
            self._log_event(
                "error",
                "alert",
                f"Unexpected new-section check error for {course_code} "
                f"(term {term_code}).",
            )
            return 0

    def _deliver_new_section_alerts(
        self, term_code: int, course_code: str, sections: list[SectionInfo]
    ) -> int:
        """Send queued new-section alerts; leave them queued until success."""
        by_id = {section.section_id: section for section in sections}
        delivery = self._delivery_factory()
        sent = 0
        for watcher in self.storage.course_watchers(term_code, course_code):
            if not watcher.pending_section_ids:
                continue
            if watcher.paused or watcher.user_disabled:
                continue
            ready = [
                by_id[sid]
                for sid in watcher.pending_section_ids
                if sid in by_id and not by_id[sid].is_cancelled
            ]
            cancelled = [
                sid for sid in watcher.pending_section_ids
                if sid in by_id and by_id[sid].is_cancelled
            ]
            if cancelled:
                # Cancelled before we could say anything: nothing to report.
                self.storage.clear_course_watch_pending(
                    watcher.course_watch_id, cancelled
                )
            # A queued section that is merely missing from this listing stays
            # queued: USC drops sections from a response now and then, and
            # the alert should still go out if it is back on the next check.
            # One that never returns expires with the queue's time limit.
            if not ready or not delivery.watcher_has_channel(watcher):
                continue
            label = ", ".join(s.section_id for s in ready)
            try:
                result = delivery.notify_new_sections(watcher, ready, term_code)
            except Exception as exc:
                logger.exception(
                    "New-section notify crashed for course watch %s",
                    watcher.course_watch_id,
                )
                result_ok, result_message = False, str(exc)
            else:
                result_ok, result_message = result.success, result.message
            if result_ok:
                sent += 1
                self.storage.clear_course_watch_pending(
                    watcher.course_watch_id,
                    [s.section_id for s in ready],
                    delivered=True,
                )
                self._log_event(
                    "info",
                    "alert",
                    f"New-section alert sent for {course_code}: {label}.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self._log_event(
                    "error",
                    "alert",
                    f"Failed to send new-section alert for {course_code} "
                    f"({label}): {result_message}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

    def _poll_interval(self, elapsed: float = 0.0) -> float:
        """Seconds to wait now, ``elapsed`` seconds after the last poll began.

        The setting is the time between the starts of two checks, so a slow
        poll doesn't push the next one back.
        """
        raw = self.storage.get_setting("poll_interval_seconds", "30") or "30"
        try:
            interval = max(MIN_POLL_INTERVAL, int(raw))
        except ValueError:
            interval = 30
        jitter = random.uniform(-2.0, 2.0)
        backoff = BACKOFF_STEP_SECONDS * max(
            0, self._error_backoff - FAILED_POLLS_BEFORE_BACKOFF
        )
        cooldown = getattr(self.usc_client, "cooldown_remaining", None)
        wait = cooldown() if cooldown is not None else 0.0
        return max(
            MIN_PAUSE_SECONDS,
            max(MIN_POLL_INTERVAL, interval + jitter + backoff) - elapsed,
            wait + abs(jitter) + 2 if wait > 0 else 0.0,
        )

    def _maybe_purge(self) -> None:
        now = time.monotonic()
        if now - self._last_purge < PURGE_EVERY_SECONDS:
            return
        self._last_purge = now
        try:
            removed = self.storage.purge_old_data()
            if removed:
                logger.info("Purged %d old event/stat rows", removed)
        except Exception:
            logger.exception("Purge failed")
        release_free_memory()

    def _run_loop(self, stop: threading.Event | None = None) -> None:
        stop = stop or self._stop_event
        while not stop.is_set():
            started = time.monotonic()
            self._expected_by = started
            try:
                with self._pass_lock:
                    if stop.is_set():
                        break
                    if not self.paused:
                        self.poll_once()
                    else:
                        self._silent_since = None
                    self._maybe_purge()
            except Exception:
                logger.exception("Unexpected poller error")
                self._error_backoff = min(
                    self._error_backoff + 1, MAX_BACKOFF_STEPS
                )
            try:
                wait = self._poll_interval(time.monotonic() - started)
            except Exception:  # reading the setting failed: any pace will do
                logger.exception("Could not work out the next check")
                wait = float(MIN_POLL_INTERVAL)
            self._expected_by = time.monotonic() + wait
            if stop.wait(wait):
                break
