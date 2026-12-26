"""Push (ntfy) and email notification publishers."""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import TYPE_CHECKING

import requests

from usc_alarm.usc_api import SectionInfo
from usc_alarm.storage import sanitize_alert_body, sanitize_alert_subject

if TYPE_CHECKING:
    from usc_alarm.storage import CourseWatcher, SmtpConfig, Storage, Watcher

logger = logging.getLogger(__name__)

NTFY_BASE_URL = "https://ntfy.sh"
DEFAULT_TIMEOUT = 15


@dataclass
class NotifyResult:
    success: bool
    message: str


def _section_details(section: SectionInfo) -> str:
    details = []
    if section.section_type:
        details.append(section.section_type)
    if section.schedule_text and section.schedule_text != "TBA":
        details.append(section.schedule_text)
    if section.instructors:
        details.append(", ".join(section.instructors))
    return " | ".join(details)


def _open_copy(
    section: SectionInfo,
    term_code: int,
    *,
    reminder: bool = False,
    priority: bool = False,
    custom_subject: str = "",
    custom_body: str = "",
) -> tuple[str, str]:
    try:
        subject_note = sanitize_alert_subject(custom_subject)
        body_note = sanitize_alert_body(custom_body)
        status = "STILL OPEN" if reminder else "OPEN"
        title = f"{section.course_code}: {status}"
        if subject_note:
            title = f"{title}. {subject_note}"
        if priority:
            title = f"🚨 {title} 🚨"
        lines: list[str] = []
        if body_note:
            lines.append(body_note)
        lines.append(f"{section.course_code} Section {section.section_id}")
        lines.append(f"Term: {term_code}")
        lines.append(
            f"Seats: {section.registered_seats}/{section.total_seats} "
            f"({section.seats_available} available)"
        )
        details = _section_details(section)
        if details:
            lines.append(details)
        return title, "\n".join(lines)
    except Exception:
        logger.exception("Alert copy formatting failed; using a safe fallback")
        return (
            f"{section.course_code}: OPEN",
            f"{section.course_code} Section {section.section_id}",
        )


def _d_clearance_removed_copy(
    section: SectionInfo,
    term_code: int,
    *,
    priority: bool = False,
) -> tuple[str, str]:
    title = f"D-clearance removed: {section.course_code}"
    if priority:
        title = f"🚨 {title} 🚨"
    message = (
        f"{section.course_name} section {section.section_id} now shows R "
        "registration instead of D-clearance.\n"
        f"Term: {term_code}"
    )
    details = _section_details(section)
    if details:
        message += "\n" + details
    return title, message


NEW_SECTIONS_LISTED_MAX = 8


def _new_sections_copy(
    sections: list[SectionInfo], term_code: int
) -> tuple[str, str]:
    """Title/body for sections that newly appeared in a watched course."""
    first = sections[0]
    count = len(sections)
    noun = "section" if count == 1 else "sections"
    title = f"{first.course_code}: {count} new {noun}"
    lines = [
        f"{first.course_name} has {count} new {noun} on the schedule.",
        f"Term: {term_code}",
        "",
    ]
    for section in sections[:NEW_SECTIONS_LISTED_MAX]:
        if section.total_seats > 0:
            seats = (
                f"{section.registered_seats}/{section.total_seats} "
                f"({section.seats_available} available)"
            )
        else:
            seats = "seats not posted yet"
        line = f"Section {section.section_id}: {seats}"
        if section.has_d_clearance:
            line += ", D-clearance"
        lines.append(line)
        details = _section_details(section)
        if details:
            lines.append(f"  {details}")
    hidden = count - NEW_SECTIONS_LISTED_MAX
    if hidden > 0:
        lines.append(f"…and {hidden} more.")
    return title, "\n".join(lines)


def _ntfy_header_text(value: str) -> str:
    """Strip non-latin-1 chars so requests can encode the Title header.

    Putting 🚨 in Title used to raise UnicodeEncodeError and abort the poller
    before last_checked updated — priority watches looked frozen for hours.
    """
    cleaned = value.encode("latin-1", "ignore").decode("latin-1").strip()
    return cleaned or "CoursePilot alert"


