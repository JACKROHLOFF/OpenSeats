"""SQLite persistence: users, watches, tracked sections, events, and stats.

Designed for a single small VM (e2-micro): one SQLite file in WAL mode,
shared by the web threads and the background poller. Event and stat rows
are pruned automatically so the database stays small.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Sequence

if TYPE_CHECKING:
    from usc_alarm.usc_api import SectionInfo

from werkzeug.security import check_password_hash, generate_password_hash

DEFAULT_DB_PATH = Path("data/alarm.db")
SCHEMA_VERSION = 18
# Idle database connections kept for reuse (web threads + poller + jobs).
POOL_MAX_IDLE = 8
# Settings are read many times per page and per check but change a few times a
# month. Writes through this object show at once; one made by another process
# (a maintenance script) shows within this long.
SETTINGS_CACHE_SECONDS = 2.0

ALERT_SUBJECT_MAX_CHARS = 80
ALERT_BODY_MAX_CHARS = 400
SCHEDULE_TEXT_MAX_CHARS = 160

OTP_LENGTH = 6
OTP_TTL_SECONDS = 15 * 60
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60
SMTP_PASSWORD_FILE = "smtp_password"

EVENT_RETENTION_DAYS = 7
STATS_RETENTION_DAYS = 8
# Undelivered new-section alerts older than this are dropped rather than
# sent days late once a user finally configures a channel.
NEW_SECTION_ALERT_TTL_DAYS = 2
# Cancellation alerts that could not be delivered are retried for this long.
CANCEL_ALERT_TTL_DAYS = 2

# Planner builds are intentionally serialized on the small production VM.  A
# process can still die after claiming a job, so the claim is a bounded lease
# rather than a permanent global lock.
PLANNER_JOB_LEASE_SECONDS = 15 * 60
PLANNER_JOB_LEASE_EXPIRED = "Planner job lease expired before completion."

APPROVAL_APPROVED = "approved"
APPROVAL_PENDING = "pending"
APPROVAL_REJECTED = "rejected"
APPROVAL_INFO_REQUESTED = "info_requested"
APPROVAL_STATUSES = frozenset({
    APPROVAL_APPROVED,
    APPROVAL_PENDING,
    APPROVAL_REJECTED,
    APPROVAL_INFO_REQUESTED,
})

PERMISSION_BASIC = "basic"
PERMISSION_EXPANDED = "expanded"
PERMISSION_LEVELS = frozenset({PERMISSION_BASIC, PERMISSION_EXPANDED})


# Offline catalogue records are intentionally much smaller than the saved
# source pages that produced them.  These limits mirror the conservative
# parser without making SQLite persistence depend on browser HTML.
COURSE_CATALOG_MAX_CATOID = 1_000_000
COURSE_CATALOG_MAX_LABEL_CHARS = 80
COURSE_CATALOG_MAX_TITLE_CHARS = 300
COURSE_CATALOG_MAX_RAW_PREREQUISITE_CHARS = 2_000
COURSE_CATALOG_MAX_PREREQUISITES = 32
COURSE_CATALOG_MAX_SOURCE_URL_CHARS = 1_000
COURSE_CATALOG_MAX_SOURCE_LABEL_CHARS = 2_000
COURSE_CATALOG_MAX_ISSUE_CHARS = 1_000
COURSE_CATALOG_MAX_TERMS_OFFERED_CHARS = 60
COURSE_CATALOG_MAX_CODES_QUERY = 4_096
_COURSE_CATALOG_CODE_RE = re.compile(r"[A-Z]{2,8} [0-9]{2,4}[A-Z]?")
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")

BASIC_SECTION_LIMIT = 25
DEFAULT_SECTION_LIMIT = 25
EXPANDED_SECTION_LIMIT = 150
MAX_SECTION_LIMIT = 500
MAX_WATCH_BATCH_SELECTIONS = 32
SECTION_LIMIT_UNLIMITED = 0  # Stored in course_limit; means no cap.
# Legacy aliases — DB column is still named course_limit.
BASIC_COURSE_LIMIT = BASIC_SECTION_LIMIT
DEFAULT_COURSE_LIMIT = DEFAULT_SECTION_LIMIT
MAX_COURSE_LIMIT = MAX_SECTION_LIMIT

INVITE_TTL_DAYS = 7

DEFAULT_SETTINGS: dict[str, str] = {
    "poll_interval_seconds": "30",
    "registration_open": "1",
    "poller_paused": "0",
    "approval_required": "0",
    "maintenance_mode": "0",
    "maintenance_message": "",
}

# What people see out of the box: alarms and the class search that feeds them.
# Everything else starts hidden; the Root page turns it back on.
DEFAULT_VISIBILITY: dict[str, str] = {
    "hide_schedule": "0",
    "hide_sub_seat_alerts": "0",
    "hide_sub_find_classes": "0",
    "hide_ratings": "1",
    "hide_extension": "1",
    "hide_plan": "1",
    "hide_explore": "1",
    "hide_sub_programs": "1",
    "hide_sub_graduate": "1",
}
# Set once these defaults are applied, so later choices on the Root page stick.
VISIBILITY_MARKER = "alarms_only_defaults"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_alert_subject(value: Any) -> str:
    """Single-line custom subject fragment. Never raises."""
    try:
        text = str(value or "")
    except Exception:
        return ""
    cleaned = "".join(
        " " if (ch < " " or ch == "\x7f") else ch for ch in text
    )
    return " ".join(cleaned.split())[:ALERT_SUBJECT_MAX_CHARS]


def sanitize_schedule_text(value: Any) -> str:
    """Single-line meeting days/times from USC. Never raises."""
    try:
        text = str(value or "")
    except Exception:
        return ""
    cleaned = "".join(
        " " if (ch < " " or ch == "\x7f") else ch for ch in text
    )
    return " ".join(cleaned.split())[:SCHEDULE_TEXT_MAX_CHARS]


def sanitize_alert_body(value: Any) -> str:
    """Plain-text custom body prefix. Never raises."""
    try:
        text = str(value or "")
    except Exception:
        return ""
    cleaned_chars: list[str] = []
    for ch in text:
        if ch in "\n\t" or (ch >= " " and ch != "\x7f"):
            cleaned_chars.append(ch)
        else:
            cleaned_chars.append(" ")
    cleaned = "".join(cleaned_chars)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    return "\n".join(lines).strip()[:ALERT_BODY_MAX_CHARS]


def resolve_alert_copy(
    section_value: str | None, course_value: str | None
) -> str:
    """Section override (including blank) wins; otherwise the course default."""
    if section_value is not None:
        return section_value
    return course_value or ""


def hour_bucket(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H")


def _normalize_instructor_list(
    value: Sequence[str] | list[str] | None,
) -> tuple[str, ...]:
    """Return cleaned instructor display names from a SectionInfo-like list."""
    if not value or isinstance(value, (str, bytes)):
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.split())
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        names.append(cleaned)
        if len(names) >= 8:
            break
    return tuple(names)


def _instructors_from_json(raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return list(_normalize_instructor_list(
        [item for item in parsed if isinstance(item, str)]
    ))


def normalize_catalog_course_code(value: Any) -> str:
    """Normalize and validate a concrete catalogue course code."""

    raw = re.sub(r"\s+", " ", str(value or "")[:100].strip()).upper()
    match = re.fullmatch(r"([A-Z]{2,8})[\s-]*([0-9]{2,4}[A-Z]?)", raw)
    if match is None:
        raise ValueError("record.course_code must be a concrete course code.")
    code = f"{match.group(1)} {match.group(2)}"
    if _COURSE_CATALOG_CODE_RE.fullmatch(code) is None:
        raise ValueError("record.course_code must be a concrete course code.")
    return code


def planner_semantic_preferences(preferences: Any) -> dict[str, list[str]]:
    """Return only preferences that change graduation-term placement.

    Instructor and meeting-time choices are intentionally excluded: they are
    applied later to real published sections and must not stale or rebuild a
    term-level graduation plan.
    """
    if not isinstance(preferences, dict):
        return {}

    def normalized_values(key: str) -> list[str]:
        raw = preferences.get(key) or []
        if isinstance(raw, (str, bytes)):
            raw = [raw]
        if not isinstance(raw, (list, tuple, set, frozenset)):
            return []
        return sorted({str(value).strip() for value in raw if str(value).strip()})

    return {
        "unavailable_term_codes": normalized_values("unavailable_term_codes"),
        "intended_course_codes": normalized_values("intended_course_codes"),
    }


@dataclass
class User:
    id: int
    username: str
    is_admin: bool
    is_disabled: bool
    approval_status: str
    ntfy_topic: str
    alert_email: str
    email_verified: bool
    reminder_interval_seconds: int
    created_at: str
    last_login_at: str | None
    permission_level: str = PERMISSION_BASIC
    course_limit: int = DEFAULT_COURSE_LIMIT
    watch_count: int = 0
    is_root_admin: bool = False
    disable_plan: bool = False
    disable_explore: bool = False
    disable_schedule: bool = False

    @property
    def is_approved(self) -> bool:
        return self.approval_status == APPROVAL_APPROVED

    @property
    def awaits_approval(self) -> bool:
        return self.approval_status in (
            APPROVAL_PENDING, APPROVAL_INFO_REQUESTED,
        )

    @property
    def tier(self) -> str:
        """Display tier: root admin > admin > stored permission level."""
        if self.is_root_admin:
            return "root"
        if self.is_admin:
            return "admin"
        return self.permission_level

    @property
    def can_set_own_limit(self) -> bool:
        """Only admins can change section capacity (including their own)."""
        return self.is_admin

    @property
    def has_unlimited_sections(self) -> bool:
        return self.effective_section_limit is None

    @property
    def effective_section_limit(self) -> int | None:
        """Section watch cap from the course_limit column. None means
        unlimited. Expanded accounts are hard-capped at
        EXPANDED_SECTION_LIMIT even if a higher value is stored."""
        if self.course_limit == SECTION_LIMIT_UNLIMITED:
            if self.is_admin or self.permission_level != PERMISSION_EXPANDED:
                return None
            return EXPANDED_SECTION_LIMIT
        limit = self.course_limit
        if not self.is_admin and self.permission_level == PERMISSION_EXPANDED:
            return min(max(limit, 1), EXPANDED_SECTION_LIMIT)
        return limit

@dataclass
class Invite:
    id: int
    email: str
    invited_by: str
    created_at: str
    expires_at: str
    used_at: str | None

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    @property
    def is_expired(self) -> bool:
        try:
            expires = datetime.fromisoformat(self.expires_at)
        except ValueError:
            return True
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) > expires


@dataclass
class SmtpPublicConfig:
    """SMTP settings safe to show in the admin UI (no password)."""

    host: str
    port: int
    user: str
    from_addr: str
    password_set: bool


@dataclass
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    from_addr: str

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password and self.from_addr)


@dataclass
class TrackedSection:
    id: int
    term_code: int
    course_code: str
    section_id: str
    course_name: str | None
    registered_seats: int | None
    total_seats: int | None
    is_cancelled: bool | None
    is_open: bool | None
    has_d_clearance: bool | None
    last_checked: str | None
    instructors: list[str]
    schedule_text: str = ""


@dataclass(frozen=True)
class MissingSection:
    """A watched section USC's schedule no longer lists."""

    section_ref: int
    missing_since: str
    alerted_at: str | None


@dataclass
class WatchView:
    """A user's watch joined with the shared section state."""

    id: int
    user_id: int
    paused: bool
    priority: bool
    alert_on_d_clearance_removal: bool
    created_at: str
    last_notified_open: str | None
    section_ref: int
    term_code: int
    course_code: str
    section_id: str
    course_name: str | None
    registered_seats: int | None
    total_seats: int | None
    is_cancelled: bool | None
    is_open: bool | None
    has_d_clearance: bool | None
    last_checked: str | None
    instructors: list[str]
    schedule_text: str = ""
    custom_subject: str | None = None
    custom_body: str | None = None
    course_custom_subject: str = ""
    course_custom_body: str = ""
    # USC's schedule stopped listing it (confirmed), so its counts are old.
    unlisted: bool = False

    @property
    def resolved_custom_subject(self) -> str:
        return resolve_alert_copy(self.custom_subject, self.course_custom_subject)

    @property
    def resolved_custom_body(self) -> str:
        return resolve_alert_copy(self.custom_body, self.course_custom_body)

    @property
    def has_section_subject_override(self) -> bool:
        return self.custom_subject is not None

@dataclass(frozen=True)
class WatchBatchSelection:
    """One concrete published section requested for an atomic watch batch."""

    term_code: int
    course_code: str
    section_id: str
    snapshot: SectionInfo | None = None


@dataclass(frozen=True)
class _PreparedWatchBatchSelection:
    term_code: int
    course_code: str
    section_id: str
    has_snapshot: bool
    course_name: str | None = None
    registered_seats: int | None = None
    total_seats: int | None = None
    is_cancelled: bool | None = None
    is_open: bool | None = None
    has_d_clearance: bool | None = None
    instructors: tuple[str, ...] = ()
    schedule_text: str = ""


@dataclass(frozen=True)
class WatchBatchResult:
    """Outcome for the unique selections in an atomic watch batch.

    ``watch_ids`` follows the first-seen order of the de-duplicated input.
    The two subsets make idempotent re-submissions visible to web routes
    without requiring another database query.
    """

    watch_ids: tuple[int, ...]
    added_watch_ids: tuple[int, ...]
    existing_watch_ids: tuple[int, ...]

    @property
    def added_count(self) -> int:
        return len(self.added_watch_ids)

    @property
    def existing_count(self) -> int:
        return len(self.existing_watch_ids)

    @property
    def total_count(self) -> int:
        return len(self.watch_ids)


class WatchCapacityExceeded(ValueError):
    """Raised before writes when an atomic batch would exceed its cap."""

    def __init__(self, current_count: int, requested_new: int, max_total: int):
        self.current_count = current_count
        self.requested_new = requested_new
        self.max_total = max_total
        super().__init__(
            "Section watch limit exceeded: "
            f"{current_count} existing + {requested_new} new > {max_total}."
        )


@dataclass
class Watcher:
    """Notification target for a tracked section."""

    watch_id: int
    user_id: int
    username: str
    paused: bool
    priority: bool
    last_notified_open: str | None
    ntfy_topic: str
    alert_email: str
    email_verified: bool
    reminder_interval_seconds: int
    user_disabled: bool
    alert_on_d_clearance_removal: bool = False
    d_clearance_alert_pending: bool = False
    custom_subject: str = ""
    custom_body: str = ""
    cancel_alert_pending: bool = False


@dataclass
class CourseWatch:
    """A user's request to hear about sections added to a course."""

    id: int
    user_id: int
    term_code: int
    course_code: str
    course_name: str | None
    paused: bool
    created_at: str
    last_notified_at: str | None
    known_sections: int
    baselined: bool


@dataclass
class CourseWatcher:
    """Notification target for a course watch, plus its undelivered sections.

    Shares the channel fields with :class:`Watcher` so ``AlertDelivery``
    can route it the same way.
    """

    course_watch_id: int
    user_id: int
    username: str
    paused: bool
    user_disabled: bool
    ntfy_topic: str
    alert_email: str
    email_verified: bool
    pending_section_ids: list[str]
    priority: bool = False


@dataclass
class Event:
    id: int
    created_at: str
    level: str
    category: str
    user_id: int | None
    username: str | None
    message: str


