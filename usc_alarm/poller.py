"""Background poller: checks watched sections and alerts every watcher.

Two kinds of watch share one USC fetch per course per poll: section watches
(seat opens, cancellation, D-clearance) and course watches (a section that
was not on the schedule before shows up).
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from usc_alarm.notify import AlertDelivery
from usc_alarm.storage import (
    Storage,
    TrackedSection,
    Watcher,
    plan_notification,
)
from usc_alarm.usc_api import (
    SectionInfo,
    USCAPIError,
    USCClient,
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
# USC is down or refusing us if this many courses in a row fail; stop the
# poll there instead of sending every remaining request into the outage.
CONSECUTIVE_FAILURES_TO_STOP = 2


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
        self._error_backoff = 0
        self._missing_reported: set[int] = set()
        self._last_purge = 0.0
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
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="usc-poller", daemon=True
        )
        self._thread.start()
        self.started_at = datetime.now(timezone.utc)
        logger.info("Poller started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        logger.info("Poller stopped")

    def poll_once(self) -> None:
        started = time.monotonic()
        seat_courses = set(self.storage.tracked_courses())
        new_section_courses = set(self.storage.course_watch_courses())

        api_calls = 0
        api_errors = 0
        notifications = 0
        had_errors = False
        absent: list[tuple[int, str]] = []
        # A course known to exist answering "no such course" means USC is
        # mid-reload, so no absence seen in this poll counts as evidence.
        reload_suspected = False
        absences = (
            self.storage.course_absences() if new_section_courses else {}
        )

        courses = sorted(seat_courses | new_section_courses)
        if self._resume_from is not None:
            start = next(
                (i for i, key in enumerate(courses) if key >= self._resume_from),
                0,
            )
            courses = courses[start:] + courses[:start]
            self._resume_from = None
        self._recheck_cache = {}
        consecutive_failures = 0

        for term_code, course_code in courses:
            try:
                api_calls += 1
                sections = self.usc_client.get_sections(term_code, course_code)
            except USCAPIError as exc:
                if isinstance(exc, USCCourseNotFound):
                    consecutive_failures = 0
                    if (term_code, course_code) not in seat_courses:
                        # A new-section watch on a course USC hasn't posted
                        # yet is expected, not an error. (When watched
                        # sections vanish with their course it still is one,
                        # below.)
                        absent.append((term_code, course_code))
                        continue
                    reload_suspected = True
                else:
                    consecutive_failures += 1
                api_errors += 1
                had_errors = True
                self._error_backoff = min(self._error_backoff + 1, 5)
                logger.warning(
                    "Fetch failed for %s term %s: %s", course_code, term_code, exc
                )
                self.storage.log_event(
                    "error",
                    "poll",
                    f"USC API error for {course_code} (term {term_code}): {exc}",
                )
                if isinstance(exc, USCRateLimited) or (
                    consecutive_failures >= CONSECUTIVE_FAILURES_TO_STOP
                ):
                    # Stop here; the next poll (after any cooldown) resumes
                    # with this course.
                    self._resume_from = (term_code, course_code)
                    if not isinstance(exc, USCRateLimited):
                        self.storage.log_event(
                            "warning",
                            "poll",
                            f"Stopped this check after {consecutive_failures} "
                            "failed USC requests in a row.",
                        )
                    break
                continue
            consecutive_failures = 0

            by_id = {section.section_id: section for section in sections}
            tracked_sections = self.storage.sections_for_course(
                term_code, course_code
            )
            # One watcher query and one state write per course, not several
            # per section: on a small VM the per-call database cost dominates.
            watchers_by_ref = (
                self.storage.watchers_for_course(term_code, course_code)
                if tracked_sections else {}
            )
            states: list[dict] = []
            try:
                for tracked in tracked_sections:
                    section = by_id.get(tracked.section_id)
                    if section is None:
                        self._report_missing(tracked)
                        continue
                    self._missing_reported.discard(tracked.id)
                    notifications += self._process_section(
                        tracked, section,
                        watchers=watchers_by_ref.get(tracked.id, []),
                        states=states,
                    )
            finally:
                self.storage.update_tracked_states(states)

            if (term_code, course_code) in new_section_courses:
                since = absences.get((term_code, course_code))
                if since is not None:
                    self._settle_absence(term_code, course_code, since)
                notifications += self._process_new_sections(
                    term_code, course_code, sections
                )

        for term_code, course_code in absent:
            self._note_absent_course(
                term_code, course_code, reload_suspected=reload_suspected
            )

        # Drop IDs for sections that were unwatched so the set cannot grow forever.
        if self._missing_reported:
            active_ids = self.storage.tracked_section_ids()
            self._missing_reported &= active_ids

        if not had_errors:
            self._error_backoff = 0

        elapsed_ms = int((time.monotonic() - started) * 1000)
        self.last_poll_at = datetime.now(timezone.utc)
        self.last_poll_ms = elapsed_ms
        self.storage.record_stat(
            polls=1,
            api_calls=api_calls,
            api_errors=api_errors,
            notifications=notifications,
            latency_ms=elapsed_ms,
        )

    def _report_missing(self, tracked: TrackedSection) -> None:
        if tracked.id in self._missing_reported:
            return
        self._missing_reported.add(tracked.id)
        message = (
            f"Section {tracked.section_id} of {tracked.course_code} "
            f"(term {tracked.term_code}) is no longer listed by USC."
        )
        logger.warning(message)
        self.storage.log_event("warning", "poll", message)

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
                listing = self.usc_client.get_sections(*key)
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
                self.storage.log_event(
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
                self.storage.log_event(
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
                self.storage.log_event(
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
                    self.storage.log_event(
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
                self.storage.log_event(
                    "info",
                    "watch",
                    f"{section.course_code} section {section.section_id} "
                    f"(term {tracked.term_code}) filled up again "
                    f"({section.registered_seats}/{section.total_seats}).",
                )
            elif fetched_open:
                self.storage.log_event(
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
            self.storage.log_event(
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
        sent = 0
        for watcher in watchers:
            if watcher.paused or watcher.user_disabled:
                continue
            kind = plan_notification(
                watcher.last_notified_open, watcher.reminder_interval_seconds
            )
            if kind is None:
                continue
            if not delivery.watcher_has_channel(watcher):
                continue
            try:
                result = delivery.notify_seat_open(
                    watcher,
                    section,
                    tracked.term_code,
                    reminder=(kind == "reminder"),
                )
            except Exception as exc:
                logger.exception(
                    "Seat-open notify crashed for watch %s", watcher.watch_id
                )
                self.storage.log_event(
                    "error",
                    "alert",
                    f"Failed to send alert for {section.course_code} "
                    f"{section.section_id}: {exc}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
                continue
            if result.success:
                sent += 1
                self.storage.mark_watch_notified(watcher.watch_id)
                self.storage.log_event(
                    "info",
                    "alert",
                    f"{'Reminder' if kind == 'reminder' else 'Seat-open alert'} "
                    f"sent for {section.course_code} {section.section_id} "
                    f"({section.seats_available} seat(s) free).",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self.storage.log_event(
                    "error",
                    "alert",
                    f"Failed to send alert for {section.course_code} "
                    f"{section.section_id}: {result.message}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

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
                self.storage.log_event(
                    "info",
                    "alert",
                    f"Cancellation alert sent for {section.course_code} "
                    f"{section.section_id}.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self.storage.log_event(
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
                self.storage.log_event(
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
                self.storage.log_event(
                    "info",
                    "alert",
                    f"D-clearance removal alert sent for "
                    f"{section.course_code} {section.section_id}; now R.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self.storage.log_event(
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
                self.storage.log_event(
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
            self.storage.log_event(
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
                self.storage.log_event(
                    "info",
                    "alert",
                    f"New-section alert sent for {course_code}: {label}.",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
            else:
                self.storage.log_event(
                    "error",
                    "alert",
                    f"Failed to send new-section alert for {course_code} "
                    f"({label}): {result_message}",
                    user_id=watcher.user_id,
                    username=watcher.username,
                )
        return sent

    def _poll_interval(self) -> float:
        raw = self.storage.get_setting("poll_interval_seconds", "30") or "30"
        try:
            interval = max(MIN_POLL_INTERVAL, int(raw))
        except ValueError:
            interval = 30
        jitter = random.uniform(-2.0, 2.0)
        backoff = self._error_backoff * 5
        cooldown = getattr(self.usc_client, "cooldown_remaining", None)
        wait = cooldown() if cooldown is not None else 0.0
        return max(
            MIN_POLL_INTERVAL, interval + jitter + backoff, wait + abs(jitter) + 2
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

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if not self.paused:
                    self.poll_once()
                self._maybe_purge()
            except Exception:
                logger.exception("Unexpected poller error")
                self._error_backoff = min(self._error_backoff + 1, 5)

            if self._stop_event.wait(self._poll_interval()):
                break