class Notifier:
    def __init__(
        self,
        topic: str,
        base_url: str = NTFY_BASE_URL,
        timeout: int = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ) -> None:
        self.topic = topic.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self.topic)

    def _publish(
        self,
        title: str,
        message: str,
        *,
        priority: str = "default",
        tags: str | None = None,
    ) -> NotifyResult:
        if not self.configured:
            return NotifyResult(False, "ntfy topic is not configured")

        url = f"{self.base_url}/{self.topic}"
        # requests encodes header values as latin-1. Keep Title ASCII-safe;
        # put emoji / emphasis in Tags (and the UTF-8 body) instead.
        headers = {
            "Title": _ntfy_header_text(title),
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = tags

        try:
            response = self.session.post(
                url,
                data=message.encode("utf-8"),
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return NotifyResult(True, "Notification sent")
        except (requests.RequestException, UnicodeError, ValueError) as exc:
            logger.exception("Failed to send ntfy notification")
            return NotifyResult(False, str(exc))

    def notify_seat_open(
        self,
        section: SectionInfo,
        term_code: int,
        *,
        reminder: bool = False,
        priority: bool = False,
        custom_subject: str = "",
        custom_body: str = "",
    ) -> NotifyResult:
        # Title must stay latin-1-safe for HTTP headers. Emoji go in the body
        # and Tags (ntfy shows rotating_light as 🚨 on the phone).
        title, message = _open_copy(
            section,
            term_code,
            reminder=reminder,
            priority=False,
            custom_subject=custom_subject,
            custom_body=custom_body,
        )
        if priority:
            title = f"[PRIORITY] {title}"
            message = f"🚨 PRIORITY WATCH\n{message}"
            ntfy_priority = "max"
            tags = "rotating_light,rotating_light,usc"
        else:
            ntfy_priority = "high" if reminder else "default"
            tags = "usc"
        return self._publish(title, message, priority=ntfy_priority, tags=tags)

    def notify_cancelled(self, section: SectionInfo, term_code: int) -> NotifyResult:
        title = "USC section cancelled"
        message = (
            f"{section.course_name} section {section.section_id} was cancelled.\n"
            f"Term: {term_code}"
        )
        return self._publish(title, message, priority="default", tags="warning,usc")

    def notify_d_clearance_removed(
        self,
        section: SectionInfo,
        term_code: int,
        *,
        priority: bool = False,
    ) -> NotifyResult:
        title, message = _d_clearance_removed_copy(
            section, term_code, priority=False
        )
        if priority:
            title = f"[PRIORITY] {title}"
            message = f"🚨 PRIORITY WATCH\n{message}"
            ntfy_priority = "max"
            tags = "rotating_light,usc"
        else:
            ntfy_priority = "default"
            tags = "unlock,usc"
        return self._publish(
            title, message, priority=ntfy_priority, tags=tags
        )

    def notify_new_sections(
        self, sections: list[SectionInfo], term_code: int
    ) -> NotifyResult:
        title, message = _new_sections_copy(sections, term_code)
        return self._publish(title, message, priority="high", tags="new,usc")

    def send_test(self) -> NotifyResult:
        return self._publish(
            "CoursePilot test",
            "Notifications are working. You'll be alerted when a watched seat opens.",
            priority="default",
            tags="white_check_mark",
        )


class EmailNotifier:
    def __init__(self, to_email: str, smtp: SmtpConfig) -> None:
        self.to_email = to_email.strip()
        self.smtp = smtp

    @property
    def configured(self) -> bool:
        return bool(self.to_email) and self.smtp.configured

    def _send(self, subject: str, body: str) -> NotifyResult:
        if not self.configured:
            return NotifyResult(False, "email is not configured")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.smtp.from_addr
        msg["To"] = self.to_email
        msg.set_content(body)

        try:
            with smtplib.SMTP(self.smtp.host, self.smtp.port, timeout=20) as server:
                server.starttls()
                server.login(self.smtp.user, self.smtp.password)
                server.send_message(msg)
            return NotifyResult(True, "Email sent")
        except smtplib.SMTPAuthenticationError as exc:
            logger.exception("SMTP authentication failed")
            return NotifyResult(
                False,
                "SMTP sign-in rejected. For Gmail, use an app password "
                f"(not your regular password). Server said: {exc.smtp_code}",
            )
        except smtplib.SMTPException as exc:
            logger.exception("Failed to send email notification")
            return NotifyResult(False, str(exc))
        except (OSError, UnicodeError) as exc:
            logger.exception("SMTP send failed")
            return NotifyResult(False, str(exc))

    def notify_seat_open(
        self,
        section: SectionInfo,
        term_code: int,
        *,
        reminder: bool = False,
        priority: bool = False,
        custom_subject: str = "",
        custom_body: str = "",
    ) -> NotifyResult:
        subject, body = _open_copy(
            section,
            term_code,
            reminder=reminder,
            priority=priority,
            custom_subject=custom_subject,
            custom_body=custom_body,
        )
        return self._send(subject, body)

    def notify_cancelled(self, section: SectionInfo, term_code: int) -> NotifyResult:
        subject = "USC section cancelled"
        body = (
            f"{section.course_name} section {section.section_id} was cancelled.\n"
            f"Term: {term_code}"
        )
        return self._send(subject, body)

    def notify_d_clearance_removed(
        self,
        section: SectionInfo,
        term_code: int,
        *,
        priority: bool = False,
    ) -> NotifyResult:
        subject, body = _d_clearance_removed_copy(
            section, term_code, priority=priority
        )
        return self._send(subject, body)

    def notify_new_sections(
        self, sections: list[SectionInfo], term_code: int
    ) -> NotifyResult:
        subject, body = _new_sections_copy(sections, term_code)
        return self._send(subject, body)

    def send_test(self) -> NotifyResult:
        return self._send(
            "CoursePilot test",
            "Email alerts are working. You'll be notified when a watched seat opens.",
        )

    def send_verification_code(self, code: str, minutes_valid: int) -> NotifyResult:
        return self._send(
            f"CoursePilot verification code: {code}",
            f"Your verification code is: {code}\n\n"
            f"Enter it in CoursePilot to confirm this email address. "
            f"The code expires in {minutes_valid} minutes.\n\n"
            "If you didn't request this, you can ignore this email.",
        )

    def send_account_approved(self, username: str) -> NotifyResult:
        return self._send(
            "CoursePilot account approved",
            f"Hi {username},\n\n"
            "Your CoursePilot account has been approved. "
            "You can sign in and start watching sections.\n\n"
            "— CoursePilot",
        )

    def send_account_rejected(self, username: str, note: str = "") -> NotifyResult:
        body = (
            f"Hi {username},\n\n"
            "Your request for a CoursePilot account was not approved.\n"
        )
        if note.strip():
            body += f"\nMessage from the admin:\n{note.strip()}\n"
        body += "\n— CoursePilot"
        return self._send("CoursePilot account not approved", body)

    def send_account_info_request(
        self, username: str, note: str
    ) -> NotifyResult:
        return self._send(
            "CoursePilot: more information needed",
            f"Hi {username},\n\n"
            "An admin reviewed your CoursePilot account request and needs "
            "a bit more information before approving it.\n\n"
            f"{note.strip()}\n\n"
            "Reply to this email with the details, or contact the person who "
            "shared access with you.\n\n"
            "— CoursePilot",
        )

    def send_invite(
        self, invite_url: str, invited_by: str, days_valid: int
    ) -> NotifyResult:
        return self._send(
            "You're invited to CoursePilot",
            f"{invited_by} invited you to CoursePilot — get a phone or "
            "email alert the moment a seat opens in a watched USC section.\n\n"
            "Create your account with this link (your account is approved "
            "automatically):\n\n"
            f"{invite_url}\n\n"
            f"The link works once and expires in {days_valid} days.\n\n"
            "— CoursePilot",
        )


class AlertDelivery:
    """Send alerts through every channel a watcher has configured."""

    # One shared HTTP session for ntfy across deliveries (connection reuse).
    _shared_session: requests.Session | None = None

    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self._smtp_cache: SmtpConfig | None = None

    @classmethod
    def _http(cls) -> requests.Session:
        if cls._shared_session is None:
            cls._shared_session = requests.Session()
        return cls._shared_session

    def _smtp(self) -> SmtpConfig:
        # Cache for this delivery instance (one poll notify batch / one request).
        if self._smtp_cache is None:
            self._smtp_cache = self.storage.get_smtp_config()
        return self._smtp_cache

    def _ntfy(self, topic: str) -> Notifier:
        return Notifier(topic, session=self._http())

    @staticmethod
    def _email_ready(watcher: Watcher) -> bool:
        """Email alerts only go to addresses the user has verified."""
        return bool(watcher.alert_email) and watcher.email_verified

    def watcher_has_channel(self, watcher: Watcher) -> bool:
        if watcher.ntfy_topic:
            return True
        return self._email_ready(watcher) and self._smtp().configured

    def notify_seat_open(
        self,
        watcher: Watcher,
        section: SectionInfo,
        term_code: int,
        *,
        reminder: bool = False,
    ) -> NotifyResult:
        errors: list[str] = []
        sent = False
        priority = bool(watcher.priority)

        if watcher.ntfy_topic:
            result = self._ntfy(watcher.ntfy_topic).notify_seat_open(
                section,
                term_code,
                reminder=reminder,
                priority=priority,
                custom_subject=watcher.custom_subject,
                custom_body=watcher.custom_body,
            )
            if result.success:
                sent = True
            else:
                errors.append(f"ntfy: {result.message}")

        if self._email_ready(watcher):
            result = EmailNotifier(watcher.alert_email, self._smtp()).notify_seat_open(
                section,
                term_code,
                reminder=reminder,
                priority=priority,
                custom_subject=watcher.custom_subject,
                custom_body=watcher.custom_body,
            )
            if result.success:
                sent = True
            else:
                errors.append(f"email: {result.message}")

        if sent:
            return NotifyResult(True, "Alert sent")
        if not watcher.ntfy_topic and not self._email_ready(watcher):
            return NotifyResult(False, "no notification channel configured")
        return NotifyResult(False, "; ".join(errors) or "delivery failed")

    def notify_cancelled(
        self, watcher: Watcher, section: SectionInfo, term_code: int
    ) -> NotifyResult:
        errors: list[str] = []
        sent = False

        if watcher.ntfy_topic:
            result = self._ntfy(watcher.ntfy_topic).notify_cancelled(
                section, term_code
            )
            if result.success:
                sent = True
            else:
                errors.append(f"ntfy: {result.message}")

        if self._email_ready(watcher):
            result = EmailNotifier(watcher.alert_email, self._smtp()).notify_cancelled(
                section, term_code
            )
            if result.success:
                sent = True
            else:
                errors.append(f"email: {result.message}")

        if sent:
            return NotifyResult(True, "Alert sent")
        if not watcher.ntfy_topic and not self._email_ready(watcher):
            return NotifyResult(False, "no notification channel configured")
        return NotifyResult(False, "; ".join(errors) or "delivery failed")

    def notify_d_clearance_removed(
        self, watcher: Watcher, section: SectionInfo, term_code: int
    ) -> NotifyResult:
        errors: list[str] = []
        sent = False
        priority = bool(watcher.priority)

        if watcher.ntfy_topic:
            result = self._ntfy(watcher.ntfy_topic).notify_d_clearance_removed(
                section, term_code, priority=priority
            )
            if result.success:
                sent = True
            else:
                errors.append(f"ntfy: {result.message}")

        if self._email_ready(watcher):
            result = EmailNotifier(
                watcher.alert_email, self._smtp()
            ).notify_d_clearance_removed(
                section, term_code, priority=priority
            )
            if result.success:
                sent = True
            else:
                errors.append(f"email: {result.message}")

        if sent:
            return NotifyResult(True, "Alert sent")
        if not watcher.ntfy_topic and not self._email_ready(watcher):
            return NotifyResult(False, "no notification channel configured")
        return NotifyResult(False, "; ".join(errors) or "delivery failed")

    def notify_new_sections(
        self,
        watcher: CourseWatcher,
        sections: list[SectionInfo],
        term_code: int,
    ) -> NotifyResult:
        errors: list[str] = []
        sent = False

        if watcher.ntfy_topic:
            result = self._ntfy(watcher.ntfy_topic).notify_new_sections(
                sections, term_code
            )
            if result.success:
                sent = True
            else:
                errors.append(f"ntfy: {result.message}")

        if self._email_ready(watcher):
            result = EmailNotifier(
                watcher.alert_email, self._smtp()
            ).notify_new_sections(sections, term_code)
            if result.success:
                sent = True
            else:
                errors.append(f"email: {result.message}")

        if sent:
            return NotifyResult(True, "Alert sent")
        if not watcher.ntfy_topic and not self._email_ready(watcher):
            return NotifyResult(False, "no notification channel configured")
        return NotifyResult(False, "; ".join(errors) or "delivery failed")

    def send_test(self, watcher: Watcher) -> NotifyResult:
        errors: list[str] = []
        sent = False

        if watcher.ntfy_topic:
            result = self._ntfy(watcher.ntfy_topic).send_test()
            if result.success:
                sent = True
            else:
                errors.append(f"ntfy: {result.message}")

        if self._email_ready(watcher):
            result = EmailNotifier(watcher.alert_email, self._smtp()).send_test()
            if result.success:
                sent = True
            else:
                errors.append(f"email: {result.message}")

        if sent:
            return NotifyResult(True, "Test sent")
        if not watcher.ntfy_topic and not self._email_ready(watcher):
            return NotifyResult(False, "set an email address or ntfy topic first")
        return NotifyResult(False, "; ".join(errors) or "test failed")

    def send_smtp_test(self, to_email: str) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_test()

    def send_verification_code(
        self, to_email: str, code: str, minutes_valid: int
    ) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_verification_code(
            code, minutes_valid
        )

    def send_account_approved(self, to_email: str, username: str) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_account_approved(username)

    def send_account_rejected(
        self, to_email: str, username: str, note: str = ""
    ) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_account_rejected(
            username, note
        )

    def send_account_info_request(
        self, to_email: str, username: str, note: str
    ) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_account_info_request(
            username, note
        )

    def send_invite(
        self, to_email: str, invite_url: str, invited_by: str, days_valid: int
    ) -> NotifyResult:
        return EmailNotifier(to_email, self._smtp()).send_invite(
            invite_url, invited_by, days_valid
        )
