"""Notices when alerts have quietly stopped working, and says so.

The poller already rides out slow or failing requests. This covers what it
cannot see from the inside: its own thread dying or hanging, USC refusing us
for a long time, one course it can never read, and an email password that
stopped working weeks before the next seat opens. What can be fixed is fixed;
the rest goes to the site owner's phone or inbox, once per problem.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from usc_alarm.notify import AlertDelivery, EmailNotifier
from usc_alarm.poller import Poller
from usc_alarm.storage import Storage

logger = logging.getLogger(__name__)

TICK_SECONDS = 30
# A check that is this late is not slow, it is stuck. The longest honest one,
# many slow emails during an outage, reports in between them.
STUCK_SECONDS = 10 * 60
# Tell the owner about a course, or all of USC, that gives no usable answer
# for this long. The longest gap in the Nov 2026 audit week was under 4 min.
BLIND_SECONDS = 10 * 60
# At most one "alert not delivered" notice per this long.
UNDELIVERED_QUIET_SECONDS = 6 * 3600
DAY_SECONDS = 24 * 3600
EMAIL_RETRY_SECONDS = 3600
FIRST_UPKEEP_SECONDS = 120


class Guardian:
    def __init__(
        self,
        storage: Storage,
        poller: Poller,
        should_run: Callable[[], bool],
        restart_process: Callable[[], None],
        delivery_factory: Callable[[], AlertDelivery] | None = None,
    ) -> None:
        self.storage = storage
        self.poller = poller
        self.should_run = should_run
        self.restart_process = restart_process
        self._delivery = delivery_factory or (lambda: AlertDelivery(storage))
        self._restarting = False
        # Problem → True once the owner has been told.
        self._told: dict[str, bool] = {}
        self._undelivered_told_at: float | None = None
        start = time.monotonic()
        self._email_check_at = start + FIRST_UPKEEP_SECONDS
        self._email_failures = 0
        self.email_ok: bool | None = None
        self._backup_at = start + FIRST_UPKEEP_SECONDS

    def start(self) -> None:
        threading.Thread(target=self._loop, name="guardian", daemon=True).start()

    def _loop(self) -> None:
        while True:
            time.sleep(TICK_SECONDS)
            self.tick()

    def tick(self) -> None:
        """One look at everything. No step can stop the others."""
        for step in (
            self._watch_poller, self._watch_usc, self._watch_delivery,
            self._check_email, self._back_up,
        ):
            try:
                step()
            except Exception:
                logger.exception("Guardian step failed: %s", step.__name__)

    # ------------------------------------------------------------- health

    def healthy(self) -> bool:
        """False when seats should be checked but aren't."""
        if not self.should_run():
            return True
        return (
            self.poller.running
            and self.poller.overdue_seconds() < STUCK_SECONDS
        )

    def _watch_poller(self) -> None:
        if self._restarting or not self.should_run():
            return
        if not self.poller.running:
            logger.error("Seat checks had stopped; starting them again")
            self.poller.start()
            self._log("Seat checks had stopped and were started again.")
            return
        late = self.poller.overdue_seconds()
        if late >= STUCK_SECONDS:
            # A stuck thread can't be stopped from outside, and a second one
            # beside it could alert twice. A new process is clean.
            self._restarting = True
            logger.error("Seat checks stuck for %.0f s; restarting", late)
            self._log("Seat checks were stuck, so the app restarted itself.")
            self.restart_process()

    # -------------------------------------------------- telling the owner

    def _log(self, message: str) -> None:
        try:
            self.storage.log_event("error", "system", message)
        except Exception:
            logger.exception("Could not log: %s", message)

    def _tell_owner(self, title: str, body: str) -> bool:
        result = self._delivery().notify_owner(title, body)
        if not result.success:
            logger.warning("Owner not reached: %s", result.message)
        return result.success

    def _problem(
        self, name: str, wrong: bool, title: str, body: str, fixed: str
    ) -> None:
        """Tell the owner once when something goes wrong, once when it's over."""
        if wrong and name not in self._told:
            self._log(f"{title}. {body}")
            self._told[name] = False
        if wrong and not self._told[name]:
            self._told[name] = self._tell_owner(title, body)
        elif not wrong and name in self._told:
            if self._told[name]:
                self._tell_owner(fixed, "Seat alerts are working normally.")
            del self._told[name]

    def _watch_usc(self) -> None:
        if not self.should_run() or self.poller.paused:
            return
        silent = self.poller.usc_silent_seconds() >= BLIND_SECONDS
        self._problem(
            "usc", silent,
            "OpenSeats can't reach USC",
            "No seat data for 10 minutes, so no seat alerts can go out. USC "
            "may be down, or may be refusing this server. Checks continue.",
            "OpenSeats can reach USC again",
        )
        if silent:
            return  # says it all; don't also list every course
        blind = set(self.poller.courses_unanswered(BLIND_SECONDS))
        known = {n for n in self._told if n.startswith("course:")}
        for name in known | {f"course:{c}" for c in blind}:
            course = name.removeprefix("course:")
            self._problem(
                name, course in blind,
                f"{course}: can't read seats",
                f"USC has given no fully usable answer for {course} for 10 "
                "minutes. Some or all of its watchers won't get alerts until "
                "it does. Other classes are fine.",
                f"{course}: seats readable again",
            )

    def _watch_delivery(self) -> None:
        problem = self.poller.take_delivery_problem()
        if problem is None:
            return
        now = time.monotonic()
        last = self._undelivered_told_at
        if last is not None and now - last < UNDELIVERED_QUIET_SECONDS:
            return
        if self._tell_owner("OpenSeats: an alert didn't get through", problem):
            self._undelivered_told_at = now

    # ------------------------------------------------------- daily upkeep

    def _check_email(self) -> None:
        """Sign in to the mail server daily, so a revoked password is found
        today and not when a seat opens."""
        now = time.monotonic()
        if now < self._email_check_at:
            return
        smtp = self.storage.get_smtp_config()
        if not smtp.configured:
            self.email_ok = None
            self._email_check_at = now + DAY_SECONDS
            return
        result = EmailNotifier.check_sign_in(smtp)
        self.email_ok = result.success
        self._email_failures = 0 if result.success else self._email_failures + 1
        self._email_check_at = now + (
            DAY_SECONDS if result.success else EMAIL_RETRY_SECONDS
        )
        # One failure can be a passing network problem.
        if result.success or self._email_failures >= 2:
            self._problem(
                "email", not result.success,
                "OpenSeats email isn't working",
                f"People who rely on email won't get alerts. {result.message}",
                "OpenSeats email works again",
            )

    def _back_up(self) -> None:
        now = time.monotonic()
        if now < self._backup_at:
            return
        self._backup_at = now + DAY_SECONDS
        problem = self.storage.back_up()
        self._problem(
            "database", problem is not None,
            "OpenSeats database problem",
            f"The daily backup failed: {problem} Earlier backups were kept.",
            "OpenSeats database backup works again",
        )