class Storage:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Idle connections, already configured, reused by ``_connect``.
        # Opening a fresh one per call cost more than most of the queries
        # (four PRAGMAs each), and when the last connection to a WAL database
        # closes SQLite checkpoints and deletes the WAL — with one connection
        # per call that meant a checkpoint and its disk syncs on nearly every
        # call. A pooled connection never holds a transaction while idle, so
        # it blocks nothing; the WAL is still checkpointed as it grows.
        self._pool: list[sqlite3.Connection] = []
        self._pool_lock = threading.Lock()
        # One connection of its own notices when anyone else commits (see
        # ``data_version``) and writes the poller's own bookkeeping.
        self._watch_pool: list[sqlite3.Connection] = []
        self._watch_lock = threading.Lock()
        self._watch_finalizer = weakref.finalize(
            self, Storage._close_all, self._watch_pool, self._watch_lock
        )
        # section_ref → last time USC confirmed it, newer than the database.
        self._checked: dict[int, str] = {}
        self._checked_unsaved: set[int] = set()
        self._checked_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._settings_cache: dict[str, str] | None = None
        self._settings_read_at = 0.0
        self._settings_writes = 0
        self._pool_finalizer = weakref.finalize(
            self, Storage._close_all, self._pool, self._pool_lock
        )
        self._init_db()

    @staticmethod
    def _close_all(
        pool: list[sqlite3.Connection], lock: threading.Lock
    ) -> None:
        with lock:
            conns, pool[:] = list(pool), []
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Close idle connections (tests and tools; the app never needs to)."""
        self._pool_finalizer()
        self._watch_finalizer()

    def _open_connection(self) -> sqlite3.Connection:
        # check_same_thread=False: a pooled connection may be used by another
        # thread later, but only ever by one thread at a time.
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        # Cap page cache (~512 KiB) for e2-micro MemoryMax; semantics unchanged.
        conn.execute("PRAGMA cache_size = -512")
        # WAL + NORMAL never corrupts the database; a power cut can lose only
        # the last moments of writes. FULL would sync the disk on every
        # commit, which on a small VM's network disk costs far more.
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection for one unit of work, committed when the block ends.

        Each block gets its own connection (nested blocks too), exactly as if
        it had been opened fresh. Only one that finished cleanly goes back to
        the pool; after an error it is closed, discarding uncommitted work.
        """
        with self._pool_lock:
            conn = self._pool.pop() if self._pool else None
        if conn is None:
            conn = self._open_connection()
        reusable = False
        try:
            yield conn
            conn.commit()
            reusable = not conn.in_transaction
        finally:
            if reusable:
                with self._pool_lock:
                    if len(self._pool) < POOL_MAX_IDLE:
                        self._pool.append(conn)
                        conn = None
            if conn is not None:
                conn.close()

    @contextmanager
    def _watch_connection(self) -> Iterator[sqlite3.Connection]:
        with self._watch_lock:
            if not self._watch_pool:
                self._watch_pool.append(self._open_connection())
            conn = self._watch_pool[0]
            try:
                yield conn
                conn.commit()
            except BaseException:
                # Start over with a new connection rather than reuse a bad one.
                self._watch_pool.clear()
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                raise

    def back_up(self, keep: int = 3) -> str | None:
        """Copy the live database to ``backups/``, one file a day. Returns what
        went wrong, or None. A copy that fails its check replaces nothing."""
        folder = self.db_path.parent / "backups"
        draft = folder / "draft.db"
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
            draft.unlink(missing_ok=True)
            draft.touch(mode=0o600)
            source, copy = self._open_connection(), sqlite3.connect(draft)
            try:
                source.backup(copy)
                verdict = str(copy.execute("PRAGMA quick_check").fetchone()[0])
            finally:
                source.close()
                copy.close()
            if verdict != "ok":
                return f"The database is damaged ({verdict[:120]})."
            draft.replace(folder / f"alarm-{utc_now()[:10]}.db")
            for old in sorted(folder.glob("alarm-*.db"))[:-keep]:
                old.unlink()
        except (OSError, sqlite3.Error) as exc:
            return f"{type(exc).__name__}: {exc}."
        return None

    def data_version(self) -> int:
        """A number that changes whenever anything in the database does.

        Covers every thread and other processes, but not writes made with
        ``save_poll_progress``, and not updates that changed nothing.
        """
        with self._watch_connection() as conn:
            return int(conn.execute("PRAGMA data_version").fetchone()[0])

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            migrated_legacy = self._drop_legacy_tables(conn)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    is_root_admin INTEGER NOT NULL DEFAULT 0,
                    is_disabled INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'approved',
                    ntfy_topic TEXT NOT NULL DEFAULT '',
                    reminder_interval_seconds INTEGER NOT NULL DEFAULT 900,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT,
                    disable_plan INTEGER NOT NULL DEFAULT 0,
                    disable_explore INTEGER NOT NULL DEFAULT 0,
                    disable_schedule INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS tracked_sections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    term_code INTEGER NOT NULL,
                    course_code TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    course_name TEXT,
                    registered_seats INTEGER,
                    total_seats INTEGER,
                    is_cancelled INTEGER,
                    is_open INTEGER,
                    has_d_clearance INTEGER,
                    last_checked TEXT,
                    instructors_json TEXT NOT NULL DEFAULT '[]',
                    schedule_text TEXT NOT NULL DEFAULT '',
                    UNIQUE(term_code, course_code, section_id)
                );

                CREATE TABLE IF NOT EXISTS watches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    section_ref INTEGER NOT NULL
                        REFERENCES tracked_sections(id) ON DELETE CASCADE,
                    paused INTEGER NOT NULL DEFAULT 0,
                    priority INTEGER NOT NULL DEFAULT 0,
                    alert_on_d_clearance_removal INTEGER NOT NULL DEFAULT 0,
                    d_clearance_alert_pending INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_notified_open TEXT,
                    UNIQUE(user_id, section_ref)
                );
                CREATE INDEX IF NOT EXISTS idx_watches_section
                    ON watches(section_ref);

                CREATE TABLE IF NOT EXISTS missing_sections (
                    section_ref INTEGER PRIMARY KEY
                        REFERENCES tracked_sections(id) ON DELETE CASCADE,
                    missing_since TEXT NOT NULL,
                    alerted_at TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    user_id INTEGER,
                    username TEXT,
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_created
                    ON events(created_at DESC);

                CREATE TABLE IF NOT EXISTS poll_stats (
                    hour TEXT PRIMARY KEY,
                    polls INTEGER NOT NULL DEFAULT 0,
                    api_calls INTEGER NOT NULL DEFAULT 0,
                    api_errors INTEGER NOT NULL DEFAULT 0,
                    notifications INTEGER NOT NULL DEFAULT 0,
                    total_latency_ms INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL COLLATE NOCASE,
                    token_hash TEXT NOT NULL UNIQUE,
                    invited_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT
                );

                CREATE TABLE IF NOT EXISTS stars_reports (
                    user_id INTEGER PRIMARY KEY
                        REFERENCES users(id) ON DELETE CASCADE,
                    uploaded_at TEXT NOT NULL,
                    filename TEXT,
                    catalog_year TEXT,
                    summary_json TEXT NOT NULL,
                    data_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS catalogue_programs (
                    catoid INTEGER NOT NULL,
                    poid INTEGER NOT NULL,
                    title TEXT,
                    fetched_at TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    PRIMARY KEY (catoid, poid)
                );

                CREATE TABLE IF NOT EXISTS catalogue_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    checked_at TEXT NOT NULL,
                    current_catoid INTEGER,
                    current_label TEXT,
                    data_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stars_drafts (
                    user_id INTEGER PRIMARY KEY
                        REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    filename TEXT,
                    source TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    original_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS course_offerings (
                    course_code TEXT NOT NULL,
                    term_code INTEGER NOT NULL,
                    season TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    offered INTEGER NOT NULL,
                    section_count INTEGER NOT NULL DEFAULT 0,
                    instructors_json TEXT NOT NULL DEFAULT '[]',
                    schedule_json TEXT NOT NULL DEFAULT '[]',
                    has_d_clearance INTEGER NOT NULL DEFAULT 0,
                    units TEXT,
                    source_url TEXT,
                    captured_at TEXT NOT NULL,
                    import_complete INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (course_code, term_code)
                );
                CREATE INDEX IF NOT EXISTS idx_course_offerings_term
                    ON course_offerings(term_code, course_code);

                CREATE TABLE IF NOT EXISTS plan_profiles (
                    user_id INTEGER PRIMARY KEY
                        REFERENCES users(id) ON DELETE CASCADE,
                    target_term INTEGER,
                    priority TEXT NOT NULL DEFAULT 'balanced',
                    max_units INTEGER NOT NULL DEFAULT 16,
                    min_units INTEGER NOT NULL DEFAULT 12,
                    summer_preference TEXT NOT NULL DEFAULT 'maybe',
                    preferences_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plan_scenarios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL
                        REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    confidence_summary TEXT,
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    data_versions_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    stale_at TEXT,
                    selected_scenario_key TEXT NOT NULL DEFAULT 'recommended'
                );
                CREATE INDEX IF NOT EXISTS idx_plan_scenarios_user_created
                    ON plan_scenarios(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_plan_scenarios_input
                    ON plan_scenarios(user_id, input_hash, status);

                CREATE TABLE IF NOT EXISTS planner_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL
                        REFERENCES users(id) ON DELETE CASCADE,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    result_scenario_id INTEGER
                        REFERENCES plan_scenarios(id) ON DELETE SET NULL,
                    error_summary TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_planner_jobs_status
                    ON planner_jobs(status, requested_at);

                CREATE TABLE IF NOT EXISTS rmp_cache (
                    cache_key TEXT PRIMARY KEY,
                    query_name TEXT NOT NULL,
                    school_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rmp_cache_expires
                    ON rmp_cache(expires_at);

                CREATE TABLE IF NOT EXISTS course_catalog (
                    catoid INTEGER NOT NULL CHECK (catoid > 0),
                    course_code TEXT NOT NULL,
                    catalogue_label TEXT NOT NULL,
                    title TEXT,
                    units REAL
                        CHECK (units IS NULL OR (units > 0 AND units <= 24)),
                    raw_prerequisite_text TEXT,
                    prerequisites_json TEXT NOT NULL DEFAULT '[]',
                    verified INTEGER NOT NULL DEFAULT 0
                        CHECK (verified IN (0, 1)),
                    needs_review INTEGER NOT NULL DEFAULT 1
                        CHECK (needs_review IN (0, 1)),
                    issue TEXT,
                    terms_offered TEXT,
                    source_url TEXT NOT NULL,
                    source_label TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    verified_at TEXT,
                    imported_at TEXT NOT NULL,
                    CHECK (verified = 0 OR (needs_review = 0 AND issue IS NULL)),
                    PRIMARY KEY (catoid, course_code)
                );
                CREATE INDEX IF NOT EXISTS idx_course_catalog_catoid
                    ON course_catalog(catoid);
                """
            )
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            applied = conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, '1')",
                (VISIBILITY_MARKER,),
            ).rowcount
            if applied:
                conn.executemany(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    DEFAULT_VISIBILITY.items(),
                )
            self._migrate_schema(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            if migrated_legacy:
                self._insert_event(
                    conn,
                    "info",
                    "system",
                    "Database migrated to multi-user schema; "
                    "legacy single-user tables removed.",
                )

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "alert_email" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN alert_email TEXT NOT NULL DEFAULT ''"
            )
        if "email_verified" not in columns:
            conn.executescript(
                """
                ALTER TABLE users ADD COLUMN email_verified
                    INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE users ADD COLUMN email_otp_hash TEXT;
                ALTER TABLE users ADD COLUMN email_otp_expires_at TEXT;
                ALTER TABLE users ADD COLUMN email_otp_attempts
                    INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE users ADD COLUMN email_otp_sent_at TEXT;
                """
            )
            # Grandfather addresses configured before verification existed so
            # existing users keep receiving email alerts.
            conn.execute(
                "UPDATE users SET email_verified = 1 WHERE alert_email != ''"
            )
        if "approval_status" not in columns:
            conn.execute(
                """
                ALTER TABLE users ADD COLUMN approval_status
                    TEXT NOT NULL DEFAULT 'approved'
                """
            )
            # Existing accounts were created before approval existed.
            conn.execute(
                "UPDATE users SET approval_status = 'approved'"
            )
        if "permission_level" not in columns:
            conn.executescript(
                f"""
                ALTER TABLE users ADD COLUMN permission_level
                    TEXT NOT NULL DEFAULT '{PERMISSION_BASIC}';
                ALTER TABLE users ADD COLUMN course_limit
                    INTEGER NOT NULL DEFAULT {DEFAULT_COURSE_LIMIT};
                """
            )
        if "is_root_admin" not in columns:
            conn.execute(
                """
                ALTER TABLE users ADD COLUMN is_root_admin
                    INTEGER NOT NULL DEFAULT 0
                """
            )
        if "disable_plan" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN disable_plan INTEGER NOT NULL DEFAULT 0"
            )
        if "disable_explore" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN disable_explore INTEGER NOT NULL DEFAULT 0"
            )
        if "disable_schedule" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN disable_schedule INTEGER NOT NULL DEFAULT 0"
            )
            # The original first account (lowest id) becomes permanent root
            # if it is an admin; otherwise the oldest admin is promoted.
            row = conn.execute(
                """
                SELECT id FROM users
                WHERE is_admin = 1
                ORDER BY id ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id FROM users ORDER BY id ASC LIMIT 1"
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE users SET is_admin = 1, is_root_admin = 1 "
                        "WHERE id = ?",
                        (int(row["id"]),),
                    )
            else:
                conn.execute(
                    "UPDATE users SET is_root_admin = 1 WHERE id = ?",
                    (int(row["id"]),),
                )
        # Expanded accounts should sit on the expanded ceiling when still
        # carrying the basic default (or an illegal unlimited flag).
        conn.execute(
            f"""
            UPDATE users
            SET course_limit = {EXPANDED_SECTION_LIMIT}
            WHERE is_admin = 0
              AND permission_level = '{PERMISSION_EXPANDED}'
              AND (course_limit = {BASIC_SECTION_LIMIT}
                   OR course_limit = {SECTION_LIMIT_UNLIMITED}
                   OR course_limit > {EXPANDED_SECTION_LIMIT})
            """
        )
        watch_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(watches)")
        }
        if "priority" not in watch_columns:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN priority "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "alert_on_d_clearance_removal" not in watch_columns:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN alert_on_d_clearance_removal "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "d_clearance_alert_pending" not in watch_columns:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN d_clearance_alert_pending "
                "INTEGER NOT NULL DEFAULT 0"
            )
        tracked_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(tracked_sections)")
        }
        if "has_d_clearance" not in tracked_columns:
            conn.execute(
                "ALTER TABLE tracked_sections ADD COLUMN has_d_clearance INTEGER"
            )
        if "instructors_json" not in tracked_columns:
            conn.execute(
                "ALTER TABLE tracked_sections ADD COLUMN instructors_json "
                "TEXT NOT NULL DEFAULT '[]'"
            )
        if "schedule_text" not in tracked_columns:
            conn.execute(
                "ALTER TABLE tracked_sections ADD COLUMN schedule_text "
                "TEXT NOT NULL DEFAULT ''"
            )
        scenario_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(plan_scenarios)")
        }
        if "selected_scenario_key" not in scenario_columns:
            conn.execute(
                "ALTER TABLE plan_scenarios ADD COLUMN selected_scenario_key "
                "TEXT NOT NULL DEFAULT 'recommended'"
            )
        # v18: manual instructor preferences were retired (RMP names and
        # ratings are shown instead); their table and saved rows go.
        conn.execute("DROP TABLE IF EXISTS instructor_preferences")
        catalog_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(course_catalog)")
        }
        if catalog_columns and "terms_offered" not in catalog_columns:
            conn.execute(
                "ALTER TABLE course_catalog ADD COLUMN terms_offered TEXT"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rmp_cache (
                cache_key TEXT PRIMARY KEY,
                query_name TEXT NOT NULL,
                school_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_rmp_cache_expires
                ON rmp_cache(expires_at)
            """
        )
        if "custom_subject" not in watch_columns:
            conn.execute("ALTER TABLE watches ADD COLUMN custom_subject TEXT")
        if "custom_body" not in watch_columns:
            conn.execute("ALTER TABLE watches ADD COLUMN custom_body TEXT")
        # v17: a cancellation alert that failed to send is retried until it
        # goes out (or expires) instead of being lost with the transition.
        if "cancel_alert_pending_at" not in watch_columns:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN cancel_alert_pending_at TEXT"
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watch_alert_copy (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                term_code INTEGER NOT NULL,
                course_code TEXT NOT NULL,
                custom_subject TEXT NOT NULL DEFAULT '',
                custom_body TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, term_code, course_code)
            )
            """
        )
        # v16: course-level "new section" alerts. course_known_sections is
        # shared per course; a course_baselines row means its first snapshot
        # has been recorded, so anything after it is genuinely new.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS course_watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                term_code INTEGER NOT NULL,
                course_code TEXT NOT NULL,
                course_name TEXT,
                paused INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_notified_at TEXT,
                UNIQUE(user_id, term_code, course_code)
            );
            CREATE INDEX IF NOT EXISTS idx_course_watches_course
                ON course_watches(term_code, course_code);

            CREATE TABLE IF NOT EXISTS course_baselines (
                term_code INTEGER NOT NULL,
                course_code TEXT NOT NULL,
                baselined_at TEXT NOT NULL,
                PRIMARY KEY (term_code, course_code)
            );

            CREATE TABLE IF NOT EXISTS course_known_sections (
                term_code INTEGER NOT NULL,
                course_code TEXT NOT NULL,
                section_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (term_code, course_code, section_id)
            );

            CREATE TABLE IF NOT EXISTS course_watch_pending (
                course_watch_id INTEGER NOT NULL
                    REFERENCES course_watches(id) ON DELETE CASCADE,
                section_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (course_watch_id, section_id)
            );

            -- v17: USC "no such course" answers for a watched course that
            -- has no starting list yet. Kept on disk so a restart does not
            -- forget them.
            CREATE TABLE IF NOT EXISTS course_absence (
                term_code INTEGER NOT NULL,
                course_code TEXT NOT NULL,
                checks INTEGER NOT NULL DEFAULT 0,
                first_absent_at TEXT NOT NULL,
                last_absent_at TEXT NOT NULL,
                PRIMARY KEY (term_code, course_code)
            );
            """
        )

    @staticmethod
    def _drop_legacy_tables(conn: sqlite3.Connection) -> bool:
        """Remove the pre-multi-user watches/section_state tables if present."""
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='watches'"
        ).fetchone()
        if row is None:
            return False
        columns = {r[1] for r in conn.execute("PRAGMA table_info(watches)")}
        if "user_id" in columns:
            return False
        conn.execute("DROP TABLE IF EXISTS section_state")
        conn.execute("DROP TABLE watches")
        return True

    # ------------------------------------------------------------- settings

    def _cached_settings(self) -> dict[str, str]:
        """Every setting, from memory when fresh. Callers must not change it."""
        now = time.monotonic()
        with self._settings_lock:
            cached, writes = self._settings_cache, self._settings_writes
            if (
                cached is not None
                and now - self._settings_read_at < SETTINGS_CACHE_SECONDS
            ):
                return cached
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        fresh = {str(row["key"]): str(row["value"]) for row in rows}
        with self._settings_lock:
            # A write that landed while we were reading wins.
            if writes == self._settings_writes:
                self._settings_cache, self._settings_read_at = fresh, now
        return fresh

    def _settings_changed(self) -> None:
        with self._settings_lock:
            self._settings_cache = None
            self._settings_writes += 1

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        return self._cached_settings().get(key, default)

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
        self._settings_changed()

    def get_settings(self) -> dict[str, str]:
        return dict(self._cached_settings())

    def _smtp_password_path(self) -> Path:
        return self.db_path.parent / SMTP_PASSWORD_FILE

    def smtp_password_is_set(self) -> bool:
        path = self._smtp_password_path()
        return path.exists() and bool(path.read_text().strip())

    def get_smtp_public_config(self) -> SmtpPublicConfig:
        port_raw = self.get_setting("smtp_port", "587") or "587"
        try:
            port = max(1, min(65535, int(port_raw)))
        except ValueError:
            port = 587
        return SmtpPublicConfig(
            host=self.get_setting("smtp_host", "") or "",
            port=port,
            user=self.get_setting("smtp_user", "") or "",
            from_addr=self.get_setting("smtp_from", "") or "",
            password_set=self.smtp_password_is_set(),
        )

    def get_smtp_config(self) -> SmtpConfig:
        public = self.get_smtp_public_config()
        password = ""
        path = self._smtp_password_path()
        if path.exists():
            # App passwords are pasted with spaces (often non-breaking ones
            # from Google's UI); SMTP auth needs them removed.
            password = "".join(path.read_text().split())
        return SmtpConfig(
            host=public.host,
            port=public.port,
            user=public.user,
            password=password,
            from_addr=public.from_addr,
        )

    def smtp_configured(self) -> bool:
        return self.get_smtp_config().configured

    def set_smtp_config(
        self,
        *,
        host: str,
        port: int,
        user: str,
        from_addr: str,
        password: str | None = None,
    ) -> None:
        with self._connect() as conn:
            for key, value in {
                "smtp_host": host,
                "smtp_port": str(port),
                "smtp_user": user,
                "smtp_from": from_addr,
            }.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
        self._settings_changed()
        if password:
            path = self._smtp_password_path()
            path.write_text("".join(password.split()))
            path.chmod(0o600)

    # ---------------------------------------------------------------- users

    def approval_required(self) -> bool:
        return self.get_setting("approval_required", "0") == "1"

    def set_approval_required(self, required: bool) -> None:
        self.set_setting("approval_required", "1" if required else "0")

    def create_user(
        self,
        username: str,
        password: str,
        *,
        email: str = "",
        is_admin: bool = False,
        is_root_admin: bool = False,
        approval_status: str | None = None,
    ) -> User:
        created_at = utc_now()
        password_hash = generate_password_hash(password)
        if approval_status is None:
            if is_admin or not self.approval_required():
                approval_status = APPROVAL_APPROVED
            else:
                approval_status = APPROVAL_PENDING
        if approval_status not in APPROVAL_STATUSES:
            raise ValueError(f"invalid approval_status: {approval_status}")
        # Root admin implies admin; only one root may exist.
        if is_root_admin:
            is_admin = True
        with self._connect() as conn:
            if is_root_admin:
                conn.execute("UPDATE users SET is_root_admin = 0")
            cursor = conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, is_admin, is_root_admin,
                     alert_email, approval_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (username, password_hash, int(is_admin), int(is_root_admin),
                 email.strip(), approval_status, created_at),
            )
            user_id = int(cursor.lastrowid)
        return User(
            id=user_id,
            username=username,
            is_admin=is_admin,
            is_disabled=False,
            approval_status=approval_status,
            ntfy_topic="",
            alert_email=email.strip(),
            email_verified=False,
            reminder_interval_seconds=900,
            created_at=created_at,
            last_login_at=None,
            is_root_admin=is_root_admin,
        )

    def verify_credentials(self, username: str, password: str) -> User | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
        if row is None:
            return None
        if not check_password_hash(str(row["password_hash"]), password):
            return None
        return self._row_to_user(row)

    def get_user(self, user_id: int) -> User | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> User | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
        return self._row_to_user(row) if row else None

    def get_root_admin(self) -> User | None:
        """Return the permanent Root Admin account, if any."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM users
                WHERE is_root_admin = 1
                ORDER BY id ASC
                LIMIT 1
                """
            ).fetchone()
        return self._row_to_user(row) if row else None

    def reset_root_admin_password(self, password: str) -> User:
        """Set a new password for the Root Admin (SSH recovery path).

        Also re-enables the account if it was somehow disabled, and ensures
        is_admin stays set. Raises LookupError if no Root Admin exists.
        """
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        root = self.get_root_admin()
        if root is None:
            raise LookupError("No Root Admin account found.")
        self.set_user_password(root.id, password)
        if root.is_disabled:
            # Bypass the normal disable guard by writing directly — recovery
            # must always be able to unlock Root Admin from the server.
            with self._connect() as conn:
                conn.execute(
                    "UPDATE users SET is_disabled = 0 WHERE id = ?",
                    (root.id,),
                )
        if not root.is_admin:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE users SET is_admin = 1 WHERE id = ?",
                    (root.id,),
                )
        refreshed = self.get_user(root.id)
        assert refreshed is not None
        return refreshed

    def count_users(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def list_users(self) -> list[User]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.*, COUNT(w.id) AS watch_count
                FROM users u
                LEFT JOIN watches w ON w.user_id = u.id
                GROUP BY u.id
                ORDER BY u.created_at
                """
            ).fetchall()
        return [self._row_to_user(row) for row in rows]

    def list_users_awaiting_approval(self) -> list[User]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.*, COUNT(w.id) AS watch_count
                FROM users u
                LEFT JOIN watches w ON w.user_id = u.id
                WHERE u.approval_status IN (?, ?)
                GROUP BY u.id
                ORDER BY u.created_at
                """,
                (APPROVAL_PENDING, APPROVAL_INFO_REQUESTED),
            ).fetchall()
        return [self._row_to_user(row) for row in rows]

    def set_user_approval_status(self, user_id: int, status: str) -> None:
        if status not in APPROVAL_STATUSES:
            raise ValueError(f"invalid approval_status: {status}")
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET approval_status = ? WHERE id = ?",
                (status, user_id),
            )

    def touch_last_login(self, user_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?",
                (utc_now(), user_id),
            )

    def set_user_password(self, user_id: int, password: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (generate_password_hash(password), user_id),
            )

    def set_user_admin(self, user_id: int, is_admin: bool) -> None:
        user = self.get_user(user_id)
        if user is not None and user.is_root_admin and not is_admin:
            raise ValueError("Cannot revoke Root Admin status.")
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (int(is_admin), user_id),
            )

    def set_user_disabled(self, user_id: int, is_disabled: bool) -> None:
        user = self.get_user(user_id)
        if user is not None and user.is_root_admin and is_disabled:
            raise ValueError("Cannot disable the Root Admin account.")
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_disabled = ? WHERE id = ?",
                (int(is_disabled), user_id),
            )

    def set_user_course_limit(self, user_id: int, limit: int) -> None:
        """Set the user's section watch limit (stored as course_limit).
        Pass SECTION_LIMIT_UNLIMITED (0) for no cap. Expanded non-admin
        accounts are clamped to EXPANDED_SECTION_LIMIT and cannot be
        unlimited."""
        if limit == SECTION_LIMIT_UNLIMITED:
            user = self.get_user(user_id)
            if user is not None and not user.is_admin:
                if user.permission_level == PERMISSION_EXPANDED:
                    # Expanded accounts cannot be unlimited.
                    limit = EXPANDED_SECTION_LIMIT
                # Basic accounts may be set unlimited by an admin.
            else:
                limit = SECTION_LIMIT_UNLIMITED
        else:
            limit = max(1, min(MAX_SECTION_LIMIT, limit))
            user = self.get_user(user_id)
            if (
                user is not None
                and not user.is_admin
                and user.permission_level == PERMISSION_EXPANDED
            ):
                limit = min(limit, EXPANDED_SECTION_LIMIT)
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET course_limit = ? WHERE id = ?",
                (limit, user_id),
            )

    def set_user_section_limit(self, user_id: int, limit: int) -> None:
        self.set_user_course_limit(user_id, limit)

    def set_user_permission_level(self, user_id: int, level: str) -> None:
        if level not in PERMISSION_LEVELS:
            raise ValueError(f"Unknown permission level: {level}")
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET permission_level = ? WHERE id = ?",
                (level, user_id),
            )
        user = self.get_user(user_id)
        if user is None or user.is_admin:
            return
        if level == PERMISSION_EXPANDED:
            # Expanding grants the expanded ceiling unless a custom limit
            # already sits between basic+1 and the expanded max.
            if (
                user.course_limit == SECTION_LIMIT_UNLIMITED
                or user.course_limit <= BASIC_SECTION_LIMIT
                or user.course_limit > EXPANDED_SECTION_LIMIT
            ):
                self.set_user_section_limit(user_id, EXPANDED_SECTION_LIMIT)
        elif level == PERMISSION_BASIC:
            # Demoting from expanded: drop back to the basic default when
            # they were on the expanded ceiling (or above / unlimited).
            if (
                user.course_limit == SECTION_LIMIT_UNLIMITED
                or user.course_limit >= EXPANDED_SECTION_LIMIT
            ):
                self.set_user_section_limit(user_id, BASIC_SECTION_LIMIT)

    def count_watched_sections(self, user_id: int) -> int:
        """Number of section watches this user has."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM watches WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return int(row[0])

    def update_user_notify_settings(
        self,
        user_id: int,
        *,
        ntfy_topic: str,
        alert_email: str,
        reminder_interval_seconds: int,
    ) -> bool:
        """Update notification prefs. Changing the email address resets its
        verified status. Returns True when the email changed."""
        alert_email = alert_email.strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT alert_email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            email_changed = row is not None and (
                str(row["alert_email"]).lower() != alert_email.lower()
            )
            conn.execute(
                """
                UPDATE users SET ntfy_topic = ?, alert_email = ?,
                    reminder_interval_seconds = ?
                WHERE id = ?
                """,
                (ntfy_topic, alert_email, reminder_interval_seconds, user_id),
            )
            if email_changed:
                conn.execute(
                    """
                    UPDATE users SET email_verified = 0, email_otp_hash = NULL,
                        email_otp_expires_at = NULL, email_otp_attempts = 0,
                        email_otp_sent_at = NULL
                    WHERE id = ?
                    """,
                    (user_id,),
                )
        return email_changed

    def set_user_alert_email(self, user_id: int, alert_email: str) -> bool:
        """Set the alert email address. Changing it resets the verified
        status. Returns True when the address changed."""
        alert_email = alert_email.strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT alert_email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return False
            changed = str(row["alert_email"]).lower() != alert_email.lower()
            conn.execute(
                "UPDATE users SET alert_email = ? WHERE id = ?",
                (alert_email, user_id),
            )
            if changed:
                conn.execute(
                    """
                    UPDATE users SET email_verified = 0, email_otp_hash = NULL,
                        email_otp_expires_at = NULL, email_otp_attempts = 0,
                        email_otp_sent_at = NULL
                    WHERE id = ?
                    """,
                    (user_id,),
                )
        return changed

    def set_user_ntfy_topic(self, user_id: int, ntfy_topic: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET ntfy_topic = ? WHERE id = ?",
                (ntfy_topic.strip(), user_id),
            )

    def mark_email_verified(self, user_id: int) -> None:
        """Mark an address verified without an OTP (e.g. invite signup)."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users SET email_verified = 1, email_otp_hash = NULL,
                    email_otp_expires_at = NULL, email_otp_attempts = 0,
                    email_otp_sent_at = NULL
                WHERE id = ?
                """,
                (user_id,),
            )

    def set_user_reminder_interval(self, user_id: int, seconds: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET reminder_interval_seconds = ? WHERE id = ?",
                (seconds, user_id),
            )

    # ------------------------------------------------- email verification

    @staticmethod
    def _hash_otp(code: str) -> str:
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    def issue_email_otp(self, user_id: int) -> str | None:
        """Create a fresh one-time code for the user's email address.

        Returns the plaintext code (for sending), or None when the resend
        cooldown hasn't elapsed yet.
        """
        now = datetime.now(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT email_otp_sent_at FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return None
            sent_at = row["email_otp_sent_at"]
            if sent_at:
                try:
                    last = datetime.fromisoformat(str(sent_at))
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    if (now - last).total_seconds() < OTP_RESEND_COOLDOWN_SECONDS:
                        return None
                except ValueError:
                    pass
            code = "".join(secrets.choice("0123456789") for _ in range(OTP_LENGTH))
            expires = (now + timedelta(seconds=OTP_TTL_SECONDS)).isoformat()
            conn.execute(
                """
                UPDATE users SET email_otp_hash = ?, email_otp_expires_at = ?,
                    email_otp_attempts = 0, email_otp_sent_at = ?
                WHERE id = ?
                """,
                (self._hash_otp(code), expires, now.isoformat(), user_id),
            )
        return code

    def email_otp_pending(self, user_id: int) -> bool:
        """True when a still-valid, not-locked code is outstanding."""
        now = datetime.now(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT email_otp_hash, email_otp_expires_at, email_otp_attempts
                FROM users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None or not row["email_otp_hash"]:
            return False
        if int(row["email_otp_attempts"]) >= OTP_MAX_ATTEMPTS:
            return False
        try:
            expires = datetime.fromisoformat(str(row["email_otp_expires_at"]))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return False
        return now <= expires

    def verify_email_otp(self, user_id: int, code: str) -> str:
        """Check a submitted code. Returns one of:
        "ok", "invalid", "expired", "locked", or "none" (no code pending)."""
        code = code.strip()
        now = datetime.now(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT email_otp_hash, email_otp_expires_at, email_otp_attempts
                FROM users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
            if row is None or not row["email_otp_hash"]:
                return "none"
            if int(row["email_otp_attempts"]) >= OTP_MAX_ATTEMPTS:
                return "locked"
            try:
                expires = datetime.fromisoformat(str(row["email_otp_expires_at"]))
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                return "expired"
            if now > expires:
                return "expired"
            if not secrets.compare_digest(
                self._hash_otp(code), str(row["email_otp_hash"])
            ):
                conn.execute(
                    """
                    UPDATE users SET email_otp_attempts = email_otp_attempts + 1
                    WHERE id = ?
                    """,
                    (user_id,),
                )
                attempts = int(row["email_otp_attempts"]) + 1
                return "locked" if attempts >= OTP_MAX_ATTEMPTS else "invalid"
            conn.execute(
                """
                UPDATE users SET email_verified = 1, email_otp_hash = NULL,
                    email_otp_expires_at = NULL, email_otp_attempts = 0,
                    email_otp_sent_at = NULL
                WHERE id = ?
                """,
                (user_id,),
            )
        return "ok"

    # -------------------------------------------------------------- invites

    def create_invite(self, email: str, invited_by: str) -> str:
        """Create a single-use invite for an email address, replacing any
        unused invite already outstanding for it. Returns the plaintext
        token (for the emailed link)."""
        email = email.strip()
        token = secrets.token_urlsafe(24)
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(days=INVITE_TTL_DAYS)).isoformat()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM invites WHERE email = ? AND used_at IS NULL",
                (email,),
            )
            conn.execute(
                """
                INSERT INTO invites
                    (email, token_hash, invited_by, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (email, self._hash_otp(token), invited_by,
                 now.isoformat(), expires),
            )
        return token

    def get_invite_by_token(self, token: str) -> Invite | None:
        """Look up an invite by its plaintext token. Returns it whether or
        not it is still valid; callers check is_used / is_expired."""
        if not token:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM invites WHERE token_hash = ?",
                (self._hash_otp(token.strip()),),
            ).fetchone()
        return self._row_to_invite(row) if row else None

    def mark_invite_used(self, invite_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE invites SET used_at = ? WHERE id = ?",
                (utc_now(), invite_id),
            )

    def list_open_invites(self) -> list[Invite]:
        """Unused, unexpired invites, newest first."""
        now = utc_now()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM invites
                WHERE used_at IS NULL AND expires_at > ?
                ORDER BY created_at DESC
                """,
                (now,),
            ).fetchall()
        return [self._row_to_invite(row) for row in rows]

    def revoke_invite(self, invite_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM invites WHERE id = ? AND used_at IS NULL",
                (invite_id,),
            )
            return cursor.rowcount > 0

    def purge_expired_invites(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "DELETE FROM invites WHERE used_at IS NULL AND expires_at <= ?",
                (utc_now(),),
            ).rowcount

    @staticmethod
    def _row_to_invite(row: sqlite3.Row) -> Invite:
        return Invite(
            id=int(row["id"]),
            email=str(row["email"]),
            invited_by=str(row["invited_by"]),
            created_at=str(row["created_at"]),
            expires_at=str(row["expires_at"]),
            used_at=row["used_at"],
        )

    def delete_user(self, user_id: int) -> bool:
        user = self.get_user(user_id)
        if user is not None and user.is_root_admin:
            raise ValueError("Cannot delete the Root Admin account.")
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            deleted = cursor.rowcount > 0
            self._prune_orphan_sections(conn)
            self._prune_orphan_course_data(conn)
        return deleted

    # -------------------------------------------------------------- watches

    @staticmethod
    def _prepare_watch_batch_selections(
        selections: Iterable[WatchBatchSelection],
    ) -> list[_PreparedWatchBatchSelection]:
        """Validate and de-duplicate a batch without touching SQLite."""

        prepared_by_key: dict[
            tuple[int, str, str], _PreparedWatchBatchSelection
        ] = {}
        ordered_keys: list[tuple[int, str, str]] = []

        try:
            iterator = iter(selections)
        except TypeError as exc:
            raise TypeError("selections must be an iterable.") from exc

        for index, selection in enumerate(iterator):
            if index >= MAX_WATCH_BATCH_SELECTIONS:
                raise ValueError(
                    "A watch batch may contain at most "
                    f"{MAX_WATCH_BATCH_SELECTIONS} selections."
                )
            if not isinstance(selection, WatchBatchSelection):
                raise TypeError(
                    "Each selection must be a WatchBatchSelection."
                )
            if (
                isinstance(selection.term_code, bool)
                or not isinstance(selection.term_code, int)
                or selection.term_code <= 0
            ):
                raise ValueError("selection.term_code must be a positive integer.")
            if not isinstance(selection.course_code, str):
                raise ValueError("selection.course_code must be text.")
            course_code = selection.course_code.strip().upper()
            if not course_code or len(course_code) > 64:
                raise ValueError(
                    "selection.course_code must contain 1 to 64 characters."
                )
            if not isinstance(selection.section_id, str):
                raise ValueError("selection.section_id must be text.")
            section_id = selection.section_id.strip()
            if not section_id or len(section_id) > 64:
                raise ValueError(
                    "selection.section_id must contain 1 to 64 characters."
                )

            if selection.snapshot is None:
                prepared = _PreparedWatchBatchSelection(
                    term_code=selection.term_code,
                    course_code=course_code,
                    section_id=section_id,
                    has_snapshot=False,
                )
            else:
                snapshot = selection.snapshot
                try:
                    snapshot_course_code = str(snapshot.course_code).strip().upper()
                    snapshot_section_id = str(snapshot.section_id).strip()
                    course_name = snapshot.course_name
                    registered_seats = snapshot.registered_seats
                    total_seats = snapshot.total_seats
                    is_cancelled = snapshot.is_cancelled
                    is_open = snapshot.is_open
                    has_d_clearance = snapshot.has_d_clearance
                    instructors = _normalize_instructor_list(
                        getattr(snapshot, "instructors", None)
                    )
                    schedule_text = sanitize_schedule_text(
                        getattr(snapshot, "schedule_text", "")
                    )
                except (AttributeError, TypeError, ValueError) as exc:
                    raise ValueError(
                        "selection.snapshot must be a complete SectionInfo."
                    ) from exc
                if snapshot_course_code != course_code:
                    raise ValueError(
                        "selection.snapshot course_code does not match the selection."
                    )
                if snapshot_section_id != section_id:
                    raise ValueError(
                        "selection.snapshot section_id does not match the selection."
                    )
                if course_name is not None and not isinstance(course_name, str):
                    raise ValueError("selection.snapshot course_name must be text.")
                for field_name, value in (
                    ("registered_seats", registered_seats),
                    ("total_seats", total_seats),
                ):
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or value < 0
                    ):
                        raise ValueError(
                            f"selection.snapshot {field_name} must be a "
                            "non-negative integer."
                        )
                if (
                    not isinstance(is_cancelled, bool)
                    or not isinstance(is_open, bool)
                    or not isinstance(has_d_clearance, bool)
                ):
                    raise ValueError(
                        "selection.snapshot cancellation, availability, and "
                        "D-clearance "
                        "values must be booleans."
                    )
                prepared = _PreparedWatchBatchSelection(
                    term_code=selection.term_code,
                    course_code=course_code,
                    section_id=section_id,
                    has_snapshot=True,
                    course_name=course_name,
                    registered_seats=registered_seats,
                    total_seats=total_seats,
                    is_cancelled=is_cancelled,
                    is_open=is_open,
                    has_d_clearance=has_d_clearance,
                    instructors=instructors,
                    schedule_text=schedule_text,
                )

            key = (prepared.term_code, prepared.course_code, prepared.section_id)
            previous = prepared_by_key.get(key)
            if previous is None:
                prepared_by_key[key] = prepared
                ordered_keys.append(key)
            elif not previous.has_snapshot and prepared.has_snapshot:
                prepared_by_key[key] = prepared
            elif (
                previous.has_snapshot
                and prepared.has_snapshot
                and previous != prepared
            ):
                raise ValueError(
                    "Duplicate watch selections contain conflicting snapshots."
                )

        return [prepared_by_key[key] for key in ordered_keys]

    def add_watches_batch(
        self,
        user_id: int,
        selections: Iterable[WatchBatchSelection],
        *,
        max_total: int | None = None,
    ) -> WatchBatchResult:
        """Atomically create an idempotent batch of user-scoped watches.

        All input is validated before the write transaction begins. Existing
        watches for this user are returned instead of duplicated. When
        ``max_total`` is provided, capacity is checked under the same
        ``BEGIN IMMEDIATE`` lock as the inserts so concurrent requests cannot
        partially exceed it.
        """

        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("user_id must be a positive integer.")
        if max_total is not None and (
            isinstance(max_total, bool)
            or not isinstance(max_total, int)
            or max_total < 0
        ):
            raise ValueError("max_total must be a non-negative integer or None.")
        prepared = self._prepare_watch_batch_selections(selections)
        now = utc_now()

        with self._connect() as conn:
            # A reserved write lock makes the count-and-insert capacity check
            # atomic across web workers using this SQLite database.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM users WHERE id = ?", (user_id,)
            ).fetchone() is None:
                raise ValueError("User not found.")

            section_refs: dict[tuple[int, str, str], int] = {}
            existing_by_key: dict[tuple[int, str, str], int] = {}
            for selection in prepared:
                key = (
                    selection.term_code,
                    selection.course_code,
                    selection.section_id,
                )
                row = conn.execute(
                    """
                    SELECT t.id AS section_ref, w.id AS watch_id
                    FROM tracked_sections t
                    LEFT JOIN watches w
                      ON w.section_ref = t.id AND w.user_id = ?
                    WHERE t.term_code = ?
                      AND t.course_code = ?
                      AND t.section_id = ?
                    """,
                    (user_id, *key),
                ).fetchone()
                if row is not None:
                    section_refs[key] = int(row["section_ref"])
                    if row["watch_id"] is not None:
                        existing_by_key[key] = int(row["watch_id"])

            current_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM watches WHERE user_id = ?", (user_id,)
                ).fetchone()[0]
            )
            requested_new = len(prepared) - len(existing_by_key)
            if (
                requested_new > 0
                and max_total is not None
                and current_count + requested_new > max_total
            ):
                raise WatchCapacityExceeded(
                    current_count=current_count,
                    requested_new=requested_new,
                    max_total=max_total,
                )

            watch_ids: list[int] = []
            added_watch_ids: list[int] = []
            existing_watch_ids: list[int] = []
            for selection in prepared:
                key = (
                    selection.term_code,
                    selection.course_code,
                    selection.section_id,
                )
                section_ref = section_refs.get(key)
                if section_ref is None:
                    cursor = conn.execute(
                        """
                        INSERT INTO tracked_sections
                            (term_code, course_code, section_id)
                        VALUES (?, ?, ?)
                        """,
                        key,
                    )
                    section_ref = int(cursor.lastrowid)
                    section_refs[key] = section_ref

                if selection.has_snapshot:
                    conn.execute(
                        """
                        UPDATE tracked_sections SET
                            course_name = ?, registered_seats = ?,
                            total_seats = ?, is_cancelled = ?, is_open = ?,
                            has_d_clearance = ?, last_checked = ?,
                            instructors_json = ?, schedule_text = ?
                        WHERE id = ?
                        """,
                        (
                            selection.course_name,
                            selection.registered_seats,
                            selection.total_seats,
                            int(bool(selection.is_cancelled)),
                            int(bool(selection.is_open)),
                            int(bool(selection.has_d_clearance)),
                            now,
                            json.dumps(
                                list(selection.instructors),
                                separators=(",", ":"),
                            ),
                            selection.schedule_text,
                            section_ref,
                        ),
                    )

                existing_watch_id = existing_by_key.get(key)
                if existing_watch_id is not None:
                    watch_ids.append(existing_watch_id)
                    existing_watch_ids.append(existing_watch_id)
                    continue

                cursor = conn.execute(
                    """
                    INSERT INTO watches (user_id, section_ref, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (user_id, section_ref, now),
                )
                watch_id = int(cursor.lastrowid)
                watch_ids.append(watch_id)
                added_watch_ids.append(watch_id)

        return WatchBatchResult(
            watch_ids=tuple(watch_ids),
            added_watch_ids=tuple(added_watch_ids),
            existing_watch_ids=tuple(existing_watch_ids),
        )

    def add_watch(
        self,
        user_id: int,
        term_code: int,
        course_code: str,
        section_id: str,
        snapshot: Any | None = None,
    ) -> int:
        """Create a watch, seeding shared section state from `snapshot`
        (a SectionInfo) when provided. Raises sqlite3.IntegrityError on
        duplicates."""
        now = utc_now()
        course_code = course_code.upper()
        section_id = str(section_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM tracked_sections
                WHERE term_code = ? AND course_code = ? AND section_id = ?
                """,
                (term_code, course_code, section_id),
            ).fetchone()
            if row is None:
                cursor = conn.execute(
                    """
                    INSERT INTO tracked_sections
                        (term_code, course_code, section_id)
                    VALUES (?, ?, ?)
                    """,
                    (term_code, course_code, section_id),
                )
                section_ref = int(cursor.lastrowid)
            else:
                section_ref = int(row["id"])

            if snapshot is not None:
                conn.execute(
                    """
                    UPDATE tracked_sections SET
                        course_name = ?, registered_seats = ?, total_seats = ?,
                        is_cancelled = ?, is_open = ?, has_d_clearance = ?,
                        last_checked = ?, instructors_json = ?,
                        schedule_text = ?
                    WHERE id = ?
                    """,
                    (
                        snapshot.course_name,
                        snapshot.registered_seats,
                        snapshot.total_seats,
                        int(snapshot.is_cancelled),
                        int(snapshot.is_open),
                        int(snapshot.has_d_clearance),
                        now,
                        json.dumps(
                            list(
                                _normalize_instructor_list(
                                    getattr(snapshot, "instructors", None)
                                )
                            ),
                            separators=(",", ":"),
                        ),
                        sanitize_schedule_text(
                            getattr(snapshot, "schedule_text", "")
                        ),
                        section_ref,
                    ),
                )

            cursor = conn.execute(
                """
                INSERT INTO watches (user_id, section_ref, created_at)
                VALUES (?, ?, ?)
                """,
                (user_id, section_ref, now),
            )
            return int(cursor.lastrowid)

    def remove_watch(self, watch_id: int, user_id: int | None = None) -> bool:
        """Delete a watch. When user_id is given, only that user's watch."""
        with self._connect() as conn:
            if user_id is None:
                cursor = conn.execute(
                    "DELETE FROM watches WHERE id = ?", (watch_id,)
                )
            else:
                cursor = conn.execute(
                    "DELETE FROM watches WHERE id = ? AND user_id = ?",
                    (watch_id, user_id),
                )
            removed = cursor.rowcount > 0
            if removed:
                self._prune_orphan_sections(conn)
        return removed

    def remove_all_watches(self, user_id: int) -> int:
        """Delete every watch for one user. Returns rows removed."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM watches WHERE user_id = ?", (user_id,)
            )
            removed = int(cursor.rowcount)
            if removed:
                self._prune_orphan_sections(conn)
        return removed

    def remove_watches_for_course(
        self, user_id: int, term_code: int, course_code: str
    ) -> int:
        """Delete this user's watches for one course/term. Returns rows removed."""
        course_code = course_code.upper()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM watches
                WHERE user_id = ?
                  AND section_ref IN (
                      SELECT id FROM tracked_sections
                      WHERE term_code = ? AND course_code = ?
                  )
                """,
                (user_id, term_code, course_code),
            )
            removed = int(cursor.rowcount)
            if removed:
                self._prune_orphan_sections(conn)
        return removed

    def set_watch_paused(
        self, watch_id: int, user_id: int, paused: bool
    ) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE watches SET paused = ? WHERE id = ? AND user_id = ?",
                (int(paused), watch_id, user_id),
            )
            if cursor.rowcount and paused:
                # Muted means muted: a queued cancellation isn't replayed.
                conn.execute(
                    "UPDATE watches SET cancel_alert_pending_at = NULL "
                    "WHERE id = ?",
                    (watch_id,),
                )
            return cursor.rowcount > 0

    def set_watch_priority(
        self, watch_id: int, user_id: int, priority: bool
    ) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE watches SET priority = ? WHERE id = ? AND user_id = ?",
                (int(priority), watch_id, user_id),
            )
            return cursor.rowcount > 0

    def user_has_course_watches(
        self, user_id: int, term_code: int, course_code: str
    ) -> bool:
        course_code = course_code.upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM watches w
                JOIN tracked_sections t ON t.id = w.section_ref
                WHERE w.user_id = ? AND t.term_code = ? AND t.course_code = ?
                LIMIT 1
                """,
                (user_id, term_code, course_code),
            ).fetchone()
        return row is not None

    def get_course_alert_copy(
        self, user_id: int, term_code: int, course_code: str
    ) -> tuple[str, str]:
        course_code = course_code.upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT custom_subject, custom_body
                FROM watch_alert_copy
                WHERE user_id = ? AND term_code = ? AND course_code = ?
                """,
                (user_id, term_code, course_code),
            ).fetchone()
        if row is None:
            return "", ""
        return str(row["custom_subject"] or ""), str(row["custom_body"] or "")

    def set_course_alert_copy(
        self,
        user_id: int,
        term_code: int,
        course_code: str,
        *,
        part: str,
        message: str = "",
        clear: bool = False,
    ) -> bool:
        """Set or clear course-level subject/body. Returns False if unknown."""
        if part not in {"subject", "body"}:
            return False
        if not self.user_has_course_watches(user_id, term_code, course_code):
            return False
        course_code = course_code.upper()
        subject, body = self.get_course_alert_copy(user_id, term_code, course_code)
        if part == "subject":
            subject = "" if clear else sanitize_alert_subject(message)
        else:
            body = "" if clear else sanitize_alert_body(message)
        with self._connect() as conn:
            if not subject and not body:
                conn.execute(
                    """
                    DELETE FROM watch_alert_copy
                    WHERE user_id = ? AND term_code = ? AND course_code = ?
                    """,
                    (user_id, term_code, course_code),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO watch_alert_copy (
                        user_id, term_code, course_code,
                        custom_subject, custom_body
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, term_code, course_code) DO UPDATE SET
                        custom_subject = excluded.custom_subject,
                        custom_body = excluded.custom_body
                    """,
                    (user_id, term_code, course_code, subject, body),
                )
        return True

    def set_watch_alert_copy(
        self,
        watch_id: int,
        user_id: int,
        *,
        part: str,
        message: str = "",
        clear: bool = False,
    ) -> bool:
        """Set or clear a section override. Clear restores course inheritance."""
        if part not in {"subject", "body"}:
            return False
        column = "custom_subject" if part == "subject" else "custom_body"
        if clear:
            value: str | None = None
        elif part == "subject":
            value = sanitize_alert_subject(message)
        else:
            value = sanitize_alert_body(message)
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE watches SET {column} = ? WHERE id = ? AND user_id = ?",
                (value, watch_id, user_id),
            )
            return cursor.rowcount > 0

    def set_watch_d_clearance_alert(
        self, watch_id: int, user_id: int, enabled: bool
    ) -> bool:
        with self._connect() as conn:
            if enabled:
                cursor = conn.execute(
                    "UPDATE watches SET alert_on_d_clearance_removal = 1 "
                    "WHERE id = ? AND user_id = ?",
                    (watch_id, user_id),
                )
            else:
                # Turning the preference off also drops any undelivered event.
                cursor = conn.execute(
                    """
                    UPDATE watches
                    SET alert_on_d_clearance_removal = 0,
                        d_clearance_alert_pending = 0
                    WHERE id = ? AND user_id = ?
                    """,
                    (watch_id, user_id),
                )
            return cursor.rowcount > 0

    def mark_d_clearance_alert_pending(self, section_ref: int) -> None:
        """Queue D → R alerts for every opted-in watcher of a section."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE watches
                SET d_clearance_alert_pending = 1
                WHERE section_ref = ? AND alert_on_d_clearance_removal = 1
                """,
                (section_ref,),
            )

    def clear_d_clearance_alert_pending(self, watch_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE watches SET d_clearance_alert_pending = 0 WHERE id = ?",
                (watch_id,),
            )

    def clear_d_clearance_alert_pending_for_section(
        self, section_ref: int
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE watches
                SET d_clearance_alert_pending = 0
                WHERE section_ref = ?
                """,
                (section_ref,),
            )

    def mark_cancel_alert_pending(self, section_ref: int) -> None:
        """Queue a cancellation alert for every unpaused watcher."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE watches SET cancel_alert_pending_at = ?
                WHERE section_ref = ? AND paused = 0
                """,
                (utc_now(), section_ref),
            )

    def clear_cancel_alert_pending(self, watch_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE watches SET cancel_alert_pending_at = NULL WHERE id = ?",
                (watch_id,),
            )

    def clear_cancel_alert_pending_for_section(self, section_ref: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE watches SET cancel_alert_pending_at = NULL
                WHERE section_ref = ? AND cancel_alert_pending_at IS NOT NULL
                """,
                (section_ref,),
            )

    def get_watch(self, watch_id: int) -> WatchView | None:
        with self._connect() as conn:
            row = conn.execute(
                f"{self._WATCH_SELECT} WHERE w.id = ?", (watch_id,)
            ).fetchone()
        return self._row_to_watch_view(row) if row else None

    _WATCH_SELECT = """
        SELECT
            w.id, w.user_id, w.paused, w.priority,
            w.alert_on_d_clearance_removal, w.created_at,
            w.last_notified_open,
            w.custom_subject AS watch_custom_subject,
            w.custom_body AS watch_custom_body,
            t.id AS section_ref, t.term_code, t.course_code, t.section_id,
            t.course_name, t.registered_seats, t.total_seats,
            t.is_cancelled, t.is_open, t.has_d_clearance, t.last_checked,
            t.instructors_json, t.schedule_text,
            c.custom_subject AS course_custom_subject,
            c.custom_body AS course_custom_body,
            m.alerted_at IS NOT NULL AS unlisted
        FROM watches w
        JOIN tracked_sections t ON t.id = w.section_ref
        LEFT JOIN missing_sections m ON m.section_ref = t.id
        LEFT JOIN watch_alert_copy c
          ON c.user_id = w.user_id
         AND c.term_code = t.term_code
         AND c.course_code = t.course_code
    """

    def list_watches_for_user(self, user_id: int) -> list[WatchView]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""{self._WATCH_SELECT}
                WHERE w.user_id = ?
                ORDER BY t.term_code DESC, t.course_code, t.section_id
                """,
                (user_id,),
            ).fetchall()
        return [self._row_to_watch_view(row) for row in rows]

    def count_watches(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(paused), 0) AS paused
                FROM watches
                """
            ).fetchone()
        total = int(row["total"])
        paused = int(row["paused"])
        return {"total": total, "paused": paused, "active": total - paused}

    def existing_watch_keys(self, user_id: int) -> set[tuple[int, str, str]]:
        return set(self.existing_watch_map(user_id))

    def existing_watch_map(self, user_id: int) -> dict[tuple[int, str, str], int]:
        """Map (term, course, section_id) → watch id for this user."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT w.id, t.term_code, t.course_code, t.section_id
                FROM watches w
                JOIN tracked_sections t ON t.id = w.section_ref
                WHERE w.user_id = ?
                """,
                (user_id,),
            ).fetchall()
        return {
            (int(r["term_code"]), str(r["course_code"]), str(r["section_id"])):
            int(r["id"])
            for r in rows
        }

    # ----------------------------------------------------- tracked sections

    def tracked_courses(self) -> list[tuple[int, str]]:
        """Distinct (term_code, course_code) pairs that have any watch."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT t.term_code, t.course_code
                FROM tracked_sections t
                WHERE EXISTS (
                    SELECT 1 FROM watches w WHERE w.section_ref = t.id
                )
                ORDER BY t.term_code, t.course_code
                """
            ).fetchall()
        return [(int(r["term_code"]), str(r["course_code"])) for r in rows]

    def listened_courses(self) -> set[tuple[int, str]]:
        """Courses where someone would hear about a change right now: at least
        one watch that isn't paused, on an account that isn't disabled."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.term_code, t.course_code
                FROM watches w
                JOIN tracked_sections t ON t.id = w.section_ref
                JOIN users u ON u.id = w.user_id
                WHERE w.paused = 0 AND u.is_disabled = 0
                UNION
                SELECT cw.term_code, cw.course_code
                FROM course_watches cw
                JOIN users u ON u.id = cw.user_id
                WHERE cw.paused = 0 AND u.is_disabled = 0
                """
            ).fetchall()
        return {(int(r["term_code"]), str(r["course_code"])) for r in rows}

    def sections_for_course(
        self, term_code: int, course_code: str
    ) -> list[TrackedSection]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tracked_sections
                WHERE term_code = ? AND course_code = ?
                  AND EXISTS (
                      SELECT 1 FROM watches w WHERE w.section_ref
                          = tracked_sections.id
                  )
                ORDER BY section_id
                """,
                (term_code, course_code),
            ).fetchall()
        return [self._row_to_tracked(row) for row in rows]

    def count_tracked_sections(self) -> int:
        with self._connect() as conn:
            return int(
                conn.execute("SELECT COUNT(*) FROM tracked_sections").fetchone()[0]
            )

    def tracked_section_ids(self) -> set[int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id FROM tracked_sections").fetchall()
        return {int(row["id"]) for row in rows}

    def update_tracked_state(
        self,
        section_ref: int,
        *,
        course_name: str | None,
        registered_seats: int,
        total_seats: int,
        is_cancelled: bool,
        is_open: bool,
        has_d_clearance: bool = False,
        instructors: list[str] | Sequence[str] | None = None,
        schedule_text: str = "",
    ) -> None:
        instructor_json = json.dumps(
            list(_normalize_instructor_list(instructors)),
            separators=(",", ":"),
        )
        stored_schedule = sanitize_schedule_text(schedule_text)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tracked_sections SET
                    course_name = COALESCE(?, course_name),
                    registered_seats = ?, total_seats = ?,
                    is_cancelled = ?, is_open = ?, has_d_clearance = ?,
                    last_checked = ?, instructors_json = ?,
                    schedule_text = ?
                WHERE id = ?
                """,
                (
                    course_name,
                    registered_seats,
                    total_seats,
                    int(is_cancelled),
                    int(is_open),
                    int(has_d_clearance),
                    utc_now(),
                    instructor_json,
                    stored_schedule,
                    section_ref,
                ),
            )

    _WATCHER_SELECT = """
                SELECT
                    w.id AS watch_id, w.section_ref, w.user_id, w.paused,
                    w.priority,
                    w.alert_on_d_clearance_removal,
                    w.d_clearance_alert_pending, w.last_notified_open,
                    w.cancel_alert_pending_at,
                    w.custom_subject AS watch_custom_subject,
                    w.custom_body AS watch_custom_body,
                    u.username, u.is_disabled, u.ntfy_topic, u.alert_email,
                    u.email_verified, u.reminder_interval_seconds,
                    c.custom_subject AS course_custom_subject,
                    c.custom_body AS course_custom_body
                FROM watches w
                JOIN users u ON u.id = w.user_id
                JOIN tracked_sections t ON t.id = w.section_ref
                LEFT JOIN watch_alert_copy c
                  ON c.user_id = w.user_id
                 AND c.term_code = t.term_code
                 AND c.course_code = t.course_code
    """

    @staticmethod
    def _row_to_watcher(r: sqlite3.Row) -> Watcher:
        return Watcher(
            watch_id=int(r["watch_id"]),
            user_id=int(r["user_id"]),
            username=str(r["username"]),
            paused=bool(r["paused"]),
            priority=bool(r["priority"]),
            alert_on_d_clearance_removal=bool(
                r["alert_on_d_clearance_removal"]
            ),
            d_clearance_alert_pending=bool(
                r["d_clearance_alert_pending"]
            ),
            cancel_alert_pending=bool(r["cancel_alert_pending_at"]),
            last_notified_open=r["last_notified_open"],
            ntfy_topic=str(r["ntfy_topic"]),
            alert_email=str(r["alert_email"]),
            email_verified=bool(r["email_verified"]),
            reminder_interval_seconds=int(r["reminder_interval_seconds"]),
            user_disabled=bool(r["is_disabled"]),
            custom_subject=resolve_alert_copy(
                r["watch_custom_subject"], r["course_custom_subject"]
            ),
            custom_body=resolve_alert_copy(
                r["watch_custom_body"], r["course_custom_body"]
            ),
        )

    def update_tracked_states(self, states: Sequence[dict[str, Any]]) -> None:
        """Apply many ``update_tracked_state`` calls in one transaction."""
        if not states:
            return
        now = utc_now()
        params = [
            (
                st.get("course_name"),
                st["registered_seats"],
                st["total_seats"],
                int(st["is_cancelled"]),
                int(st["is_open"]),
                int(st.get("has_d_clearance", False)),
                now,
                json.dumps(
                    list(_normalize_instructor_list(st.get("instructors"))),
                    separators=(",", ":"),
                ),
                sanitize_schedule_text(st.get("schedule_text", "")),
                st["section_ref"],
            )
            for st in states
        ]
        with self._connect() as conn:
            conn.executemany(self._TRACKED_STATE_UPDATE, params)
        self.touch_checked(st["section_ref"] for st in states)

    # Writes only what is different; an unchanged row costs no disk write. When
    # it was last checked is kept in memory and saved now and then.
    _TRACKED_STATE_UPDATE = """
        UPDATE tracked_sections SET
            course_name = COALESCE(?1, course_name),
            registered_seats = ?2, total_seats = ?3,
            is_cancelled = ?4, is_open = ?5, has_d_clearance = ?6,
            last_checked = ?7, instructors_json = ?8,
            schedule_text = ?9
        WHERE id = ?10 AND (
            last_checked IS NULL
            OR course_name IS NOT COALESCE(?1, course_name)
            OR registered_seats IS NOT ?2 OR total_seats IS NOT ?3
            OR is_cancelled IS NOT ?4 OR is_open IS NOT ?5
            OR has_d_clearance IS NOT ?6 OR instructors_json IS NOT ?8
            OR schedule_text IS NOT ?9
        )
    """

    def touch_checked(self, section_refs: Iterable[int]) -> None:
        """USC just confirmed these sections; pages show it at once."""
        now = utc_now()
        refs = list(section_refs)
        with self._checked_lock:
            self._checked.update((ref, now) for ref in refs)
            self._checked_unsaved.update(refs)

    def _last_checked(self, section_ref: int, saved: str | None) -> str | None:
        seen = self._checked.get(section_ref)
        return seen if seen and (saved is None or seen > saved) else saved

    def save_poll_progress(self, stats: dict[str, int] | None) -> None:
        """Save check times and counters without tripping ``data_version``."""
        with self._checked_lock:
            refs, self._checked_unsaved = self._checked_unsaved, set()
        with self._watch_connection() as conn:
            for ref in refs:
                kept = conn.execute(
                    "UPDATE tracked_sections SET last_checked = ? WHERE id = ?",
                    (self._checked.get(ref), ref),
                ).rowcount
                if not kept:  # nobody watches it any more
                    self._checked.pop(ref, None)
            if stats:
                conn.execute(self._STAT_UPSERT, self._stat_values(**stats))

    def watchers_for_section(self, section_ref: int) -> list[Watcher]:
        with self._connect() as conn:
            rows = conn.execute(
                self._WATCHER_SELECT + " WHERE w.section_ref = ?",
                (section_ref,),
            ).fetchall()
        return [self._row_to_watcher(r) for r in rows]

    def watchers_for_course(
        self, term_code: int, course_code: str
    ) -> dict[int, list[Watcher]]:
        """Every section watcher in a course, by section_ref, in one query."""
        with self._connect() as conn:
            rows = conn.execute(
                self._WATCHER_SELECT
                + " WHERE t.term_code = ? AND t.course_code = ?"
                " ORDER BY w.section_ref, w.id",
                (term_code, course_code),
            ).fetchall()
        by_ref: dict[int, list[Watcher]] = {}
        for r in rows:
            by_ref.setdefault(int(r["section_ref"]), []).append(
                self._row_to_watcher(r)
            )
        return by_ref

    def mark_watch_notified(self, watch_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE watches SET last_notified_open = ? WHERE id = ?",
                (utc_now(), watch_id),
            )

    def clear_notified_for_section(self, section_ref: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE watches SET last_notified_open = NULL WHERE section_ref = ?",
                (section_ref,),
            )

    def missing_sections(self) -> dict[int, MissingSection]:
        """Watched sections USC does not list right now, by section_ref."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT section_ref, missing_since, alerted_at "
                "FROM missing_sections"
            ).fetchall()
        return {
            int(r["section_ref"]): MissingSection(
                int(r["section_ref"]), str(r["missing_since"]), r["alerted_at"]
            )
            for r in rows
        }

    def note_sections_missing(self, section_refs: Sequence[int]) -> None:
        """Start the clock on sections that just dropped off the schedule."""
        now = utc_now()
        with self._connect() as conn:
            # Selecting from tracked_sections skips one unwatched just now.
            conn.executemany(
                """
                INSERT OR IGNORE INTO missing_sections (section_ref, missing_since)
                SELECT id, ? FROM tracked_sections WHERE id = ?
                """,
                [(now, ref) for ref in section_refs],
            )

    def mark_missing_alerted(self, section_refs: Sequence[int]) -> None:
        """Watchers have been told. Their seat alarm is armed again, so a
        section that comes back with a seat alerts even if it had before."""
        now = utc_now()
        with self._connect() as conn:
            conn.executemany(
                "UPDATE missing_sections SET alerted_at = ? WHERE section_ref = ?",
                [(now, ref) for ref in section_refs],
            )
            conn.executemany(
                "UPDATE watches SET last_notified_open = NULL WHERE section_ref = ?",
                [(ref,) for ref in section_refs],
            )

    def clear_sections_missing(self, section_refs: Sequence[int]) -> None:
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM missing_sections WHERE section_ref = ?",
                [(ref,) for ref in section_refs],
            )

    @staticmethod
    def _prune_orphan_sections(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            DELETE FROM tracked_sections
            WHERE NOT EXISTS (
                SELECT 1 FROM watches w
                WHERE w.section_ref = tracked_sections.id
            )
            """
        )

    # ------------------------------------------------------- course watches

    def add_course_watch(
        self,
        user_id: int,
        term_code: int,
        course_code: str,
        *,
        course_name: str | None = None,
        current_section_ids: Iterable[str] | None = None,
    ) -> tuple[int, bool]:
        """Start (or keep) a new-section watch. Returns (id, created).

        ``current_section_ids`` is the course's published section list at the
        time the user asked, and becomes the baseline if the course has none
        yet. Pass an empty list for a course USC has not published at all
        (every section that later appears is new); pass ``None`` when the
        fetch failed so the poller records the baseline silently instead.
        """
        course_code = course_code.upper()
        now = utc_now()
        with self._connect() as conn:
            # One atomic insert-if-absent: two simultaneous requests (a
            # double-click) both land on the same watch instead of one
            # failing the UNIQUE constraint.
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO course_watches
                    (user_id, term_code, course_code, course_name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, term_code, course_code, course_name, now),
            )
            if cursor.rowcount == 0:
                existing = conn.execute(
                    """
                    SELECT id FROM course_watches
                    WHERE user_id = ? AND term_code = ? AND course_code = ?
                    """,
                    (user_id, term_code, course_code),
                ).fetchone()
                return int(existing["id"]), False
            watch_id = int(cursor.lastrowid)
            if current_section_ids is not None:
                self._ensure_course_baseline(
                    conn, term_code, course_code, current_section_ids, now
                )
        return watch_id, True

    @staticmethod
    def _ensure_course_baseline(
        conn: sqlite3.Connection,
        term_code: int,
        course_code: str,
        section_ids: Iterable[str],
        now: str,
    ) -> bool:
        """Record the first snapshot for a course. False if one existed."""
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO course_baselines
                (term_code, course_code, baselined_at)
            VALUES (?, ?, ?)
            """,
            (term_code, course_code, now),
        )
        if cursor.rowcount == 0:
            return False
        conn.executemany(
            """
            INSERT OR IGNORE INTO course_known_sections
                (term_code, course_code, section_id, first_seen_at)
            VALUES (?, ?, ?, ?)
            """,
            [
                (term_code, course_code, str(sid), now)
                for sid in section_ids
                if str(sid)
            ],
        )
        return True

    def remove_course_watch(self, course_watch_id: int, user_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM course_watches WHERE id = ? AND user_id = ?",
                (course_watch_id, user_id),
            )
            removed = cursor.rowcount > 0
            if removed:
                self._prune_orphan_course_data(conn)
        return removed

    def set_course_watch_paused(
        self, course_watch_id: int, user_id: int, paused: bool
    ) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE course_watches SET paused = ?
                WHERE id = ? AND user_id = ?
                """,
                (int(paused), course_watch_id, user_id),
            )
            if cursor.rowcount and paused:
                # Muted means muted: don't replay what arrived while paused.
                conn.execute(
                    "DELETE FROM course_watch_pending WHERE course_watch_id = ?",
                    (course_watch_id,),
                )
            return cursor.rowcount > 0

    def get_course_watch(self, course_watch_id: int) -> CourseWatch | None:
        with self._connect() as conn:
            row = conn.execute(
                self._COURSE_WATCH_SELECT + " WHERE cw.id = ?",
                (course_watch_id,),
            ).fetchone()
        return self._row_to_course_watch(row) if row else None

    def list_course_watches_for_user(self, user_id: int) -> list[CourseWatch]:
        with self._connect() as conn:
            rows = conn.execute(
                self._COURSE_WATCH_SELECT
                + " WHERE cw.user_id = ?"
                " ORDER BY cw.term_code DESC, cw.course_code",
                (user_id,),
            ).fetchall()
        return [self._row_to_course_watch(row) for row in rows]

    def course_watch_map(self, user_id: int) -> dict[tuple[int, str], int]:
        """Map (term, course) → course-watch id for this user."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, term_code, course_code FROM course_watches
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchall()
        return {
            (int(r["term_code"]), str(r["course_code"])): int(r["id"])
            for r in rows
        }

    def course_baselined(self, term_code: int, course_code: str) -> bool:
        """True once a course's starting section list has been recorded."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM course_baselines
                WHERE term_code = ? AND course_code = ?
                """,
                (term_code, course_code.upper()),
            ).fetchone()
        return row is not None

    def note_course_absent(
        self, term_code: int, course_code: str
    ) -> tuple[int, str]:
        """Count one "no such course" answer. Returns (checks, first_at)."""
        course_code = course_code.upper()
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO course_absence
                    (term_code, course_code, checks, first_absent_at,
                     last_absent_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT (term_code, course_code) DO UPDATE SET
                    checks = checks + 1, last_absent_at = excluded.last_absent_at
                """,
                (term_code, course_code, now, now),
            )
            row = conn.execute(
                """
                SELECT checks, first_absent_at FROM course_absence
                WHERE term_code = ? AND course_code = ?
                """,
                (term_code, course_code),
            ).fetchone()
        return int(row["checks"]), str(row["first_absent_at"])

    def course_absence_since(
        self, term_code: int, course_code: str
    ) -> str | None:
        """When USC first said "no such course" in the current run of answers."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT first_absent_at FROM course_absence
                WHERE term_code = ? AND course_code = ?
                """,
                (term_code, course_code.upper()),
            ).fetchone()
        return None if row is None else str(row["first_absent_at"])

    def course_absences(self) -> dict[tuple[int, str], str]:
        """Every unconfirmed run of absences: (term, course) → first_absent_at."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT term_code, course_code, first_absent_at FROM course_absence"
            ).fetchall()
        return {
            (int(r["term_code"]), str(r["course_code"])): str(r["first_absent_at"])
            for r in rows
        }

    def clear_course_absence(self, term_code: int, course_code: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM course_absence WHERE term_code = ? AND course_code = ?",
                (term_code, course_code.upper()),
            )

    def record_empty_course_baseline(
        self, term_code: int, course_code: str
    ) -> bool:
        """Record that a course had no sections. False if a baseline existed."""
        with self._connect() as conn:
            return self._ensure_course_baseline(
                conn, term_code, course_code.upper(), [], utc_now()
            )

    def course_watch_courses(self) -> list[tuple[int, str]]:
        """Distinct (term_code, course_code) pairs with a new-section watch."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT term_code, course_code FROM course_watches
                ORDER BY term_code, course_code
                """
            ).fetchall()
        return [(int(r["term_code"]), str(r["course_code"])) for r in rows]

    def record_course_sections(
        self,
        term_code: int,
        course_code: str,
        sections: Sequence[SectionInfo],
        *,
        course_name: str | None = None,
    ) -> list[str]:
        """Diff a fresh USC listing against the known sections.

        Returns section ids seen for the first time. The first snapshot of a
        course only sets the baseline and returns nothing. Each new, non-
        cancelled section is queued for every unpaused course watcher; the
        queue is cleared as alerts are delivered.
        """
        course_code = course_code.upper()
        now = utc_now()
        with self._connect() as conn:
            if course_name:
                conn.execute(
                    """
                    UPDATE course_watches SET course_name = ?
                    WHERE term_code = ? AND course_code = ?
                    """,
                    (course_name, term_code, course_code),
                )
            if self._ensure_course_baseline(
                conn,
                term_code,
                course_code,
                (s.section_id for s in sections),
                now,
            ):
                return []
            known = {
                str(r["section_id"])
                for r in conn.execute(
                    """
                    SELECT section_id FROM course_known_sections
                    WHERE term_code = ? AND course_code = ?
                    """,
                    (term_code, course_code),
                )
            }
            new_sections: list[SectionInfo] = []
            seen: set[str] = set()
            for section in sections:
                sid = str(section.section_id)
                if not sid or sid in known or sid in seen:
                    continue
                seen.add(sid)
                new_sections.append(section)
            if not new_sections:
                return []
            conn.executemany(
                """
                INSERT OR IGNORE INTO course_known_sections
                    (term_code, course_code, section_id, first_seen_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (term_code, course_code, s.section_id, now)
                    for s in new_sections
                ],
            )
            alertable = [s.section_id for s in new_sections if not s.is_cancelled]
            if alertable:
                watch_ids = [
                    int(r["id"])
                    for r in conn.execute(
                        """
                        SELECT id FROM course_watches
                        WHERE term_code = ? AND course_code = ? AND paused = 0
                        """,
                        (term_code, course_code),
                    )
                ]
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO course_watch_pending
                        (course_watch_id, section_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    [
                        (watch_id, sid, now)
                        for watch_id in watch_ids
                        for sid in alertable
                    ],
                )
        return [s.section_id for s in new_sections]

    def course_watchers(
        self, term_code: int, course_code: str
    ) -> list[CourseWatcher]:
        course_code = course_code.upper()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT cw.id, cw.user_id, cw.paused,
                       u.username, u.is_disabled, u.ntfy_topic,
                       u.alert_email, u.email_verified
                FROM course_watches cw
                JOIN users u ON u.id = cw.user_id
                WHERE cw.term_code = ? AND cw.course_code = ?
                ORDER BY cw.id
                """,
                (term_code, course_code),
            ).fetchall()
            pending: dict[int, list[str]] = {}
            for r in conn.execute(
                """
                SELECT p.course_watch_id, p.section_id
                FROM course_watch_pending p
                JOIN course_watches cw ON cw.id = p.course_watch_id
                WHERE cw.term_code = ? AND cw.course_code = ?
                ORDER BY p.section_id
                """,
                (term_code, course_code),
            ):
                pending.setdefault(int(r["course_watch_id"]), []).append(
                    str(r["section_id"])
                )
        return [
            CourseWatcher(
                course_watch_id=int(r["id"]),
                user_id=int(r["user_id"]),
                username=str(r["username"]),
                paused=bool(r["paused"]),
                user_disabled=bool(r["is_disabled"]),
                ntfy_topic=str(r["ntfy_topic"]),
                alert_email=str(r["alert_email"]),
                email_verified=bool(r["email_verified"]),
                pending_section_ids=pending.get(int(r["id"]), []),
            )
            for r in rows
        ]

    def clear_course_watch_pending(
        self,
        course_watch_id: int,
        section_ids: Iterable[str],
        *,
        delivered: bool = False,
    ) -> None:
        ids = [str(sid) for sid in section_ids]
        with self._connect() as conn:
            if ids:
                conn.executemany(
                    """
                    DELETE FROM course_watch_pending
                    WHERE course_watch_id = ? AND section_id = ?
                    """,
                    [(course_watch_id, sid) for sid in ids],
                )
            if delivered:
                conn.execute(
                    "UPDATE course_watches SET last_notified_at = ? WHERE id = ?",
                    (utc_now(), course_watch_id),
                )

    @staticmethod
    def _prune_orphan_course_data(conn: sqlite3.Connection) -> None:
        """Forget baselines for courses nobody watches for new sections.

        A fresh watch later re-baselines from the current listing, so it
        never alerts on sections that appeared while nobody was watching.
        """
        for table in (
            "course_baselines", "course_known_sections", "course_absence"
        ):
            conn.execute(
                f"""
                DELETE FROM {table}
                WHERE NOT EXISTS (
                    SELECT 1 FROM course_watches cw
                    WHERE cw.term_code = {table}.term_code
                      AND cw.course_code = {table}.course_code
                )
                """
            )

    _COURSE_WATCH_SELECT = """
        SELECT cw.*,
               (SELECT COUNT(*) FROM course_known_sections k
                 WHERE k.term_code = cw.term_code
                   AND k.course_code = cw.course_code) AS known_sections,
               EXISTS (SELECT 1 FROM course_baselines b
                 WHERE b.term_code = cw.term_code
                   AND b.course_code = cw.course_code) AS baselined
        FROM course_watches cw
    """

    @staticmethod
    def _row_to_course_watch(row: sqlite3.Row) -> CourseWatch:
        return CourseWatch(
            id=int(row["id"]),
            user_id=int(row["user_id"]),
            term_code=int(row["term_code"]),
            course_code=str(row["course_code"]),
            course_name=row["course_name"],
            paused=bool(row["paused"]),
            created_at=str(row["created_at"]),
            last_notified_at=row["last_notified_at"],
            known_sections=int(row["known_sections"] or 0),
            baselined=bool(row["baselined"]),
        )

    # --------------------------------------------------------------- events

    def log_event(
        self,
        level: str,
        category: str,
        message: str,
        *,
        user_id: int | None = None,
        username: str | None = None,
    ) -> None:
        with self._connect() as conn:
            self._insert_event(
                conn, level, category, message, user_id=user_id, username=username
            )

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        level: str,
        category: str,
        message: str,
        *,
        user_id: int | None = None,
        username: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO events (created_at, level, category, user_id,
                                username, message)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), level, category, user_id, username, message),
        )

    def list_events(
        self,
        *,
        level: str | None = None,
        category: str | None = None,
        query: str | None = None,
        user_id: int | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[Event]:
        sql = "SELECT * FROM events"
        clauses, params = self._event_filters(level, category, query, user_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            Event(
                id=int(r["id"]),
                created_at=str(r["created_at"]),
                level=str(r["level"]),
                category=str(r["category"]),
                user_id=r["user_id"],
                username=r["username"],
                message=str(r["message"]),
            )
            for r in rows
        ]

    def count_events(
        self,
        *,
        level: str | None = None,
        category: str | None = None,
        query: str | None = None,
        user_id: int | None = None,
    ) -> int:
        sql = "SELECT COUNT(*) FROM events"
        clauses, params = self._event_filters(level, category, query, user_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._connect() as conn:
            return int(conn.execute(sql, params).fetchone()[0])

    @staticmethod
    def _event_filters(
        level: str | None,
        category: str | None,
        query: str | None,
        user_id: int | None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if level:
            clauses.append("level = ?")
            params.append(level)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if query:
            clauses.append("(message LIKE ? OR username LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like])
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        return clauses, params

    # ---------------------------------------------------------------- stats

    def record_stat(
        self,
        *,
        polls: int = 0,
        api_calls: int = 0,
        api_errors: int = 0,
        notifications: int = 0,
        latency_ms: int = 0,
    ) -> None:
        with self._connect() as conn:
            conn.execute(self._STAT_UPSERT, self._stat_values(
                polls=polls, api_calls=api_calls, api_errors=api_errors,
                notifications=notifications, latency_ms=latency_ms,
            ))

    @staticmethod
    def _stat_values(
        *, polls: int = 0, api_calls: int = 0, api_errors: int = 0,
        notifications: int = 0, latency_ms: int = 0,
    ) -> tuple[Any, ...]:
        return (
            hour_bucket(), polls, api_calls, api_errors, notifications,
            latency_ms,
        )

    _STAT_UPSERT = """
        INSERT INTO poll_stats
            (hour, polls, api_calls, api_errors, notifications,
             total_latency_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(hour) DO UPDATE SET
            polls = polls + excluded.polls,
            api_calls = api_calls + excluded.api_calls,
            api_errors = api_errors + excluded.api_errors,
            notifications = notifications + excluded.notifications,
            total_latency_ms = total_latency_ms + excluded.total_latency_ms
    """

    def stats_since(self, hours: int) -> dict[str, int]:
        cutoff = hour_bucket(datetime.now(timezone.utc) - timedelta(hours=hours))
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(polls), 0) AS polls,
                    COALESCE(SUM(api_calls), 0) AS api_calls,
                    COALESCE(SUM(api_errors), 0) AS api_errors,
                    COALESCE(SUM(notifications), 0) AS notifications,
                    COALESCE(SUM(total_latency_ms), 0) AS total_latency_ms
                FROM poll_stats WHERE hour >= ?
                """,
                (cutoff,),
            ).fetchone()
        return {key: int(row[key]) for key in row.keys()}

    def hourly_series(self, hours: int) -> list[dict[str, Any]]:
        """Per-hour stats for the last `hours` hours, zero-filled."""
        now = datetime.now(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        buckets = [now - timedelta(hours=i) for i in range(hours - 1, -1, -1)]
        cutoff = hour_bucket(buckets[0])
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM poll_stats WHERE hour >= ?", (cutoff,)
            ).fetchall()
        by_hour = {str(r["hour"]): r for r in rows}
        series = []
        for bucket_dt in buckets:
            key = hour_bucket(bucket_dt)
            row = by_hour.get(key)
            series.append(
                {
                    "hour": key,
                    "label": bucket_dt.strftime("%H:00"),
                    "polls": int(row["polls"]) if row else 0,
                    "api_calls": int(row["api_calls"]) if row else 0,
                    "api_errors": int(row["api_errors"]) if row else 0,
                    "notifications": int(row["notifications"]) if row else 0,
                }
            )
        return series

    # ------------------------------------------------------------- cleanup

    def purge_old_data(self) -> int:
        """Delete events and stats past retention. Returns rows removed."""
        event_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=EVENT_RETENTION_DAYS)
        ).isoformat()
        stats_cutoff = hour_bucket(
            datetime.now(timezone.utc) - timedelta(days=STATS_RETENTION_DAYS)
        )
        with self._connect() as conn:
            removed = conn.execute(
                "DELETE FROM events WHERE created_at < ?", (event_cutoff,)
            ).rowcount
            removed += conn.execute(
                "DELETE FROM poll_stats WHERE hour < ?", (stats_cutoff,)
            ).rowcount
            pending_cutoff = (
                datetime.now(timezone.utc)
                - timedelta(days=NEW_SECTION_ALERT_TTL_DAYS)
            ).isoformat()
            removed += conn.execute(
                "DELETE FROM course_watch_pending WHERE created_at < ?",
                (pending_cutoff,),
            ).rowcount
            cancel_cutoff = (
                datetime.now(timezone.utc)
                - timedelta(days=CANCEL_ALERT_TTL_DAYS)
            ).isoformat()
            conn.execute(
                """
                UPDATE watches SET cancel_alert_pending_at = NULL
                WHERE cancel_alert_pending_at < ?
                """,
                (cancel_cutoff,),
            )
            removed += conn.execute(
                "DELETE FROM rmp_cache WHERE expires_at <= ?", (utc_now(),)
            ).rowcount
            if removed:
                # Passive WAL reclaim without blocking readers (no full VACUUM).
                try:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass
        return removed

    def database_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            if path.exists():
                total += path.stat().st_size
        return total

    # -------------------------------------------------------- STARS reports

    def save_stars_report(
        self,
        user_id: int,
        *,
        filename: str | None,
        catalog_year: str | None,
        summary: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        """Store (replacing) the user's single parsed STARS report."""
        saved_at = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stars_reports
                    (user_id, uploaded_at, filename, catalog_year,
                     summary_json, data_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    uploaded_at = excluded.uploaded_at,
                    filename = excluded.filename,
                    catalog_year = excluded.catalog_year,
                    summary_json = excluded.summary_json,
                    data_json = excluded.data_json
                """,
                (
                    user_id,
                    saved_at,
                    filename,
                    catalog_year,
                    json.dumps(summary, separators=(",", ":")),
                    json.dumps(data, separators=(",", ":")),
                ),
            )
            # A plan must never silently outlive the academic record it used.
            conn.execute(
                """
                UPDATE plan_scenarios
                SET stale_at = COALESCE(stale_at, ?), updated_at = ?
                WHERE user_id = ? AND stale_at IS NULL
                """,
                (saved_at, saved_at, user_id),
            )

    def get_stars_report(self, user_id: int) -> dict[str, Any] | None:
        """Return the user's stored STARS report, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stars_reports WHERE user_id = ?", (user_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except (TypeError, ValueError):
            return None
        try:
            summary = json.loads(row["summary_json"])
        except (TypeError, ValueError):
            summary = {}
        return {
            "uploaded_at": str(row["uploaded_at"]),
            "filename": row["filename"],
            "catalog_year": row["catalog_year"],
            "summary": summary,
            "data": data,
        }

    def clear_stars_report(self, user_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM stars_reports WHERE user_id = ?", (user_id,)
            )
            if cursor.rowcount:
                now = utc_now()
                conn.execute(
                    """
                    UPDATE plan_scenarios
                    SET stale_at = COALESCE(stale_at, ?), updated_at = ?
                    WHERE user_id = ? AND stale_at IS NULL
                    """,
                    (now, now, user_id),
                )
        return cursor.rowcount > 0

    def save_stars_draft(
        self,
        user_id: int,
        *,
        filename: str | None,
        source: str,
        data: dict[str, Any],
        original: dict[str, Any],
    ) -> None:
        """Store (replacing) the user's in-progress confirm/edit draft."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stars_drafts
                    (user_id, created_at, filename, source,
                     data_json, original_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    created_at = excluded.created_at,
                    filename = excluded.filename,
                    source = excluded.source,
                    data_json = excluded.data_json,
                    original_json = excluded.original_json
                """,
                (
                    user_id,
                    utc_now(),
                    filename,
                    source,
                    json.dumps(data, separators=(",", ":")),
                    json.dumps(original, separators=(",", ":")),
                ),
            )

    def get_stars_draft(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stars_drafts WHERE user_id = ?", (user_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
            original = json.loads(row["original_json"])
        except (TypeError, ValueError):
            return None
        return {
            "created_at": str(row["created_at"]),
            "filename": row["filename"],
            "source": row["source"],
            "data": data,
            "original": original,
        }

    def clear_stars_draft(self, user_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM stars_drafts WHERE user_id = ?", (user_id,)
            )
        return cursor.rowcount > 0

    # ---------------------------------------------------- catalogue cache

    def get_catalogue_meta(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM catalogue_meta WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        try:
            catalogues = json.loads(row["data_json"])
        except (TypeError, ValueError):
            catalogues = []
        return {
            "checked_at": str(row["checked_at"]),
            "current_catoid": row["current_catoid"],
            "current_label": row["current_label"],
            "catalogues": catalogues,
        }

    def save_catalogue_meta(
        self,
        *,
        current_catoid: int | None,
        current_label: str | None,
        catalogues: list[dict[str, Any]],
        checked_at: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO catalogue_meta
                    (id, checked_at, current_catoid, current_label, data_json)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    checked_at = excluded.checked_at,
                    current_catoid = excluded.current_catoid,
                    current_label = excluded.current_label,
                    data_json = excluded.data_json
                """,
                (
                    checked_at or utc_now(),
                    current_catoid,
                    current_label,
                    json.dumps(catalogues, separators=(",", ":")),
                ),
            )

    def catalogue_reference_counts(self) -> dict[str, int]:
        """Return compact Root-portal counts for imported reference pages."""

        with self._connect() as conn:
            programs = int(
                conn.execute("SELECT COUNT(*) FROM catalogue_programs").fetchone()[0]
            )
            course_row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       COALESCE(SUM(CASE WHEN needs_review = 1 THEN 1 ELSE 0 END), 0)
                FROM course_catalog
                """
            ).fetchone()
        return {
            "program_pages": programs,
            "course_pages": int(course_row[0]),
            "course_review": int(course_row[1]),
        }

    def get_cached_program(
        self, catoid: int, poid: int
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM catalogue_programs WHERE catoid = ? AND poid = ?",
                (catoid, poid),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except (TypeError, ValueError):
            return None
        return {
            "catoid": int(row["catoid"]),
            "poid": int(row["poid"]),
            "title": row["title"],
            "fetched_at": str(row["fetched_at"]),
            "data": data,
        }

    def save_cached_program(
        self, catoid: int, poid: int, *, title: str | None, data: dict[str, Any]
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO catalogue_programs
                    (catoid, poid, title, fetched_at, data_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(catoid, poid) DO UPDATE SET
                    title = excluded.title,
                    fetched_at = excluded.fetched_at,
                    data_json = excluded.data_json
                """,
                (
                    catoid,
                    poid,
                    title,
                    utc_now(),
                    json.dumps(data, separators=(",", ":")),
                ),
            )

    # ------------------------------------------ offline course catalogue

    @staticmethod
    def _validated_course_catalog_catoid(catoid: int) -> int:
        if (
            isinstance(catoid, bool)
            or not isinstance(catoid, int)
            or not 0 < catoid <= COURSE_CATALOG_MAX_CATOID
        ):
            raise ValueError("catoid must be a positive integer.")
        return catoid

    @staticmethod
    def _course_catalog_text(
        value: Any,
        *,
        field: str,
        maximum: int,
        required: bool = False,
    ) -> str | None:
        if value is None:
            if required:
                raise ValueError(f"{field} is required.")
            return None
        normalized = re.sub(r"\s+", " ", str(value)).strip()
        if required and not normalized:
            raise ValueError(f"{field} is required.")
        if len(normalized) > maximum:
            raise ValueError(f"{field} must be at most {maximum} characters.")
        return normalized

    @staticmethod
    def _course_catalog_verified_at(value: Any) -> str | None:
        if value is None or not str(value).strip():
            return None
        normalized = re.sub(r"\s+", " ", str(value)).strip()
        if len(normalized) > 64:
            raise ValueError("verified_at must be at most 64 characters.")
        try:
            datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                "verified_at must be an ISO-8601 date or datetime."
            ) from exc
        return normalized

    def save_course_catalog_record(
        self,
        catoid: int,
        catalogue_label: str,
        record: dict[str, Any],
        source_url: str,
        source_hash: str,
        verified_at: str | None,
    ) -> None:
        """Persist one compact record produced from saved catalogue HTML.

        The original HTML is deliberately not accepted or stored.  A record
        is considered verified only when all exact-only flags are internally
        consistent; inconsistent claims are downgraded to review-required
        coverage rather than becoming prerequisite facts.
        """

        catoid = self._validated_course_catalog_catoid(catoid)
        if not isinstance(record, dict):
            raise ValueError("record must be an object.")
        label = self._course_catalog_text(
            catalogue_label,
            field="catalogue_label",
            maximum=COURSE_CATALOG_MAX_LABEL_CHARS,
            required=True,
        )
        assert label is not None
        course_code = normalize_catalog_course_code(record.get("course_code"))
        title = self._course_catalog_text(
            record.get("title"),
            field="record.title",
            maximum=COURSE_CATALOG_MAX_TITLE_CHARS,
        )
        if title == "":
            title = None
        raw_text = self._course_catalog_text(
            record.get("raw_prerequisite_text"),
            field="record.raw_prerequisite_text",
            maximum=COURSE_CATALOG_MAX_RAW_PREREQUISITE_CHARS,
        )
        issue = self._course_catalog_text(
            record.get("issue"),
            field="record.issue",
            maximum=COURSE_CATALOG_MAX_ISSUE_CHARS,
        )
        if issue == "":
            issue = None
        terms_offered = self._course_catalog_text(
            record.get("terms_offered"),
            field="record.terms_offered",
            maximum=COURSE_CATALOG_MAX_TERMS_OFFERED_CHARS,
        )
        if terms_offered == "":
            terms_offered = None
        normalized_source_url = self._course_catalog_text(
            source_url,
            field="source_url",
            maximum=COURSE_CATALOG_MAX_SOURCE_URL_CHARS,
            required=True,
        )
        assert normalized_source_url is not None
        source_label = self._course_catalog_text(
            record.get("source")
            or (
                f"USC Catalogue {label} (catoid {catoid}); "
                f"{normalized_source_url}"
            ),
            field="record.source",
            maximum=COURSE_CATALOG_MAX_SOURCE_LABEL_CHARS,
            required=True,
        )
        assert source_label is not None

        normalized_hash = str(source_hash or "").strip().lower()
        if _SHA256_RE.fullmatch(normalized_hash) is None:
            raise ValueError("source_hash must be a SHA-256 hex digest.")
        normalized_verified_at = self._course_catalog_verified_at(verified_at)

        raw_units = record.get("units")
        units: float | None
        if raw_units is None or raw_units == "":
            units = None
        else:
            if isinstance(raw_units, bool):
                raise ValueError("record.units must be a number between 0 and 24.")
            try:
                units = float(raw_units)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "record.units must be a number between 0 and 24."
                ) from exc
            if not math.isfinite(units) or not 0 < units <= 24:
                raise ValueError("record.units must be a number between 0 and 24.")

        has_prerequisites = "prerequisites" in record
        raw_prerequisites = record.get("prerequisites")
        if raw_prerequisites is None and has_prerequisites:
            raw_prerequisites = []
        if not has_prerequisites:
            prerequisite_values: list[Any] = []
        elif isinstance(raw_prerequisites, (str, bytes)):
            raise ValueError("record.prerequisites must be a list of course codes.")
        else:
            try:
                prerequisite_values = list(raw_prerequisites or [])
            except TypeError as exc:
                raise ValueError(
                    "record.prerequisites must be a list of course codes."
                ) from exc
        if len(prerequisite_values) > COURSE_CATALOG_MAX_PREREQUISITES:
            raise ValueError(
                "record.prerequisites exceeds the "
                f"{COURSE_CATALOG_MAX_PREREQUISITES}-course limit."
            )
        prerequisites: list[str] = []
        for value in prerequisite_values:
            prerequisite = normalize_catalog_course_code(value)
            if prerequisite == course_code:
                raise ValueError("A course cannot be its own prerequisite.")
            if prerequisite not in prerequisites:
                prerequisites.append(prerequisite)

        verified = bool(
            record.get("verified") is True
            and record.get("needs_review") is False
            and issue is None
            and has_prerequisites
        )
        needs_review = not verified
        if not verified:
            # Never retain a dependency list from an unverified record.  The
            # bounded raw field and issue remain available for human review.
            prerequisites = []
            if issue is None:
                issue = "The stored prerequisite record is not marked verified."

        imported_at = utc_now()
        normalized_values: tuple[Any, ...] = (
            label,
            title,
            units,
            raw_text,
            json.dumps(prerequisites, separators=(",", ":")),
            int(verified),
            int(needs_review),
            issue,
            terms_offered,
            normalized_source_url,
            source_label,
            normalized_hash,
            normalized_verified_at,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO course_catalog
                    (catoid, course_code, catalogue_label, title, units,
                     raw_prerequisite_text, prerequisites_json, verified,
                     needs_review, issue, terms_offered, source_url, source_label,
                     source_hash, verified_at, imported_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(catoid, course_code) DO UPDATE SET
                    catalogue_label = excluded.catalogue_label,
                    title = excluded.title,
                    units = excluded.units,
                    raw_prerequisite_text = excluded.raw_prerequisite_text,
                    prerequisites_json = excluded.prerequisites_json,
                    verified = excluded.verified,
                    needs_review = excluded.needs_review,
                    issue = excluded.issue,
                    terms_offered = excluded.terms_offered,
                    source_url = excluded.source_url,
                    source_label = excluded.source_label,
                    source_hash = excluded.source_hash,
                    verified_at = excluded.verified_at,
                    imported_at = excluded.imported_at
                """,
                (catoid, course_code, *normalized_values, imported_at),
            )
            # Prerequisite evidence changes the meaning of every term-level
            # plan, independently of which user originally built it.
            conn.execute(
                """
                UPDATE plan_scenarios
                SET stale_at = COALESCE(stale_at, ?), updated_at = ?
                WHERE status = 'complete' AND stale_at IS NULL
                """,
                (imported_at, imported_at),
            )

    def get_course_catalog_records(
        self,
        catoid: int,
        codes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return solver-compatible records for exactly one catalogue."""

        catoid = self._validated_course_catalog_catoid(catoid)
        params: list[Any] = [catoid]
        code_clause = ""
        if codes is not None:
            if len(codes) > COURSE_CATALOG_MAX_CODES_QUERY:
                raise ValueError(
                    f"codes may contain at most {COURSE_CATALOG_MAX_CODES_QUERY} items."
                )
            normalized_codes = list(
                dict.fromkeys(normalize_catalog_course_code(code) for code in codes)
            )
            if not normalized_codes:
                return []
            placeholders = ",".join("?" for _ in normalized_codes)
            code_clause = f"AND course_code IN ({placeholders})"
            params.extend(normalized_codes)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM course_catalog
                WHERE catoid = ? {code_clause}
                ORDER BY course_code ASC
                """,
                params,
            ).fetchall()

        records: list[dict[str, Any]] = []
        for row in rows:
            decode_issue: str | None = None
            try:
                decoded = json.loads(row["prerequisites_json"] or "[]")
            except (TypeError, ValueError):
                decoded = []
                decode_issue = "Stored prerequisite data could not be decoded."
            if not isinstance(decoded, list):
                decoded = []
                decode_issue = "Stored prerequisite data could not be decoded."
            prerequisites = [str(value) for value in decoded]
            verified = bool(row["verified"]) and decode_issue is None
            issue = decode_issue or row["issue"]
            records.append(
                {
                    "catoid": int(row["catoid"]),
                    "catalogue_label": str(row["catalogue_label"]),
                    "course_code": str(row["course_code"]),
                    "title": row["title"],
                    "units": (
                        float(row["units"]) if row["units"] is not None else None
                    ),
                    "raw_prerequisite_text": row["raw_prerequisite_text"],
                    "prerequisites": prerequisites if verified else [],
                    "verified": verified,
                    "needs_review": bool(row["needs_review"]) or not verified,
                    "issue": issue,
                    "terms_offered": (
                        row["terms_offered"]
                        if "terms_offered" in row.keys()
                        else None
                    ),
                    "source": str(row["source_label"]),
                    "source_url": str(row["source_url"]),
                    "source_hash": str(row["source_hash"]),
                    "verified_at": row["verified_at"],
                    "imported_at": str(row["imported_at"]),
                }
            )
        return records

    def course_catalog_dataset_version(
        self, catoid: int
    ) -> dict[str, Any] | None:
        """Return a compact version derived only from one catalogue's rows."""

        catoid = self._validated_course_catalog_catoid(catoid)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT course_code, source_hash, imported_at
                FROM course_catalog
                WHERE catoid = ?
                ORDER BY course_code ASC
                """,
                (catoid,),
            ).fetchall()
        if not rows:
            return None
        digest = hashlib.sha256()
        for row in rows:
            digest.update(str(row["course_code"]).encode("utf-8"))
            digest.update(b"\0")
            digest.update(str(row["source_hash"]).encode("ascii"))
            digest.update(b"\n")
        return {
            "catoid": catoid,
            "count": len(rows),
            "latest_imported_at": max(str(row["imported_at"]) for row in rows),
            "source_hash": digest.hexdigest(),
        }

    # ------------------------------------------------------ plan persistence

    def save_plan_profile(
        self,
        user_id: int,
        *,
        target_term: int | None,
        priority: str,
        max_units: int,
        min_units: int,
        summer_preference: str,
        preferences: dict[str, Any] | None = None,
    ) -> None:
        """Save the user's lightweight, resumable planning preferences."""
        now = utc_now()
        preferences_json = json.dumps(
            preferences or {}, sort_keys=True, separators=(",", ":")
        )
        target_term = int(target_term) if target_term is not None else None
        priority = str(priority)
        max_units = int(max_units)
        min_units = int(min_units)
        summer_preference = str(summer_preference)
        planner_values = (
            target_term,
            priority,
            max_units,
            min_units,
            summer_preference,
            planner_semantic_preferences(preferences or {}),
        )
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM plan_profiles WHERE user_id = ?", (user_id,)
            ).fetchone()
            planner_changed = existing is not None
            semantic_values = (
                target_term,
                priority,
                max_units,
                min_units,
                summer_preference,
                preferences_json,
            )
            if existing is not None:
                try:
                    existing_preferences_data = json.loads(
                        existing["preferences_json"] or "{}"
                    )
                    existing_preferences = json.dumps(
                        existing_preferences_data,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                except (TypeError, ValueError):
                    existing_preferences_data = {}
                    existing_preferences = str(existing["preferences_json"] or "")
                existing_values = (
                    (
                        int(existing["target_term"])
                        if existing["target_term"] is not None
                        else None
                    ),
                    str(existing["priority"]),
                    int(existing["max_units"]),
                    int(existing["min_units"]),
                    str(existing["summer_preference"]),
                    existing_preferences,
                )
                existing_planner_values = (
                    (
                        int(existing["target_term"])
                        if existing["target_term"] is not None
                        else None
                    ),
                    str(existing["priority"]),
                    int(existing["max_units"]),
                    int(existing["min_units"]),
                    str(existing["summer_preference"]),
                    planner_semantic_preferences(existing_preferences_data),
                )
                planner_changed = existing_planner_values != planner_values
                if existing_values == semantic_values:
                    # A repeated form submission must not invalidate a cached
                    # plan or manufacture a new profile version.
                    return
            conn.execute(
                """
                INSERT INTO plan_profiles
                    (user_id, target_term, priority, max_units, min_units,
                     summer_preference, preferences_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    target_term = excluded.target_term,
                    priority = excluded.priority,
                    max_units = excluded.max_units,
                    min_units = excluded.min_units,
                    summer_preference = excluded.summer_preference,
                    preferences_json = excluded.preferences_json,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    target_term,
                    priority,
                    max_units,
                    min_units,
                    summer_preference,
                    preferences_json,
                    now,
                ),
            )
            if existing is not None and planner_changed:
                conn.execute(
                    """
                    UPDATE plan_scenarios
                    SET stale_at = COALESCE(stale_at, ?), updated_at = ?
                    WHERE user_id = ? AND status = 'complete'
                      AND stale_at IS NULL
                    """,
                    (now, now, user_id),
                )

    def get_plan_profile(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plan_profiles WHERE user_id = ?", (user_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            preferences = json.loads(row["preferences_json"] or "{}")
        except (TypeError, ValueError):
            preferences = {}
        return {
            "user_id": int(row["user_id"]),
            "target_term": (
                int(row["target_term"]) if row["target_term"] is not None else None
            ),
            "priority": str(row["priority"]),
            "max_units": int(row["max_units"]),
            "min_units": int(row["min_units"]),
            "summer_preference": str(row["summer_preference"]),
            "preferences": preferences if isinstance(preferences, dict) else {},
            "updated_at": str(row["updated_at"]),
        }

    def get_rmp_cache(self, cache_key: str) -> dict[str, Any] | None:
        """Return a non-expired Rate My Professors cache row, or None."""
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT cache_key, query_name, school_id, payload_json,
                       fetched_at, expires_at
                FROM rmp_cache
                WHERE cache_key = ? AND expires_at > ?
                """,
                (cache_key, now),
            ).fetchone()
        if row is None:
            return None
        return {
            "cache_key": row["cache_key"],
            "query_name": row["query_name"],
            "school_id": row["school_id"],
            "payload_json": row["payload_json"],
            "fetched_at": row["fetched_at"],
            "expires_at": row["expires_at"],
        }

    def put_rmp_cache(
        self,
        *,
        cache_key: str,
        query_name: str,
        school_id: str,
        payload_json: str,
        fetched_at: str,
        expires_at: str,
    ) -> None:
        """Upsert one Rate My Professors cache entry."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rmp_cache (
                    cache_key, query_name, school_id, payload_json,
                    fetched_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    query_name = excluded.query_name,
                    school_id = excluded.school_id,
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
                """,
                (
                    cache_key,
                    query_name,
                    school_id,
                    payload_json,
                    fetched_at,
                    expires_at,
                ),
            )

    def purge_expired_rmp_cache(self) -> int:
        """Delete expired Rate My Professors cache rows. Returns count removed."""
        now = utc_now()
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM rmp_cache WHERE expires_at <= ?",
                (now,),
            )
        return int(cursor.rowcount)

    def save_plan_scenario(
        self,
        user_id: int,
        *,
        name: str,
        input_hash: str,
        status: str,
        result: dict[str, Any],
        confidence_summary: str | None = None,
        warnings: list[dict[str, Any] | str] | None = None,
        data_versions: dict[str, Any] | None = None,
    ) -> int:
        now = utc_now()
        result_scenarios = result.get("scenarios") if isinstance(result, dict) else []
        first_scenario = (
            result_scenarios[0]
            if isinstance(result_scenarios, list)
            and result_scenarios
            and isinstance(result_scenarios[0], dict)
            else {}
        )
        selected_scenario_key = str(
            first_scenario.get("slug")
            or first_scenario.get("name")
            or "recommended"
        ).strip().lower()[:80]
        if not selected_scenario_key:
            selected_scenario_key = "recommended"
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO plan_scenarios
                    (user_id, name, input_hash, status, result_json,
                     confidence_summary, warnings_json, data_versions_json,
                     created_at, updated_at, selected_scenario_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    name,
                    input_hash,
                    status,
                    json.dumps(result, separators=(",", ":")),
                    confidence_summary,
                    json.dumps(warnings or [], separators=(",", ":")),
                    json.dumps(data_versions or {}, separators=(",", ":")),
                    now,
                    now,
                    selected_scenario_key,
                ),
            )
            return int(cursor.lastrowid)

    def select_plan_scenario(
        self, scenario_id: int, user_id: int, scenario_key: str
    ) -> bool:
        """Persist the user's chosen inner scenario for one owned plan."""
        clean_key = str(scenario_key or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9 _-]{0,79}", clean_key):
            raise ValueError("Invalid plan scenario key.")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE plan_scenarios
                SET selected_scenario_key = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (clean_key, utc_now(), int(scenario_id), int(user_id)),
            )
        return cursor.rowcount > 0

    @staticmethod
    def _row_to_plan_scenario(row: sqlite3.Row) -> dict[str, Any] | None:
        try:
            result = json.loads(row["result_json"] or "{}")
            warnings = json.loads(row["warnings_json"] or "[]")
            data_versions = json.loads(row["data_versions_json"] or "{}")
        except (TypeError, ValueError):
            return None
        return {
            "id": int(row["id"]),
            "user_id": int(row["user_id"]),
            "name": str(row["name"]),
            "input_hash": str(row["input_hash"]),
            "status": str(row["status"]),
            "result": result if isinstance(result, dict) else {},
            "confidence_summary": row["confidence_summary"],
            "warnings": warnings if isinstance(warnings, list) else [],
            "data_versions": (
                data_versions if isinstance(data_versions, dict) else {}
            ),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "stale_at": row["stale_at"],
            "selected_scenario_key": str(
                row["selected_scenario_key"] or "recommended"
            ),
        }

    def get_plan_scenario(
        self, scenario_id: int, user_id: int
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plan_scenarios WHERE id = ? AND user_id = ?",
                (scenario_id, user_id),
            ).fetchone()
        return self._row_to_plan_scenario(row) if row is not None else None

    def latest_plan_scenario(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM plan_scenarios
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return self._row_to_plan_scenario(row) if row is not None else None

    def find_plan_scenario_by_hash(
        self, user_id: int, input_hash: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM plan_scenarios
                WHERE user_id = ? AND input_hash = ?
                  AND status = 'complete' AND stale_at IS NULL
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (user_id, input_hash),
            ).fetchone()
        return self._row_to_plan_scenario(row) if row is not None else None

    def create_planner_job(self, user_id: int, input_hash: str) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO planner_jobs
                    (user_id, input_hash, status, requested_at)
                VALUES (?, ?, 'pending', ?)
                """,
                (user_id, input_hash, utc_now()),
            )
            return int(cursor.lastrowid)

    def start_planner_job(self, job_id: int, user_id: int) -> bool:
        """Atomically claim a pending job; only one solver runs at a time.

        ``BEGIN IMMEDIATE`` takes SQLite's write reservation before inspecting
        the global running-job state, so two web workers cannot both pass the
        availability check.  Abandoned claims are failed after a bounded lease
        so a crashed worker cannot block planning forever.
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        lease_cutoff = (
            now_dt - timedelta(seconds=PLANNER_JOB_LEASE_SECONDS)
        ).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE planner_jobs
                SET status = 'failed', completed_at = ?, error_summary = ?
                WHERE status = 'running'
                  AND (
                    started_at IS NULL
                    OR julianday(started_at) IS NULL
                    OR julianday(started_at) <= julianday(?)
                  )
                """,
                (now, PLANNER_JOB_LEASE_EXPIRED, lease_cutoff),
            )
            running = conn.execute(
                "SELECT 1 FROM planner_jobs WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if running is not None:
                return False
            cursor = conn.execute(
                """
                UPDATE planner_jobs
                SET status = 'running', started_at = ?
                WHERE id = ? AND user_id = ? AND status = 'pending'
                """,
                (now, job_id, user_id),
            )
            return cursor.rowcount == 1

    def finish_planner_job(
        self,
        job_id: int,
        user_id: int,
        *,
        scenario_id: int | None = None,
        error_summary: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE planner_jobs
                SET status = ?, completed_at = ?, result_scenario_id = ?,
                    error_summary = ?
                WHERE id = ? AND user_id = ?
                  AND status IN ('pending', 'running')
                """,
                (
                    "failed" if error_summary else "complete",
                    utc_now(),
                    scenario_id,
                    error_summary,
                    job_id,
                    user_id,
                ),
            )

    # --------------------------------------------------- offering evidence

    def save_course_offering(
        self,
        *,
        course_code: str,
        term_code: int,
        season: str,
        year: int,
        offered: bool,
        section_count: int = 0,
        instructors: list[str] | None = None,
        schedules: list[str] | None = None,
        has_d_clearance: bool = False,
        units: str | None = None,
        source_url: str | None = None,
        import_complete: bool = False,
    ) -> None:
        """Upsert one normalized observation from the USC schedule adapter."""
        code = " ".join(course_code.upper().replace("-", " ").split())
        captured_at = utc_now()
        normalized_values = (
            str(season),
            int(year),
            int(offered),
            max(0, int(section_count)),
            json.dumps(instructors or [], separators=(",", ":")),
            json.dumps(schedules or [], separators=(",", ":")),
            int(has_d_clearance),
            units,
            source_url,
            int(import_complete),
        )
        with self._connect() as conn:
            materially_changed = True
            existing = conn.execute(
                """
                SELECT season, year, offered, section_count, instructors_json,
                       schedule_json, has_d_clearance, units, source_url,
                       import_complete
                FROM course_offerings
                WHERE course_code = ? AND term_code = ?
                """,
                (code, term_code),
            ).fetchone()
            if existing is not None:
                existing_values = (
                    str(existing["season"]),
                    int(existing["year"]),
                    int(existing["offered"]),
                    int(existing["section_count"]),
                    str(existing["instructors_json"]),
                    str(existing["schedule_json"]),
                    int(existing["has_d_clearance"]),
                    existing["units"],
                    existing["source_url"],
                    int(existing["import_complete"]),
                )
                materially_changed = existing_values != normalized_values
            conn.execute(
                """
                INSERT INTO course_offerings
                    (course_code, term_code, season, year, offered,
                     section_count, instructors_json, schedule_json,
                     has_d_clearance, units, source_url, captured_at,
                     import_complete)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(course_code, term_code) DO UPDATE SET
                    season = excluded.season,
                    year = excluded.year,
                    offered = excluded.offered,
                    section_count = excluded.section_count,
                    instructors_json = excluded.instructors_json,
                    schedule_json = excluded.schedule_json,
                    has_d_clearance = excluded.has_d_clearance,
                    units = excluded.units,
                    source_url = excluded.source_url,
                    captured_at = excluded.captured_at,
                    import_complete = excluded.import_complete
                """,
                (
                    code,
                    term_code,
                    *normalized_values[:-1],
                    captured_at,
                    normalized_values[-1],
                ),
            )
            # A successful refresh advances the planner's 14-day freshness
            # window even when the observed fields are identical.  That can
            # change exact-term confidence, so it invalidates cached plans just
            # like an insertion or material data change does.
            if materially_changed or import_complete:
                conn.execute(
                    """
                    UPDATE plan_scenarios
                    SET stale_at = COALESCE(stale_at, ?), updated_at = ?
                    WHERE status = 'complete' AND stale_at IS NULL
                    """,
                    (captured_at, captured_at),
                )

    def get_course_offerings(
        self, course_codes: list[str] | None = None
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if course_codes:
            normalized = [
                " ".join(code.upper().replace("-", " ").split())
                for code in course_codes
            ]
            placeholders = ",".join("?" for _ in normalized)
            where = f"WHERE course_code IN ({placeholders})"
            params.extend(normalized)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM course_offerings
                {where}
                ORDER BY term_code ASC, course_code ASC
                """,
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                instructors = json.loads(row["instructors_json"] or "[]")
                schedules = json.loads(row["schedule_json"] or "[]")
            except (TypeError, ValueError):
                instructors, schedules = [], []
            result.append({
                "course_code": str(row["course_code"]),
                "term_code": int(row["term_code"]),
                "season": str(row["season"]),
                "year": int(row["year"]),
                "offered": bool(row["offered"]),
                "section_count": int(row["section_count"]),
                "instructors": instructors,
                "schedules": schedules,
                "has_d_clearance": bool(row["has_d_clearance"]),
                "units": row["units"],
                "source_url": row["source_url"],
                "captured_at": str(row["captured_at"]),
                "import_complete": bool(row["import_complete"]),
            })
        return result

    # ----------------------------------------------------------- row helpers

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> User:
        keys = row.keys()
        status = (
            str(row["approval_status"])
            if "approval_status" in keys and row["approval_status"]
            else APPROVAL_APPROVED
        )
        if status not in APPROVAL_STATUSES:
            status = APPROVAL_APPROVED
        level = (
            str(row["permission_level"])
            if "permission_level" in keys and row["permission_level"]
            else PERMISSION_BASIC
        )
        if level not in PERMISSION_LEVELS:
            level = PERMISSION_BASIC
        return User(
            id=int(row["id"]),
            username=str(row["username"]),
            is_admin=bool(row["is_admin"]),
            is_disabled=bool(row["is_disabled"]),
            approval_status=status,
            ntfy_topic=str(row["ntfy_topic"]),
            alert_email=str(row["alert_email"]) if "alert_email" in keys else "",
            email_verified=(
                bool(row["email_verified"]) if "email_verified" in keys else False
            ),
            reminder_interval_seconds=int(row["reminder_interval_seconds"]),
            created_at=str(row["created_at"]),
            last_login_at=row["last_login_at"],
            permission_level=level,
            course_limit=(
                int(row["course_limit"])
                if "course_limit" in keys else DEFAULT_COURSE_LIMIT
            ),
            watch_count=int(row["watch_count"]) if "watch_count" in keys else 0,
            is_root_admin=(
                bool(row["is_root_admin"]) if "is_root_admin" in keys else False
            ),
            disable_plan=(
                bool(row["disable_plan"]) if "disable_plan" in keys else False
            ),
            disable_explore=(
                bool(row["disable_explore"]) if "disable_explore" in keys else False
            ),
            disable_schedule=(
                bool(row["disable_schedule"]) if "disable_schedule" in keys else False
            ),
        )

    def _row_to_tracked(self, row: sqlite3.Row) -> TrackedSection:
        keys = row.keys()
        return TrackedSection(
            id=int(row["id"]),
            term_code=int(row["term_code"]),
            course_code=str(row["course_code"]),
            section_id=str(row["section_id"]),
            course_name=row["course_name"],
            registered_seats=row["registered_seats"],
            total_seats=row["total_seats"],
            is_cancelled=(
                None if row["is_cancelled"] is None else bool(row["is_cancelled"])
            ),
            is_open=None if row["is_open"] is None else bool(row["is_open"]),
            has_d_clearance=(
                None
                if row["has_d_clearance"] is None
                else bool(row["has_d_clearance"])
            ),
            last_checked=self._last_checked(int(row["id"]), row["last_checked"]),
            instructors=(
                _instructors_from_json(row["instructors_json"])
                if "instructors_json" in keys
                else []
            ),
            schedule_text=(
                sanitize_schedule_text(row["schedule_text"])
                if "schedule_text" in keys
                else ""
            ),
        )

    def _row_to_watch_view(self, row: sqlite3.Row) -> WatchView:
        keys = row.keys()
        return WatchView(
            id=int(row["id"]),
            user_id=int(row["user_id"]),
            paused=bool(row["paused"]),
            priority=bool(row["priority"]) if "priority" in keys else False,
            alert_on_d_clearance_removal=(
                bool(row["alert_on_d_clearance_removal"])
                if "alert_on_d_clearance_removal" in keys
                else False
            ),
            created_at=str(row["created_at"]),
            last_notified_open=row["last_notified_open"],
            section_ref=int(row["section_ref"]),
            term_code=int(row["term_code"]),
            course_code=str(row["course_code"]),
            section_id=str(row["section_id"]),
            course_name=row["course_name"],
            registered_seats=row["registered_seats"],
            total_seats=row["total_seats"],
            is_cancelled=(
                None if row["is_cancelled"] is None else bool(row["is_cancelled"])
            ),
            is_open=None if row["is_open"] is None else bool(row["is_open"]),
            has_d_clearance=(
                None
                if row["has_d_clearance"] is None
                else bool(row["has_d_clearance"])
            ),
            last_checked=self._last_checked(
                int(row["section_ref"]), row["last_checked"]
            ),
            instructors=(
                _instructors_from_json(row["instructors_json"])
                if "instructors_json" in keys
                else []
            ),
            schedule_text=(
                sanitize_schedule_text(row["schedule_text"])
                if "schedule_text" in keys
                else ""
            ),
            custom_subject=(
                row["watch_custom_subject"]
                if "watch_custom_subject" in keys
                else None
            ),
            custom_body=(
                row["watch_custom_body"] if "watch_custom_body" in keys else None
            ),
            course_custom_subject=(
                str(row["course_custom_subject"] or "")
                if "course_custom_subject" in keys
                else ""
            ),
            course_custom_body=(
                str(row["course_custom_body"] or "")
                if "course_custom_body" in keys
                else ""
            ),
            unlisted=bool(row["unlisted"]) if "unlisted" in keys else False,
        )


def plan_notification(
    last_notified_open: str | None,
    reminder_interval_seconds: int,
    now: datetime | None = None,
) -> str | None:
    """Decide what to send for a watch on a currently-open section.

    Returns "open" for the initial alert, "reminder" when the reminder
    interval has elapsed, or None. `last_notified_open` is cleared whenever
    the section fills, so a NULL value always means the alarm is armed.
    """
    if not last_notified_open:
        return "open"
    if reminder_interval_seconds <= 0:
        return None
    try:
        last = datetime.fromisoformat(last_notified_open)
    except ValueError:
        return "reminder"
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    elapsed = ((now or datetime.now(timezone.utc)) - last).total_seconds()
    return "reminder" if elapsed >= reminder_interval_seconds else None
