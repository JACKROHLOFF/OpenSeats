"""Flask web UI: multi-user seat watches plus an admin portal."""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import copy
from datetime import datetime, timezone
from functools import wraps
from itertools import groupby
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

from usc_alarm.guardian import Guardian
from usc_alarm.memory import release_free_memory
from usc_alarm.notify import AlertDelivery
from usc_alarm.poller import Poller
from usc_alarm.storage import (
    APPROVAL_APPROVED,
    APPROVAL_INFO_REQUESTED,
    APPROVAL_REJECTED,
    BASIC_SECTION_LIMIT,
    EXPANDED_SECTION_LIMIT,
    INVITE_TTL_DAYS,
    MAX_SECTION_LIMIT,
    OTP_TTL_SECONDS,
    PERMISSION_EXPANDED,
    PERMISSION_LEVELS,
    SECTION_LIMIT_UNLIMITED,
    Storage,
    utc_now,
)
from usc_alarm import catalogue as catalogue_mod
from usc_alarm import catalogue_imports
from usc_alarm import (
    audit_log, degree_compare, diagnostics, server_host, source_snapshot,
    stars_parser, updater,
)
from usc_alarm.catalogue import CatalogueClient, CatalogueError
from usc_alarm.rmp import RmpClient, RmpLookupError
from usc_alarm.planner.sections import (
    instructor_rating_rows,
    rank_published_sections,
)
from usc_alarm.usc_api import (
    USCAPIError,
    USCClient,
    USCCourseNotFound,
    filter_sections,
    normalize_course_code,
    page_section,
    page_sections,
)

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"

# New-section watches cost one shared USC request per course per poll; cap
# them for limited accounts so the e2-micro poll loop stays short.
MAX_COURSE_WATCHES = 25

USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 8

LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 10

# STARS uploads are small; cap generously to reject anything unreasonable.
MAX_STARS_UPLOAD_BYTES = 8 * 1024 * 1024
# Re-check the catalogue year list at most this often (seconds).


def _parse_int(raw: str | None, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _load_secret_key(data_dir: Path) -> str:
    env_key = os.environ.get("FLASK_SECRET_KEY")
    if env_key:
        return env_key
    key_file = data_dir / "secret_key"
    if key_file.exists():
        return key_file.read_text().strip()
    key = secrets.token_hex(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(key)
    key_file.chmod(0o600)
    return key


def _relative_time(iso: str | None) -> str:
    if not iso:
        return "never"
    try:
        then = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    seconds = (datetime.now(timezone.utc) - then).total_seconds()
    if seconds < 0:
        seconds = 0
    if seconds < 10:
        return "just now"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _plain_error(message: str) -> str:
    """Shorten a raw network error for the activity list. Logs keep it whole."""
    match = re.search(r"(?:Failed after \d+ attempts?: )?HTTPS?ConnectionPool\(", message)
    if not match:
        return message
    timed_out = "timed out" in message[match.start():].lower()
    reason = "USC took too long to answer" if timed_out else "couldn't reach USC"
    return message[:match.start()] + reason


def _group_watches_by_course(watches) -> list[dict]:
    """Group a user's watches by (term_code, course_code) for the dashboard."""
    groups: list[dict] = []
    for (term_code, course_code), items in groupby(
        watches, key=lambda w: (w.term_code, w.course_code)
    ):
        rows = list(items)
        groups.append(
            {
                "term_code": term_code,
                "course_code": course_code,
                "course_name": rows[0].course_name,
                "watches": rows,
                "course_custom_subject": rows[0].course_custom_subject,
                "course_custom_body": rows[0].course_custom_body,
                "has_course_custom": bool(
                    rows[0].course_custom_subject or rows[0].course_custom_body
                ),
            }
        )
    return groups


class LoginRateLimiter:
    """Tiny in-memory sliding-window limiter for login attempts."""

    def __init__(
        self,
        max_attempts: int = LOGIN_MAX_ATTEMPTS,
        window: int = LOGIN_WINDOW_SECONDS,
    ) -> None:
        self.max_attempts = max_attempts
        self.window = window
        self._attempts: dict[str, list[float]] = {}
        self._last_sweep = 0.0

    def _prune_key(self, key: str, now: float) -> list[float]:
        attempts = [
            t for t in self._attempts.get(key, []) if now - t < self.window
        ]
        if attempts:
            self._attempts[key] = attempts
        else:
            self._attempts.pop(key, None)
        return attempts

    def _sweep_expired(self, now: float) -> None:
        # Occasional full sweep so abandoned IPs don't linger forever.
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        for key in list(self._attempts):
            self._prune_key(key, now)

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        self._sweep_expired(now)
        attempts = self._prune_key(key, now)
        return len(attempts) >= self.max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._sweep_expired(now)
        attempts = self._prune_key(key, now)
        attempts.append(now)
        self._attempts[key] = attempts

    def reset(self, key: str) -> None:
        self._attempts.pop(key, None)


NOT_FOUND_PAGE = (
    '<!doctype html><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    "<title>Page not found</title>"
    '<p style="font:16px/1.5 system-ui,sans-serif;margin:4rem auto;max-width:28rem;padding:0 1rem">'
    'That page doesn\'t exist. <a href="/">Go to OpenSeats</a></p>'
)
COMPRESSIBLE_MIMETYPES = frozenset({
    "text/html", "text/css", "text/plain", "text/csv",
    "application/json", "application/javascript", "image/svg+xml",
})


def _warm_up(app: Flask) -> None:
    """Compile the everyday pages now, not on someone's first visit.

    The first dashboard or sign-in page after a restart took up to 0.3 s, all
    of it compiling templates (Nov 2026 audit).
    """
    source_snapshot.at_start()
    for name in (
        "login.html", "dashboard.html", "lookup.html", "settings.html", "root.html",
    ):
        try:
            app.jinja_env.get_template(name)
        except Exception:  # a broken page reports itself when it is opened
            logging.getLogger(__name__).debug("Warm-up skipped %s", name)
    release_free_memory()


def create_app(
    storage: Storage | None = None,
    poller: Poller | None = None,
    usc_client: USCClient | None = None,
    start_poller: bool = True,
) -> Flask:
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR))
    # The stylesheet is served once and cached for a year; its URL carries a
    # content hash, so a changed file is a new URL and never served stale.
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 365 * 24 * 3600
    asset_version = hashlib.sha256(
        (Path(app.static_folder) / "app.css").read_bytes()
    ).hexdigest()[:12]
    app.storage = storage or Storage()
    app.usc_client = usc_client or USCClient()
    app.catalogue = CatalogueClient(data_dir=app.storage.db_path.parent)
    app.rmp_client = RmpClient(app.storage)
    app.poller = poller or Poller(app.storage, app.usc_client)
    app.secret_key = _load_secret_key(app.storage.db_path.parent)
    # Root-admin update packages (usc-alarm.tar.gz) are capped in updater too.
    app.config["MAX_CONTENT_LENGTH"] = updater.MAX_ARCHIVE_BYTES
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    force_https = os.environ.get("FORCE_HTTPS", "").lower() in {
        "1", "true", "yes",
    } or os.environ.get("SESSION_COOKIE_SECURE", "").lower() in {
        "1", "true", "yes",
    }
    if force_https:
        app.config["SESSION_COOKIE_SECURE"] = True
        # One trusted hop (Nginx on the same host).
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # Compressed once per process: the file cannot change while we run.
    compressed_static: dict[str, bytes] = {}

    login_limiter = LoginRateLimiter()
    catalogue_import_lock = catalogue_imports.catalogue_import_lock

    def alarms_on() -> bool:
        return (
            app.storage.get_setting("hide_schedule", "0") != "1"
            and app.storage.get_setting("hide_sub_seat_alerts", "0") != "1"
        )

    app.guardian = Guardian(
        app.storage, app.poller,
        should_run=lambda: start_poller and alarms_on(),
        restart_process=updater.schedule_process_exit,
    )

    # Start polling immediately so alarms fire even if nobody visits the UI.
    if start_poller:
        updater.restore_degree_page(Path(app.storage.db_path).parent)
        server_host.prepare(Path(app.storage.db_path).parent)
        if alarms_on():
            app.poller.start()

    # ------------------------------------------------------------ helpers

    def session_user():
        """The actually signed-in account (never the impersonated target)."""
        if "user_id" not in session:
            return None
        if not hasattr(g, "_session_user"):
            g._session_user = app.storage.get_user(session["user_id"])
        return g._session_user

    def acting_as_user():
        """Target account when root is inside another user's workspace."""
        if hasattr(g, "_acting_as_user"):
            return g._acting_as_user
        g._acting_as_user = None
        actor = session_user()
        raw_id = session.get("acting_as_user_id")
        if actor is None or not actor.is_root_admin or raw_id is None:
            return None
        try:
            target_id = int(raw_id)
        except (TypeError, ValueError):
            session.pop("acting_as_user_id", None)
            return None
        if target_id == actor.id:
            session.pop("acting_as_user_id", None)
            return None
        target = app.storage.get_user(target_id)
        if target is None:
            session.pop("acting_as_user_id", None)
            return None
        g._acting_as_user = target
        return target

    def _endpoint_uses_session_user() -> bool:
        endpoint = request.endpoint or ""
        return (
            endpoint.startswith("admin")
            or endpoint.startswith("root")
            or endpoint.startswith("extension")
        )

    def current_user():
        actor = session_user()
        if actor is None:
            return None
        if _endpoint_uses_session_user():
            return actor
        return acting_as_user() or actor

    def extension_json(payload: dict[str, Any], status: int = 200):
        """Return a private, non-cacheable response for the browser extension.

        These endpoints intentionally do not enable CORS. The CoursePilot
        extension service worker has explicit coursepilot.us host permission;
        ordinary websites must not be able to read a student's session data.
        """

        response = jsonify(payload)
        response.status_code = status
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Vary"] = "Cookie"
        return response

    def extension_user():
        user = session_user()
        if user is None or user.is_disabled:
            return None
        if user.approval_status == APPROVAL_REJECTED:
            return None
        if not user.is_approved and not user.is_admin:
            return None
        return user

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = session_user()
            if user is None:
                session.clear()
                return redirect(url_for("login", next=request.path))
            if user.is_disabled:
                session.clear()
                flash("Your account has been disabled.", "error")
                return redirect(url_for("login"))
            if user.approval_status == APPROVAL_REJECTED and not user.is_admin:
                session.clear()
                flash(
                    "This account was not approved. Contact an admin if you "
                    "think that was a mistake.",
                    "error",
                )
                return redirect(url_for("login"))
            if (
                acting_as_user() is None
                and not user.is_approved
                and not user.is_admin
            ):
                if request.endpoint not in (
                    "pending_approval", "logout", "verify_email",
                    "resend_verification",
                ):
                    return redirect(url_for("pending_approval"))
            return view(*args, **kwargs)

        return wrapped

    def admin_required(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not session_user().is_admin:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    def root_admin_required(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not session_user().is_root_admin:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    def registration_allowed() -> bool:
        if app.storage.count_users() == 0:
            return True
        return app.storage.get_setting("registration_open", "1") == "1"

    def send_approval_email(user, kind: str, note: str = "") -> bool:
        """Email an approval decision. Returns True when mail went out."""
        if not user.alert_email or not app.storage.smtp_configured():
            return False
        delivery = AlertDelivery(app.storage)
        if kind == "approved":
            result = delivery.send_account_approved(
                user.alert_email, user.username
            )
        elif kind == "rejected":
            result = delivery.send_account_rejected(
                user.alert_email, user.username, note
            )
        elif kind == "info":
            result = delivery.send_account_info_request(
                user.alert_email, user.username, note
            )
        else:
            return False
        if result.success:
            return True
        app.storage.log_event(
            "error", "admin",
            f"Failed to email approval update to {user.username}: "
            f"{result.message}",
            user_id=user.id, username=user.username,
        )
        return False

    def ratings_shown() -> bool:
        return app.storage.get_setting("hide_ratings", "0") != "1"

    def client_ip() -> str:
        # Only the address our own proxy appended can be trusted; anything
        # before it in X-Forwarded-For is typed in by the visitor.
        address = request.remote_addr or "unknown"
        if address in ("127.0.0.1", "::1"):
            forwarded = request.headers.get("X-Forwarded-For", "")
            address = forwarded.rsplit(",", 1)[-1].strip() or address
        return address

    def send_verification_email(user, quiet_on_cooldown: bool = False) -> bool:
        """Issue an OTP and email it. Returns True when the email went out."""
        if not user.alert_email or not app.storage.smtp_configured():
            return False
        code = app.storage.issue_email_otp(user.id)
        if code is None:
            if not quiet_on_cooldown:
                flash(
                    "A code was sent recently. Wait a minute before requesting "
                    "another.",
                    "error",
                )
            return False
        result = AlertDelivery(app.storage).send_verification_code(
            user.alert_email, code, OTP_TTL_SECONDS // 60
        )
        if result.success:
            flash(f"We emailed a verification code to {user.alert_email}.",
                  "success")
            return True
        app.storage.log_event(
            "error", "auth",
            f"Failed to send verification code: {result.message}",
            user_id=user.id, username=user.username,
        )
        flash(f"Couldn't send the verification email: {result.message}", "error")
        return False

    # --------------------------------------------------------------- CSRF

    @app.before_request
    def bound_catalogue_import_request():
        """Apply the small HTML limit before CSRF parses multipart form data."""

        if request.endpoint == "root_catalogue_import":
            if (
                request.content_length is not None
                and request.content_length
                > catalogue_imports.MAX_WEB_REQUEST_BYTES
            ):
                abort(413)
            # Flask 3.1 enforces this during multipart parsing. The explicit
            # Content-Length check above keeps the route bounded on Flask 3.0.
            try:
                request.max_content_length = (
                    catalogue_imports.MAX_WEB_REQUEST_BYTES
                )
                request.max_form_parts = 8
            except (AttributeError, TypeError):
                pass

    @app.before_request
    def csrf_protect():
        extension_write_endpoints = {
            "extension_add_watch",
            "extension_remove_watch",
        }
        if request.endpoint in (None, "static"):
            # Static files and unknown URLs never touch the session. Reading
            # it adds "Vary: Cookie", which stops browsers from caching the
            # stylesheet; unknown URLs (mostly bot scans) just get a 404.
            return None
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_hex(16)
        if request.method == "POST":
            # The extension sends JSON and cannot use a hidden form input. It
            # receives this same session-bound token from the authenticated
            # session endpoint, then returns it in a custom header.
            token = (
                request.form.get("csrf_token", "")
                or request.headers.get("X-CSRF-Token", "")
            )
            if (
                request.endpoint in extension_write_endpoints
                and extension_user() is None
            ):
                # Let the API return a useful 401. No mutation is possible
                # without an authenticated, approved user.
                return None
            if not secrets.compare_digest(token, session["csrf_token"]):
                if request.endpoint in extension_write_endpoints:
                    return extension_json(
                        {
                            "ok": False,
                            "error": "invalid_csrf",
                            "message": "The OpenSeats connection expired. Reconnect and try again.",
                        },
                        400,
                    )
                abort(400, "Invalid CSRF token")

    @app.before_request
    def ensure_poller_running():
        if start_poller and not app.poller.running:
            if alarms_on():
                app.poller.start()

    @app.before_request
    def hide_features_gate():
        if request.endpoint is None:
            return None  # no such page: the 404 handler answers
        endpoint = request.endpoint
        if endpoint in {
            "login", "logout", "healthz", "privacy", "static",
            "root_portal", "root_action", "root_upload",
            "root_files_upload", "root_files_action", "root_catalogue_import",
            "root_accounts", "root_accounts_open", "root_accounts_exit",
        }:
            return None

        user = session_user()
        if user is not None and user.is_root_admin:
            return None

        # Explore subtabs:
        hide_explore = app.storage.get_setting("hide_explore", "0") == "1"
        hide_sub_programs = app.storage.get_setting("hide_sub_programs", "0") == "1"
        hide_sub_graduate = app.storage.get_setting("hide_sub_graduate", "0") == "1"

        if endpoint == 'plan_programs' and (hide_explore or hide_sub_programs):
            abort(404)
        if endpoint == 'plan_graduate' and (hide_explore or hide_sub_graduate):
            abort(404)

        # Schedule subtabs:
        hide_schedule = app.storage.get_setting("hide_schedule", "0") == "1"
        hide_sub_find_classes = app.storage.get_setting("hide_sub_find_classes", "0") == "1"
        hide_sub_seat_alerts = app.storage.get_setting("hide_sub_seat_alerts", "0") == "1"

        is_find_classes = endpoint == 'lookup' or endpoint.startswith('plan_sections')
        is_seat_alerts = (
            endpoint == 'dashboard'
            or endpoint.startswith('watch')
            or endpoint in ('customize_class_alert', 'customize_watch_alert')
        )

        if is_find_classes and (hide_schedule or hide_sub_find_classes):
            abort(404)
        if is_seat_alerts and (hide_schedule or hide_sub_seat_alerts):
            abort(404)

        # Plan / My Plan:
        hide_plan = app.storage.get_setting("hide_plan", "0") == "1"
        is_explore_route = endpoint in ('plan_programs', 'plan_graduate')
        is_schedule_route = is_find_classes or is_seat_alerts
        is_plan = endpoint == 'plan_home' or (endpoint.startswith('plan_') and not is_explore_route and not is_schedule_route) or endpoint.startswith('degree')

        if is_plan and hide_plan:
            abort(404)

    @app.before_request
    def maintenance_gate():
        if app.storage.get_setting("maintenance_mode", "0") != "1":
            return None
        endpoint = request.endpoint or ""
        if endpoint in {
            "login", "logout", "healthz", "privacy", "static",
            "root_portal", "root_action", "root_upload",
            "root_files_upload", "root_files_action", "root_catalogue_import",
            "root_accounts", "root_accounts_open", "root_accounts_exit",
        }:
            return None
        user = session_user()
        if user is not None and user.is_root_admin:
            return None
        message = (
            app.storage.get_setting("maintenance_message", "") or ""
        ).strip() or (
            "OpenSeats is briefly offline for maintenance. "
            "Please try again in a few minutes."
        )
        if user is None:
            flash(message, "error")
            return redirect(url_for("login"))
        return render_template(
            "error.html",
            code="Maintenance",
            message=message,
        ), 503

    @app.after_request
    def compress_response(response):
        """Gzip text responses. Pages repeat the same markup row after row,
        so they shrink ~85%: less of the VM's monthly egress, faster loads."""
        if (
            response.status_code != 200
            or response.mimetype not in COMPRESSIBLE_MIMETYPES
            or "gzip" not in request.headers.get("Accept-Encoding", "").lower()
            or response.headers.get("Content-Encoding")
        ):
            return response
        response.direct_passthrough = False  # static files: read the body
        body = response.get_data()
        if len(body) < 1024:
            return response
        static_name = (
            (request.view_args or {}).get("filename")
            if request.endpoint == "static" else None
        )
        packed = compressed_static.get(static_name) if static_name else None
        if packed is None:
            packed = gzip.compress(body, compresslevel=6, mtime=0)
            if static_name:
                compressed_static[static_name] = packed
        response.set_data(packed)
        response.headers["Content-Encoding"] = "gzip"
        response.vary.add("Accept-Encoding")
        return response

    app.jinja_env.filters["plain_error"] = _plain_error

    @app.context_processor
    def inject_globals():
        return {
            "asset_version": asset_version,
            "current_user": current_user(),
            "session_user": session_user(),
            "acting_as_user": acting_as_user(),
            "csrf_token": session.get("csrf_token", ""),
            "poller_running": app.poller.running,
            "poller_paused": app.poller.paused,
            "reltime": _relative_time,
            "stars_title": stars_parser.format_stars_title,
            "group_requirement_sections": stars_parser.group_requirement_sections,
            "app_version": updater.current_version(),
            "hide_plan": app.storage.get_setting("hide_plan", "0") == "1",
            "hide_explore": app.storage.get_setting("hide_explore", "0") == "1",
            "hide_sub_programs": app.storage.get_setting("hide_sub_programs", "0") == "1",
            "hide_sub_graduate": app.storage.get_setting("hide_sub_graduate", "0") == "1",
            "hide_schedule": app.storage.get_setting("hide_schedule", "0") == "1",
            "hide_sub_find_classes": app.storage.get_setting("hide_sub_find_classes", "0") == "1",
            "hide_sub_seat_alerts": app.storage.get_setting("hide_sub_seat_alerts", "0") == "1",
            "hide_ratings": app.storage.get_setting("hide_ratings", "0") == "1",
            "hide_extension": app.storage.get_setting("hide_extension", "0") == "1",
        }

    @app.errorhandler(403)
    def forbidden(_err):
        return render_template("error.html", code=403,
                               message="You don't have access to that page."), 403

    @app.errorhandler(404)
    def not_found(_err):
        if request.url_rule is None or request.endpoint == "static":
            # No such page or file: nearly always a bot probing for
            # /wp-login.php, /.env and the like, thousands at a time. A tiny
            # page with no database work keeps those scans from using up the
            # VM's egress.
            return Response(NOT_FOUND_PAGE, 404, mimetype="text/html")
        return render_template("error.html", code=404,
                               message="That page doesn't exist."), 404

    @app.errorhandler(413)
    def request_too_large(_err):
        if request.endpoint == "root_catalogue_import":
            session["root_catalogue_result"] = {
                "category": "error",
                "heading": "Couldn’t import this file",
                "message": (
                    "This file is too large. Save it as ‘Webpage, HTML only’ "
                    "and try again."
                ),
            }
            return redirect(
                url_for("root_portal") + "#catalogue-import"
            ), 303
        return render_template(
            "error.html",
            code=413,
            message="That upload is larger than this page accepts.",
        ), 413

    # ---------------------------------------------------------------- auth

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if current_user():
            return redirect(url_for("dashboard"))
        first_user = app.storage.count_users() == 0

        # A valid invite token bypasses closed registration and approval.
        invite_token = (
            request.form.get("invite") or request.args.get("invite") or ""
        ).strip()
        invite = None
        if invite_token:
            candidate = app.storage.get_invite_by_token(invite_token)
            if candidate and not candidate.is_used and not candidate.is_expired:
                invite = candidate
            else:
                flash(
                    "That invite link is no longer valid. You can still "
                    "register normally.",
                    "error",
                )
                invite_token = ""

        if invite is None and not registration_allowed():
            flash("Registration is currently closed.", "error")
            return redirect(url_for("login"))

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = (
                invite.email if invite
                else request.form.get("email", "").strip()
            )
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")

            error = None
            if not USERNAME_RE.match(username):
                error = ("Usernames are 3-32 characters: letters, numbers, "
                         "dots, dashes, underscores.")
            elif not EMAIL_RE.match(email):
                error = "Enter a valid email address."
            elif len(password) < MIN_PASSWORD_LENGTH:
                error = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
            elif password != confirm:
                error = "Passwords don't match."
            elif app.storage.get_user_by_username(username):
                error = "That username is taken."

            if error:
                flash(error, "error")
            else:
                user = app.storage.create_user(
                    username, password, email=email, is_admin=first_user,
                    is_root_admin=first_user,
                    approval_status=APPROVAL_APPROVED if invite else None,
                )
                if invite:
                    app.storage.mark_invite_used(invite.id)
                    # Invite was emailed to this address, so treat it as verified.
                    app.storage.mark_email_verified(user.id)
                app.storage.touch_last_login(user.id)
                app.storage.log_event(
                    "info", "auth",
                    f"New account registered{' (admin)' if first_user else ''}"
                    f"{' via invite' if invite else ''}"
                    f"{' — awaiting approval' if user.awaits_approval else ''}.",
                    user_id=user.id, username=user.username,
                )
                session.clear()
                session["user_id"] = user.id
                session["csrf_token"] = secrets.token_hex(16)
                if first_user:
                    flash(
                        "Welcome! As the first account you are the Root Admin.",
                        "success",
                    )
                elif invite:
                    flash(
                        "Welcome! Your invite is accepted — you're approved "
                        "and ready to watch sections.",
                        "success",
                    )
                    return redirect(url_for("dashboard"))
                elif user.awaits_approval:
                    flash(
                        "Account created. An admin must approve it before "
                        "you can use the app.",
                        "success",
                    )
                    return redirect(url_for("pending_approval"))
                if send_verification_email(user):
                    return redirect(url_for("verify_email"))
                return redirect(url_for("dashboard"))

        return render_template(
            "register.html",
            first_user=first_user,
            approval_required=app.storage.approval_required(),
            invite=invite,
            invite_token=invite_token,
        )

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user():
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            ip = client_ip()
            if login_limiter.is_blocked(ip):
                flash("Too many attempts. Try again in a few minutes.", "error")
                return render_template("login.html",
                                       registration_open=registration_allowed())

            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            user = app.storage.verify_credentials(username, password)

            if user is None:
                login_limiter.record_failure(ip)
                app.storage.log_event(
                    "warning", "auth",
                    f"Failed login for {username!r} from {ip}.",
                )
                flash("Incorrect username or password.", "error")
            elif user.is_disabled:
                flash("This account has been disabled.", "error")
            elif user.approval_status == APPROVAL_REJECTED:
                flash(
                    "This account was not approved. Contact an admin if you "
                    "think that was a mistake.",
                    "error",
                )
            else:
                login_limiter.reset(ip)
                app.storage.touch_last_login(user.id)
                app.storage.log_event(
                    "info", "auth", "Signed in.",
                    user_id=user.id, username=user.username,
                )
                session.clear()
                session["user_id"] = user.id
                session["csrf_token"] = secrets.token_hex(16)
                if user.awaits_approval and not user.is_admin:
                    return redirect(url_for("pending_approval"))
                target = request.args.get("next")
                if target and target.startswith("/") and not target.startswith("//"):
                    return redirect(target)
                return redirect(url_for("dashboard"))

        return render_template("login.html",
                               registration_open=registration_allowed())

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/pending-approval")
    @login_required
    def pending_approval():
        user = current_user()
        if user.is_approved or user.is_admin:
            return redirect(url_for("dashboard"))
        return render_template("pending_approval.html", user=user)

    # ---------------------------------------------------- email verification

    @app.route("/verify-email", methods=["GET", "POST"])
    @login_required
    def verify_email():
        user = current_user()
        if user.email_verified:
            flash("Your email is already verified.", "success")
            return redirect(url_for("dashboard"))
        if not app.storage.smtp_configured():
            flash(
                "Email verification isn't available until the admin sets up "
                "outgoing mail.",
                "error",
            )
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            code = request.form.get("code", "").strip()
            status = app.storage.verify_email_otp(user.id, code)
            if status == "ok":
                app.storage.log_event(
                    "info", "auth", "Email address verified.",
                    user_id=user.id, username=user.username,
                )
                flash("Email verified. Alerts will now reach your inbox.",
                      "success")
                return redirect(url_for("dashboard"))
            messages = {
                "invalid": "That code isn't right. Check the latest email.",
                "expired": "That code has expired. Request a new one below.",
                "locked": "Too many wrong attempts. Request a new code below.",
                "none": "No code is pending. Request one below.",
            }
            flash(messages.get(status, "Verification failed."), "error")
        elif not app.storage.email_otp_pending(user.id):
            # Visiting the page with no live code: send one automatically so
            # there is always a working path to verification.
            send_verification_email(user, quiet_on_cooldown=True)

        return render_template("verify_email.html", user=user)

    @app.route("/verify-email/resend", methods=["POST"])
    @login_required
    def resend_verification():
        user = current_user()
        if user.email_verified:
            return redirect(url_for("dashboard"))
        send_verification_email(user)
        return redirect(url_for("verify_email"))

    # ----------------------------------------------------------- dashboard

    @app.route("/")
    @login_required
    def dashboard():
        user = current_user()
        watches = app.storage.list_watches_for_user(user.id)
        course_watches = app.storage.list_course_watches_for_user(user.id)
        smtp_ok = app.storage.smtp_configured()
        email_ready = bool(user.alert_email) and user.email_verified
        has_channel = bool(user.ntfy_topic) or (smtp_ok and email_ready)
        open_count = sum(
            1 for w in watches
            if w.is_open and not w.is_cancelled and not w.unlisted
        )
        watch_groups = _group_watches_by_course(watches)
        instructor_research = {
            w.id: instructor_rating_rows(
                w.instructors,
                app.rmp_client.cached_professor,
            )
            for w in watches
        } if ratings_shown() else {}
        return render_template(
            "dashboard.html",
            watches=watches,
            course_watches=course_watches,
            watch_groups=watch_groups,
            instructor_research=instructor_research,
            open_count=open_count,
            poll_interval=app.storage.get_setting("poll_interval_seconds", "30"),
            needs_alert_setup=(
                bool(watches or course_watches) and not has_channel
            ),
            needs_email_verification=(
                smtp_ok and bool(user.alert_email) and not user.email_verified
            ),
            smtp_ok=smtp_ok,
        )

    @app.route("/api/status")
    @login_required
    def api_status():
        user = current_user()
        watches = app.storage.list_watches_for_user(user.id)
        return jsonify(
            {
                "poller_running": app.poller.running,
                "poller_paused": app.poller.paused,
                "watches": [
                    {
                        "id": w.id,
                        "course_code": w.course_code,
                        "section_id": w.section_id,
                        "registered_seats": w.registered_seats,
                        "total_seats": w.total_seats,
                        "is_open": w.is_open,
                        "is_cancelled": w.is_cancelled,
                        "unlisted": w.unlisted,
                        "has_d_clearance": w.has_d_clearance,
                        "paused": w.paused,
                        "priority": w.priority,
                        "alert_on_d_clearance_removal": (
                            w.alert_on_d_clearance_removal
                        ),
                        "last_checked": _relative_time(w.last_checked),
                    }
                    for w in watches
                ],
            }
        )

    @app.route("/api/rmp/instructor")
    @login_required
    def api_rmp_instructor():
        """Look up one instructor's cached-or-live RMP rating for page JS.

        Live requests go through the shared throttled client, so pages fetch
        these one at a time; results land in the SQLite cache for two weeks.
        """
        name = " ".join((request.args.get("name") or "").split())
        if len(name) < 2 or len(name) > 120:
            return jsonify(
                {
                    "ok": False,
                    "error": "invalid_name",
                    "message": "Provide an instructor name to look up.",
                }
            ), 400
        try:
            rating = app.rmp_client.lookup_professor(name)
        except RmpLookupError as exc:
            return jsonify(
                {"ok": False, "error": "no_match", "message": str(exc)}
            ), 404
        payload = rating.to_json()
        payload["ok"] = True
        return jsonify(payload)

    # ------------------------------------------------------ extension API

    @app.route("/api/extension/session")
    def extension_session():
        """Describe the website login currently shared with OpenSeats.

        The CSRF token is useful only with this same signed-in cookie and is
        never made readable to arbitrary web origins.
        """

        user = extension_user()
        if user is None:
            return extension_json(
                {
                    "ok": False,
                    "connected": False,
                    "login_url": url_for("login", next="/"),
                    "message": "Sign in to OpenSeats to connect the extension.",
                },
                401,
            )

        watches = app.storage.list_watches_for_user(user.id)
        return extension_json(
            {
                "ok": True,
                "connected": True,
                "api_version": 1,
                "csrf_token": session["csrf_token"],
                "user": {"username": user.username},
                "watch_count": len(watches),
                "open_count": sum(
                    1 for watch in watches
                    if watch.is_open and not watch.paused
                ),
                "poller_running": app.poller.running,
                "poller_paused": app.poller.paused,
                "features": {
                    "seat_alerts": True,
                    "priority_alerts": True,
                    "d_clearance_alerts": True,
                    "watch_list": True,
                    "watch_removal": True,
                },
            }
        )

    @app.route("/api/extension/watches")
    def extension_list_watches():
        """List the signed-in user's watches, optionally scoped to a term."""

        user = extension_user()
        if user is None:
            return extension_json(
                {
                    "ok": False,
                    "connected": False,
                    "error": "authentication_required",
                    "message": "Sign in to OpenSeats, then reconnect the extension.",
                },
                401,
            )

        term_filter = (request.args.get("term_code") or "").strip()
        if term_filter and not re.fullmatch(r"\d{5}", term_filter):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_term",
                    "message": "Choose a valid USC term and try again.",
                },
                400,
            )

        watches = app.storage.list_watches_for_user(user.id)
        payload = []
        for watch in watches:
            if term_filter and str(watch.term_code) != term_filter:
                continue
            payload.append(
                {
                    "id": watch.id,
                    "term_code": str(watch.term_code),
                    "course_code": watch.course_code,
                    "section_id": watch.section_id,
                    "priority": watch.priority,
                    "paused": watch.paused,
                    "alert_on_d_clearance_removal":
                        watch.alert_on_d_clearance_removal,
                    "is_open": watch.is_open,
                }
            )
        return extension_json({"ok": True, "watches": payload})

    @app.route("/api/extension/watches", methods=["POST"])
    def extension_add_watch():
        """Create one user-scoped watch from the connected extension."""

        user = extension_user()
        if user is None:
            return extension_json(
                {
                    "ok": False,
                    "connected": False,
                    "error": "authentication_required",
                    "message": "Sign in to OpenSeats, then reconnect the extension.",
                },
                401,
            )
        if (
            app.storage.get_setting("hide_schedule", "0") == "1"
            or app.storage.get_setting("hide_sub_seat_alerts", "0") == "1"
        ):
            return extension_json(
                {
                    "ok": False,
                    "error": "seat_alerts_disabled",
                    "message": "Seat alerts are currently unavailable.",
                },
                403,
            )
        if not request.is_json:
            return extension_json(
                {
                    "ok": False,
                    "error": "json_required",
                    "message": "This extension request must use JSON.",
                },
                415,
            )

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_request",
                    "message": "The extension sent an invalid request.",
                },
                400,
            )

        term_code = _parse_int(
            str(payload.get("term_code", "")), default=0, minimum=0
        )
        course_code = str(payload.get("course_code", "")).strip()
        section_id = str(payload.get("section_id", "")).strip()
        if not re.fullmatch(r"\d{5}", str(term_code)):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_term",
                    "message": "Choose a valid USC term and try again.",
                },
                400,
            )
        if not re.fullmatch(r"\d{4,6}", section_id):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_section",
                    "message": "The USC section number is invalid.",
                },
                400,
            )

        try:
            normalized = normalize_course_code(course_code)
        except ValueError as exc:
            return extension_json(
                {"ok": False, "error": "invalid_course", "message": str(exc)},
                400,
            )

        existing_id = app.storage.existing_watch_map(user.id).get(
            (term_code, normalized, section_id)
        )
        if existing_id is not None:
            return extension_json(
                {
                    "ok": True,
                    "already_watching": True,
                    "watch_id": existing_id,
                    "message": f"Already watching {normalized} section {section_id}.",
                }
            )

        limit = user.effective_section_limit
        current_count = app.storage.count_watched_sections(user.id)
        if limit is not None and current_count >= limit:
            return extension_json(
                {
                    "ok": False,
                    "error": "section_limit_reached",
                    "message": (
                        f"Section limit reached ({limit} sections on your account). "
                        "Remove a watch first or ask an admin for a higher limit."
                    ),
                },
                409,
            )

        try:
            section = page_section(
                app.usc_client, term_code, normalized, section_id
            )
        except USCAPIError as exc:
            app.storage.log_event(
                "error",
                "api",
                f"Extension watch lookup failed for {normalized} {section_id}: {exc}",
                user_id=user.id,
                username=user.username,
            )
            return extension_json(
                {
                    "ok": False,
                    "error": "usc_unavailable",
                    "message": "USC’s schedule service is unavailable. Try again shortly.",
                },
                502,
            )
        if section is None:
            return extension_json(
                {
                    "ok": False,
                    "error": "section_not_found",
                    "message": f"Section {section_id} was not found in {normalized}.",
                },
                404,
            )

        try:
            watch_id = app.storage.add_watch(
                user.id,
                term_code,
                normalized,
                section_id,
                snapshot=section,
            )
        except sqlite3.IntegrityError:
            existing_id = app.storage.existing_watch_map(user.id).get(
                (term_code, normalized, section_id)
            )
            return extension_json(
                {
                    "ok": True,
                    "already_watching": True,
                    "watch_id": existing_id,
                    "message": f"Already watching {normalized} section {section_id}.",
                }
            )

        priority = payload.get("priority") is True
        d_clearance_alert = payload.get("alert_on_d_clearance_removal") is True
        if priority:
            app.storage.set_watch_priority(watch_id, user.id, True)
        if d_clearance_alert:
            app.storage.set_watch_d_clearance_alert(watch_id, user.id, True)

        app.storage.log_event(
            "info",
            "watch",
            f"Extension started watching {normalized} section {section_id} "
            f"(term {term_code}).",
            user_id=user.id,
            username=user.username,
        )
        return extension_json(
            {
                "ok": True,
                "already_watching": False,
                "watch_id": watch_id,
                "watch": {
                    "term_code": term_code,
                    "course_code": normalized,
                    "section_id": section_id,
                    "registered_seats": section.registered_seats,
                    "total_seats": section.total_seats,
                    "is_open": section.is_open,
                    "is_cancelled": section.is_cancelled,
                    "has_d_clearance": section.has_d_clearance,
                    "priority": priority,
                    "alert_on_d_clearance_removal": d_clearance_alert,
                },
                "message": f"Watching {normalized} section {section_id}.",
            },
            201,
        )

    @app.route("/api/extension/watches/remove", methods=["POST"])
    def extension_remove_watch():
        """Remove the signed-in user's watch for one term + section.

        Removal is idempotent: asking to remove a watch that does not exist
        succeeds with ``removed: false`` so the extension button can settle
        into the unwatched state either way.
        """

        user = extension_user()
        if user is None:
            return extension_json(
                {
                    "ok": False,
                    "connected": False,
                    "error": "authentication_required",
                    "message": "Sign in to OpenSeats, then reconnect the extension.",
                },
                401,
            )
        if not request.is_json:
            return extension_json(
                {
                    "ok": False,
                    "error": "json_required",
                    "message": "This extension request must use JSON.",
                },
                415,
            )

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_request",
                    "message": "The extension sent an invalid request.",
                },
                400,
            )

        term_code = _parse_int(
            str(payload.get("term_code", "")), default=0, minimum=0
        )
        section_id = str(payload.get("section_id", "")).strip()
        if not re.fullmatch(r"\d{5}", str(term_code)):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_term",
                    "message": "Choose a valid USC term and try again.",
                },
                400,
            )
        if not re.fullmatch(r"\d{4,6}", section_id):
            return extension_json(
                {
                    "ok": False,
                    "error": "invalid_section",
                    "message": "The USC section number is invalid.",
                },
                400,
            )

        match = None
        for watch in app.storage.list_watches_for_user(user.id):
            if str(watch.term_code) == str(term_code) \
                    and watch.section_id == section_id:
                match = watch
                break

        if match is None:
            return extension_json(
                {
                    "ok": True,
                    "removed": False,
                    "message": "That section was not being watched.",
                }
            )

        removed = app.storage.remove_watch(match.id, user.id)
        if removed:
            app.storage.log_event(
                "info",
                "watch",
                f"Extension stopped watching {match.course_code} section "
                f"{match.section_id} (term {match.term_code}).",
                user_id=user.id,
                username=user.username,
            )
        return extension_json(
            {
                "ok": True,
                "removed": bool(removed),
                "message": (
                    f"Removed the seat alert for {match.course_code} "
                    f"section {match.section_id}."
                    if removed else "That section was not being watched."
                ),
            }
        )

    # -------------------------------------------------------------- lookup

    @app.route("/lookup", methods=["GET", "POST"])
    @login_required
    def lookup():
        terms = []
        sections = []
        term_code = None
        course_code = ""
        course_name = ""
        section_query = ""
        instructor_query = ""
        total_before_filter = 0
        section_insights = {}
        instructor_research = {}
        ranking_active = False
        course_missing = False
        from_plan_url = None
        from_plan_id = _parse_int(
            request.form.get("from_plan") or request.args.get("from_plan"),
            default=0,
            minimum=0,
        )
        from_plan_scenario = (
            request.form.get("scenario") or request.args.get("scenario") or ""
        ).strip().lower()
        if from_plan_id:
            source_plan = app.storage.get_plan_scenario(
                from_plan_id, current_user().id
            )
            if source_plan:
                from_plan_url = url_for(
                    "plan_result",
                    scenario_id=from_plan_id,
                    scenario=from_plan_scenario or None,
                )

        try:
            terms = app.usc_client.get_active_terms()
        except USCAPIError as exc:
            flash(f"Could not load terms: {exc}", "error")

        wants_search = (
            request.method == "POST"
            or request.args.get("course_code")
        )
        if not wants_search and terms:
            # Preselect the newest published term (Spring 2027 = 20271 once
            # USC activates it) instead of an empty "Select term".
            term_code = terms[0].term_code
        if wants_search:
            term_code = _parse_int(
                request.form.get("term_code") or request.args.get("term_code"),
                default=0,
                minimum=0,
            )
            course_code = (
                request.form.get("course_code")
                or request.args.get("course_code")
                or ""
            ).strip()
            section_query = (
                request.form.get("section_query")
                or request.args.get("section_query")
                or ""
            ).strip()
            instructor_query = (
                request.form.get("instructor_query")
                or request.args.get("instructor_query")
                or ""
            ).strip()
            try:
                normalized = normalize_course_code(course_code)
                all_sections = page_sections(app.usc_client, term_code, normalized)
                total_before_filter = len(all_sections)
                sections = filter_sections(
                    all_sections,
                    section_query=section_query,
                    instructor_query=instructor_query,
                )
                plan_profile = app.storage.get_plan_profile(current_user().id) or {}
                section_preferences = plan_profile.get("preferences") or {}
                if app.storage.get_setting("hide_plan", "0") == "1":
                    section_preferences = {}
                ranked_sections = rank_published_sections(
                    sections, section_preferences
                )
                sections = [row.section for row in ranked_sections]
                section_insights = {
                    row.section.section_id: row for row in ranked_sections
                }
                for section in sections if ratings_shown() else ():
                    instructor_research[section.section_id] = (
                        instructor_rating_rows(
                            section.instructors,
                            app.rmp_client.cached_professor,
                        )
                    )
                ranking_active = bool(
                    any(
                        section_preferences.get(key)
                        for key in (
                            "preferred_instructors",
                            "avoid_instructors",
                            "avoid_early",
                            "avoid_evening",
                            "avoid_friday",
                        )
                    )
                )
                course_name = (
                    all_sections[0].course_name if all_sections else normalized
                )
                course_code = normalized
                if not all_sections:
                    course_missing = True
                elif not sections:
                    bits = []
                    if section_query:
                        bits.append(f"section “{section_query}”")
                    if instructor_query:
                        bits.append(f"instructor “{instructor_query}”")
                    flash(
                        f"No sections of {normalized} matched "
                        + " and ".join(bits) + ".",
                        "error",
                    )
            except USCCourseNotFound:
                course_code = normalize_course_code(course_code)
                course_name = course_code
                course_missing = True
            except (ValueError, USCAPIError) as exc:
                flash(str(exc), "error")

        return render_template(
            "lookup.html",
            terms=terms,
            sections=sections,
            term_code=term_code,
            course_code=course_code,
            course_name=course_name,
            section_query=section_query,
            instructor_query=instructor_query,
            total_before_filter=total_before_filter,
            existing=app.storage.existing_watch_map(current_user().id),
            course_watch_map=app.storage.course_watch_map(current_user().id),
            course_missing=course_missing,
            section_insights=section_insights,
            instructor_research=instructor_research,
            ranking_active=ranking_active,
            from_plan_url=from_plan_url,
            from_plan_id=from_plan_id,
            from_plan_scenario=from_plan_scenario,
        )

    def _check_section_capacity(user, additional: int = 1) -> bool:
        """Section-based capacity: each watched section counts toward the
        user's limit. Unlimited accounts always pass."""
        if additional <= 0:
            return True
        limit = user.effective_section_limit
        if limit is None:
            return True
        current = app.storage.count_watched_sections(user.id)
        if current + additional > limit:
            flash(
                f"Section limit reached ({limit} sections on your account). "
                "Remove a watch first or ask an admin for a higher limit.",
                "error",
            )
            return False
        return True

    @app.route("/watch/add", methods=["POST"])
    @login_required
    def add_watch():
        user = current_user()
        term_code = _parse_int(request.form.get("term_code"), default=0, minimum=0)
        course_code = request.form.get("course_code", "").strip()
        section_id = request.form.get("section_id", "").strip()
        section_query = request.form.get("section_query", "").strip()
        instructor_query = request.form.get("instructor_query", "").strip()
        from_plan_id = _parse_int(
            request.form.get("from_plan"), default=0, minimum=0
        )
        from_plan_scenario = request.form.get("scenario", "").strip().lower()

        def _back_to_lookup(code: str = course_code):
            return redirect(url_for(
                "lookup",
                term_code=term_code,
                course_code=code,
                section_query=section_query or None,
                instructor_query=instructor_query or None,
                from_plan=from_plan_id or None,
                scenario=from_plan_scenario or None,
            ))

        try:
            normalized = normalize_course_code(course_code)
            if not _check_section_capacity(user):
                return _back_to_lookup(normalized)
            section = page_section(
                app.usc_client, term_code, normalized, section_id
            )
            if section is None:
                raise USCAPIError(f"Section {section_id} not found in {normalized}")

            app.storage.add_watch(
                user.id, term_code, normalized, section_id, snapshot=section
            )
            app.storage.log_event(
                "info", "watch",
                f"Started watching {normalized} section {section_id} "
                f"(term {term_code}).",
                user_id=user.id, username=user.username,
            )
            flash(
                f"Watching {normalized} section {section_id} "
                f"({section.registered_seats}/{section.total_seats} seats).",
                "success",
            )
        except sqlite3.IntegrityError:
            flash(f"You're already watching {course_code} section {section_id}.",
                  "error")
        except (ValueError, USCAPIError) as exc:
            flash(str(exc), "error")

        return _back_to_lookup()

    @app.route("/watch/add-all", methods=["POST"])
    @login_required
    def add_watch_all():
        user = current_user()
        term_code = _parse_int(request.form.get("term_code"), default=0, minimum=0)
        course_code = request.form.get("course_code", "").strip()
        section_query = request.form.get("section_query", "").strip()
        instructor_query = request.form.get("instructor_query", "").strip()
        from_plan_id = _parse_int(
            request.form.get("from_plan"), default=0, minimum=0
        )
        from_plan_scenario = request.form.get("scenario", "").strip().lower()

        try:
            normalized = normalize_course_code(course_code)
            sections = filter_sections(
                page_sections(app.usc_client, term_code, normalized),
                section_query=section_query,
                instructor_query=instructor_query,
            )
            already = app.storage.existing_watch_keys(user.id)

            to_add = [
                s for s in sections
                if not s.is_cancelled
                and (term_code, normalized, s.section_id) not in already
            ]
            skipped_cancelled = sum(1 for s in sections if s.is_cancelled)

            if to_add and not _check_section_capacity(user, additional=len(to_add)):
                return redirect(url_for(
                    "lookup",
                    term_code=term_code,
                    course_code=normalized,
                    section_query=section_query or None,
                    instructor_query=instructor_query or None,
                    from_plan=from_plan_id or None,
                    scenario=from_plan_scenario or None,
                ))

            for section in to_add:
                try:
                    app.storage.add_watch(
                        user.id, term_code, normalized, section.section_id,
                        snapshot=section,
                    )
                except sqlite3.IntegrityError:
                    # Added a moment ago by a simultaneous request.
                    continue

            if to_add:
                app.storage.log_event(
                    "info", "watch",
                    f"Started watching {len(to_add)} sections of {normalized} "
                    f"(term {term_code}).",
                    user_id=user.id, username=user.username,
                )
                message = f"Watching {len(to_add)} section(s) of {normalized}."
                if skipped_cancelled:
                    message += f" Skipped {skipped_cancelled} cancelled."
                flash(message, "success")
            else:
                flash(
                    f"All matching sections of {normalized} are already watched.",
                    "success",
                )
        except (ValueError, USCAPIError) as exc:
            flash(str(exc), "error")

        return redirect(url_for(
            "lookup",
            term_code=term_code,
            course_code=course_code,
            section_query=section_query or None,
            instructor_query=instructor_query or None,
            from_plan=from_plan_id or None,
            scenario=from_plan_scenario or None,
        ))

    # ------------------------------------------------------ course watches

    @app.route("/course-watch/add", methods=["POST"])
    @login_required
    def add_course_watch():
        """Alert when USC adds a section to a course (not just a free seat)."""
        user = current_user()
        term_code = _parse_int(request.form.get("term_code"), default=0, minimum=0)
        course_code = request.form.get("course_code", "").strip()
        from_plan_id = _parse_int(
            request.form.get("from_plan"), default=0, minimum=0
        )
        from_plan_scenario = request.form.get("scenario", "").strip().lower()

        def _back(code: str = course_code):
            return redirect(url_for(
                "lookup",
                term_code=term_code or None,
                course_code=code or None,
                from_plan=from_plan_id or None,
                scenario=from_plan_scenario or None,
            ))

        if not re.fullmatch(r"\d{5}", str(term_code)):
            flash("Choose a term first.", "error")
            return _back()
        try:
            normalized = normalize_course_code(course_code)
        except ValueError as exc:
            flash(str(exc), "error")
            return _back()

        existing = app.storage.course_watch_map(user.id)
        if (term_code, normalized) in existing:
            flash(
                f"You're already watching {normalized} for new sections.",
                "success",
            )
            return _back(normalized)
        if (
            user.effective_section_limit is not None
            and len(existing) >= MAX_COURSE_WATCHES
        ):
            flash(
                f"New-section alert limit reached ({MAX_COURSE_WATCHES} "
                "classes). Remove one from Seat alerts first.",
                "error",
            )
            return _back(normalized)

        course_name = None
        unposted = False
        try:
            sections = app.usc_client.get_sections(term_code, normalized)
            current_ids: list[str] | None = [s.section_id for s in sections]
            if sections:
                course_name = sections[0].course_name
        except USCCourseNotFound:
            # USC gives the same empty answer for a course it hasn't posted
            # and, briefly, while its data reloads. One answer isn't enough
            # to call the starting list empty: it counts as the first check,
            # and the poller confirms it before any section can count as new.
            current_ids = None
            unposted = True
        except USCAPIError:
            # Unknown baseline: the poller records it on its next good fetch
            # without alerting, so a USC hiccup can't trigger a false alarm.
            current_ids = None

        _, created = app.storage.add_course_watch(
            user.id,
            term_code,
            normalized,
            course_name=course_name,
            current_section_ids=current_ids,
        )
        if unposted and created and not app.storage.course_baselined(
            term_code, normalized
        ):
            app.storage.note_course_absent(term_code, normalized)
        app.storage.log_event(
            "info", "watch",
            f"Started watching {normalized} (term {term_code}) for new "
            "sections.",
            user_id=user.id, username=user.username,
        )
        if current_ids:
            count = len(current_ids)
            flash(
                f"Watching {normalized} for new sections. The "
                f"{count} section{'s' if count != 1 else ''} listed now won't "
                "trigger an alert; any added later will.",
                "success",
            )
        elif current_ids is not None or unposted:
            flash(
                f"Watching {normalized} for new sections. You'll be alerted "
                "as soon as USC posts one.",
                "success",
            )
        else:
            flash(
                f"Watching {normalized} for new sections. USC isn't "
                "responding right now, so the sections it lists on the next "
                "check become the starting point; any added after that will "
                "alert you.",
                "success",
            )
        return _back(normalized)

    @app.route("/course-watch/<int:course_watch_id>/pause", methods=["POST"])
    @login_required
    def toggle_course_watch_pause(course_watch_id: int):
        user = current_user()
        watch = app.storage.get_course_watch(course_watch_id)
        if watch is None or watch.user_id != user.id:
            flash("Watch not found.", "error")
            return redirect(url_for("dashboard"))
        app.storage.set_course_watch_paused(
            course_watch_id, user.id, not watch.paused
        )
        flash(
            f"{'Resumed' if watch.paused else 'Paused'} new-section alerts "
            f"for {watch.course_code}.",
            "success",
        )
        return redirect(url_for("dashboard"))

    @app.route("/course-watch/<int:course_watch_id>/remove", methods=["POST"])
    @login_required
    def remove_course_watch(course_watch_id: int):
        user = current_user()
        watch = app.storage.get_course_watch(course_watch_id)
        if watch is not None and watch.user_id == user.id \
                and app.storage.remove_course_watch(course_watch_id, user.id):
            app.storage.log_event(
                "info", "watch",
                f"Stopped watching {watch.course_code} (term "
                f"{watch.term_code}) for new sections.",
                user_id=user.id, username=user.username,
            )
            flash(f"Stopped new-section alerts for {watch.course_code}.", "success")
        else:
            flash("Watch not found.", "error")
        next_url = (request.form.get("next") or "").strip()
        if next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect(url_for("dashboard"))

    @app.route("/watch/<int:watch_id>/remove", methods=["POST"])
    @login_required
    def remove_watch(watch_id: int):
        user = current_user()
        watch = app.storage.get_watch(watch_id)
        if watch is not None and watch.user_id == user.id \
                and app.storage.remove_watch(watch_id, user.id):
            app.storage.log_event(
                "info", "watch",
                f"Stopped watching {watch.course_code} section "
                f"{watch.section_id}.",
                user_id=user.id, username=user.username,
            )
            flash("Watch removed.", "success")
        else:
            flash("Watch not found.", "error")
        next_url = (request.form.get("next") or "").strip()
        if next_url.startswith("/") and not next_url.startswith("//"):
            return redirect(next_url)
        return redirect(url_for("dashboard"))

    @app.route("/watch/remove-all", methods=["POST"])
    @login_required
    def remove_all_watches():
        user = current_user()
        removed = app.storage.remove_all_watches(user.id)
        if removed:
            app.storage.log_event(
                "info", "watch",
                f"Stopped watching all sections ({removed} removed).",
                user_id=user.id, username=user.username,
            )
            flash(
                f"Removed {removed} watch{'es' if removed != 1 else ''}.",
                "success",
            )
        else:
            flash("No watches to remove.", "error")
        return redirect(url_for("dashboard"))

    @app.route("/watch/remove-class", methods=["POST"])
    @login_required
    def remove_class_watches():
        user = current_user()
        term_raw = request.form.get("term_code", "").strip()
        course_raw = request.form.get("course_code", "").strip()
        try:
            term_code = int(term_raw)
        except ValueError:
            flash("Invalid class.", "error")
            return redirect(url_for("dashboard"))
        try:
            course_code = normalize_course_code(course_raw)
        except ValueError:
            flash("Invalid course.", "error")
            return redirect(url_for("dashboard"))
        removed = app.storage.remove_watches_for_course(
            user.id, term_code, course_code
        )
        if removed:
            app.storage.log_event(
                "info", "watch",
                f"Stopped watching {course_code} (term {term_code}); "
                f"{removed} section(s) removed.",
                user_id=user.id, username=user.username,
            )
            flash(
                f"Removed {removed} watch{'es' if removed != 1 else ''} "
                f"for {course_code}.",
                "success",
            )
        else:
            flash("No watches found for that class.", "error")
        return redirect(url_for("dashboard"))

    def _alert_copy_form() -> tuple[str, str, bool] | None:
        part = (request.form.get("part") or "").strip().lower()
        if part not in {"subject", "body"}:
            return None
        clear = bool(request.form.get("clear"))
        message = request.form.get("message") or ""
        return part, message, clear

    @app.route("/watch/customize-class", methods=["POST"])
    @login_required
    def customize_class_alert():
        user = current_user()
        parsed = _alert_copy_form()
        term_raw = request.form.get("term_code", "").strip()
        course_raw = request.form.get("course_code", "").strip()
        try:
            term_code = int(term_raw)
        except ValueError:
            flash("Invalid class.", "error")
            return redirect(url_for("dashboard"))
        if parsed is None:
            flash("Choose subject or body to customize.", "error")
            return redirect(url_for("dashboard"))
        part, message, clear = parsed
        if not app.storage.set_course_alert_copy(
            user.id,
            term_code,
            course_raw,
            part=part,
            message=message,
            clear=clear,
        ):
            flash("Couldn't save that class alert text.", "error")
            return redirect(url_for("dashboard"))
        label = "subject" if part == "subject" else "message"
        if clear:
            flash(f"Cleared the class {label} for {course_raw.upper()}.", "success")
        else:
            flash(f"Saved class {label} for {course_raw.upper()}.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/watch/<int:watch_id>/customize", methods=["POST"])
    @login_required
    def customize_watch_alert(watch_id: int):
        user = current_user()
        parsed = _alert_copy_form()
        watch = app.storage.get_watch(watch_id)
        if watch is None or watch.user_id != user.id:
            flash("Watch not found.", "error")
            return redirect(url_for("dashboard"))
        if parsed is None:
            flash("Choose subject or body to customize.", "error")
            return redirect(url_for("dashboard"))
        part, message, clear = parsed
        if not app.storage.set_watch_alert_copy(
            watch_id,
            user.id,
            part=part,
            message=message,
            clear=clear,
        ):
            flash("Couldn't save that section alert text.", "error")
            return redirect(url_for("dashboard"))
        label = "subject" if part == "subject" else "message"
        if clear:
            flash(
                f"Section {watch.section_id} now inherits the class {label}.",
                "success",
            )
        else:
            flash(
                f"Saved {label} for {watch.course_code} section "
                f"{watch.section_id}.",
                "success",
            )
        return redirect(url_for("dashboard"))

    @app.route("/watch/<int:watch_id>/toggle-pause", methods=["POST"])
    @login_required
    def toggle_watch_pause(watch_id: int):
        user = current_user()
        watch = app.storage.get_watch(watch_id)
        if watch is None or watch.user_id != user.id:
            flash("Watch not found.", "error")
        else:
            app.storage.set_watch_paused(watch_id, user.id, not watch.paused)
            flash(
                "Alerts paused for this watch." if not watch.paused
                else "Alerts resumed for this watch.",
                "success",
            )
        return redirect(url_for("dashboard"))

    @app.route("/watch/<int:watch_id>/toggle-priority", methods=["POST"])
    @login_required
    def toggle_watch_priority(watch_id: int):
        user = current_user()
        watch = app.storage.get_watch(watch_id)
        if watch is None or watch.user_id != user.id:
            flash("Watch not found.", "error")
        else:
            app.storage.set_watch_priority(watch_id, user.id, not watch.priority)
            flash(
                "Priority alerts on — seat opens will show 🚨."
                if not watch.priority
                else "Priority alerts off for this watch.",
                "success",
            )
        return redirect(url_for("dashboard"))

    @app.route(
        "/watch/<int:watch_id>/toggle-d-clearance-alert", methods=["POST"]
    )
    @login_required
    def toggle_watch_d_clearance_alert(watch_id: int):
        user = current_user()
        watch = app.storage.get_watch(watch_id)
        if watch is None or watch.user_id != user.id:
            flash("Watch not found.", "error")
        else:
            app.storage.set_watch_d_clearance_alert(
                watch_id,
                user.id,
                not watch.alert_on_d_clearance_removal,
            )
            flash(
                "D → R alerts on for this watch."
                if not watch.alert_on_d_clearance_removal
                else "D → R alerts off for this watch.",
                "success",
            )
        return redirect(url_for("dashboard"))

    # ------------------------------------------------------------ settings

    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings():
        user = current_user()
        if request.method == "POST":
            form_name = request.form.get("form", "")
            if form_name == "email":
                alert_email = request.form.get("alert_email", "").strip()
                if not alert_email or not EMAIL_RE.match(alert_email):
                    flash("A valid email address is required.", "error")
                    return redirect(url_for("settings"))
                email_changed = app.storage.set_user_alert_email(
                    user.id, alert_email
                )
                if email_changed:
                    flash("Email address saved.", "success")
                    refreshed = app.storage.get_user(user.id)
                    if send_verification_email(refreshed):
                        return redirect(url_for("verify_email"))
                else:
                    flash("Email settings saved.", "success")
            elif form_name == "ntfy":
                topic = request.form.get("ntfy_topic", "").strip()
                if topic and not re.match(r"^[a-zA-Z0-9_-]{1,64}$", topic):
                    flash(
                        "Topics can only contain letters, numbers, dashes and "
                        "underscores.",
                        "error",
                    )
                    return redirect(url_for("settings"))
                app.storage.set_user_ntfy_topic(user.id, topic)
                flash(
                    "ntfy topic saved." if topic else "ntfy topic removed.",
                    "success",
                )
            elif form_name == "capacity":
                if not user.can_set_own_limit:
                    flash(
                        "Only admins can change section capacity. Ask an "
                        "admin if you need a higher limit.",
                        "error",
                    )
                    return redirect(url_for("settings"))
                if request.form.get("no_limit"):
                    app.storage.set_user_section_limit(
                        user.id, SECTION_LIMIT_UNLIMITED,
                    )
                    flash("Section limit removed (unlimited).", "success")
                else:
                    raw = request.form.get("section_limit")
                    if raw is None or raw == "":
                        raw = request.form.get("course_limit")
                    limit = _parse_int(
                        raw, default=user.course_limit or BASIC_SECTION_LIMIT,
                        minimum=1,
                    )
                    limit = min(limit, MAX_SECTION_LIMIT)
                    app.storage.set_user_section_limit(user.id, limit)
                    flash(f"Section limit set to {limit}.", "success")
            elif form_name == "reminders":
                reminder = _parse_int(
                    request.form.get("reminder_interval_seconds"),
                    default=900, minimum=60,
                )
                app.storage.set_user_reminder_interval(user.id, reminder)
                flash("Reminder preference saved.", "success")
            elif form_name == "password":
                current = request.form.get("current_password", "")
                new = request.form.get("new_password", "")
                confirm = request.form.get("confirm_password", "")
                skip_current = acting_as_user() is not None
                if (
                    not skip_current
                    and not app.storage.verify_credentials(user.username, current)
                ):
                    flash("Current password is incorrect.", "error")
                elif len(new) < MIN_PASSWORD_LENGTH:
                    flash(
                        f"New password must be at least {MIN_PASSWORD_LENGTH} "
                        "characters.",
                        "error",
                    )
                elif new != confirm:
                    flash("New passwords don't match.", "error")
                else:
                    app.storage.set_user_password(user.id, new)
                    app.storage.log_event(
                        "info", "auth", "Changed password.",
                        user_id=user.id, username=user.username,
                    )
                    flash("Password updated.", "success")
            return redirect(url_for("settings"))

        return render_template(
            "settings.html",
            user=user,
            smtp_ok=app.storage.smtp_configured(),
            watched_sections=app.storage.count_watched_sections(user.id),
            open_watch_count=sum(
                1
                for watch in app.storage.list_watches_for_user(user.id)
                if watch.is_open and not watch.paused
            ),
            max_section_limit=MAX_SECTION_LIMIT,
            section_limit_unlimited=SECTION_LIMIT_UNLIMITED,
        )

    @app.route("/settings/test-notification", methods=["POST"])
    @login_required
    def test_notification():
        user = current_user()
        delivery = AlertDelivery(app.storage)
        if not user.ntfy_topic and not user.alert_email:
            flash("Set an email address or ntfy topic first, then save.", "error")
            return redirect(url_for("settings"))
        if user.alert_email and not app.storage.smtp_configured():
            flash(
                "Email is set but the admin hasn't configured outgoing mail yet.",
                "error",
            )
            return redirect(url_for("settings"))
        if not user.ntfy_topic and not user.email_verified:
            flash(
                "Verify your email address first so alerts can reach it.",
                "error",
            )
            return redirect(url_for("verify_email"))
        from usc_alarm.storage import Watcher

        watcher = Watcher(
            watch_id=0,
            user_id=user.id,
            username=user.username,
            paused=False,
            priority=False,
            last_notified_open=None,
            ntfy_topic=user.ntfy_topic,
            alert_email=user.alert_email,
            email_verified=user.email_verified,
            reminder_interval_seconds=user.reminder_interval_seconds,
            user_disabled=False,
        )
        result = delivery.send_test(watcher)
        if result.success and result.problem:
            flash(f"Test sent, but {result.problem}", "error")
        elif result.success:
            flash("Test notification sent. Check your phone or inbox.", "success")
        else:
            flash(f"Test failed: {result.message}", "error")
        return redirect(url_for("settings"))

    # ----------------------------------------------- degree status planner

    def _current_catalogue() -> dict:
        """The current catalogue year: the saved one, else the built-in default.

        Never fetched from USC; importing a newer catalogue's pages moves it
        forward.
        """
        cached = app.storage.get_catalogue_meta()
        if cached and cached.get("current_catoid"):
            return cached
        fallback = catalogue_mod.FALLBACK_CATALOGUE
        return {
            "checked_at": None,
            "current_catoid": fallback["catoid"],
            "current_label": fallback["label"],
            "catalogues": [fallback],
            "fallback": True,
        }

    def _catalogue_year_context(
        catalogue: dict, summary: dict | None
    ) -> dict[str, Any]:
        """Separate exact academic evidence from a useful browsing fallback.

        A current catalogue is useful for opening USC links when an older STARS
        year is unavailable, but it must never become prerequisite or program
        verification for that student's different catalogue year.
        """
        requested_label = str(
            (summary or {}).get("catalog_year_label") or ""
        ).strip() or None
        exact = None
        if requested_label:
            exact = next(
                (
                    row
                    for row in catalogue.get("catalogues", [])
                    if row.get("label") == requested_label and row.get("catoid")
                ),
                None,
            )

        browse_catoid = (
            exact.get("catoid") if exact else catalogue.get("current_catoid")
        )
        browse_label = (
            exact.get("label") if exact else catalogue.get("current_label")
        )
        return {
            "requested_label": requested_label,
            "exact_match": exact is not None,
            "exact_catoid": exact.get("catoid") if exact else None,
            "exact_label": exact.get("label") if exact else None,
            "browse_catoid": browse_catoid,
            "browse_label": browse_label,
        }

    def _crosscheck_catoid(
        catalogue: dict, summary: dict | None
    ) -> tuple[int | None, str | None]:
        """Return only an exact STARS-year catalogue for academic evidence.

        Callers may interpret a ``None`` catoid as "review only".  In
        particular, the planner already skips prerequisite records when no
        catoid is returned, so a current-year browsing fallback cannot silently
        become verified evidence for a different STARS catalogue year.
        """
        context = _catalogue_year_context(catalogue, summary)
        return context["exact_catoid"], (
            context["exact_label"] or context["requested_label"]
        )

    def _requirement_targets(
        report: dict | None,
        catoid: int | None = None,
        *,
        verification_catoid: int | None = None,
    ) -> list[dict]:
        """Clean major/minor programs (from the STARS header) to cross-check.

        Uses the header's program names ("Political Economy", "Business
        Finance") as catalogue search keywords rather than the verbose
        requirement titles, and links each to its STARS section for comparison.
        """
        if not report:
            return []
        data = report["data"]
        header = data.get("header", {})
        sections = data.get("sections", [])
        saved_checks = {
            (c.get("kind"), c.get("keyword")): c
            for c in (report.get("summary") or {}).get("catalogue_checks") or []
            if isinstance(c, dict)
        }

        def find_sections(kind: str, contains: str) -> list[int]:
            matches = [
                idx
                for idx, section in enumerate(sections)
                if section.get("kind") == kind
            ]
            return sorted(
                matches,
                key=lambda idx: (
                    contains not in (sections[idx].get("title") or "").upper(),
                    idx,
                ),
            )

        targets: list[dict] = []
        for kind, name, marker in (
            ("major", header.get("major"), "MAJOR REQUIREMENTS FOR"),
            ("minor", header.get("minor"), "MINOR REQUIREMENTS FOR"),
        ):
            if not name:
                continue
            matched = None
            if catoid is not None:
                hits = app.catalogue.resolve_program(catoid, name, kind=kind)
                matched = hits[0] if len(hits) == 1 else None
            check = saved_checks.get((kind, name))
            current_program_hash = None
            if (
                check
                and verification_catoid is not None
                and check.get("poid")
            ):
                try:
                    current_program = app.storage.get_cached_program(
                        verification_catoid, int(check["poid"])
                    )
                except (TypeError, ValueError, OverflowError):
                    current_program = None
                current_program_hash = (
                    ((current_program or {}).get("data") or {}).get(
                        "source_sha256"
                    )
                )
            check_verified = bool(
                check
                and not check.get("error")
                and isinstance(check.get("comparison"), dict)
                and verification_catoid is not None
                and str(check.get("catoid")) == str(verification_catoid)
                and check.get("poid")
                and check.get("program_title")
                and matched
                and str(matched.get("poid")) == str(check.get("poid"))
                and current_program_hash
                and check.get("program_source_sha256") == current_program_hash
            )
            indices = find_sections(kind, marker)
            targets.append(
                {
                    "index": indices[0] if indices else -1,
                    "indices": indices,
                    "kind": kind,
                    "label": name,
                    "keyword": name,
                    "matched_title": (
                        (check or {}).get("program_title")
                        or (matched.get("title") if matched else None)
                    ),
                    "search_url": (
                        (check or {}).get("program_url")
                        or (matched.get("url") if matched else None)
                        or (
                            app.catalogue.programs_list_url(catoid)
                            if catoid
                            else None
                        )
                    ),
                    "check": check,
                    "check_verified": check_verified,
                }
            )
        return targets

    def _crosscheck_one(
        report: dict,
        *,
        catoid: int,
        keyword: str,
        kind: str | None,
        section_index: int,
        section_indices: list[int] | None = None,
    ) -> dict:
        """Resolve and compare one exact-year, offline-imported program."""
        result: dict = {
            "kind": kind or "",
            "keyword": keyword,
            "section_index": section_index,
            "section_indices": section_indices or [section_index],
            "checked_at": utc_now(),
            "catoid": catoid,
            "poid": None,
            "program_title": None,
            "program_url": None,
            "program_source_sha256": None,
            "comparison": None,
            "error": None,
        }
        program_hit = None
        try:
            if not app.catalogue.has_program_index(catoid):
                meta = app.storage.get_catalogue_meta() or {}
                year_label = None
                other_years: list[str] = []
                for row in meta.get("catalogues") or []:
                    row_catoid = row.get("catoid")
                    row_label = str(row.get("label") or "").strip()
                    if not row_catoid or not row_label:
                        continue
                    if str(row_catoid) == str(catoid):
                        year_label = row_label
                        continue
                    if app.catalogue.has_program_index(int(row_catoid)):
                        other_years.append(row_label)
                # Also surface indexes that exist on disk but are not in meta yet.
                data_dir = getattr(app.catalogue, "data_dir", None)
                if data_dir is not None:
                    for path in sorted(
                        Path(data_dir).glob("catalogue_program_index_*.json")
                    ):
                        try:
                            other_catoid = int(path.stem.rsplit("_", 1)[-1])
                        except ValueError:
                            continue
                        if other_catoid == int(catoid):
                            continue
                        payload = app.catalogue.load_program_index(other_catoid)
                        label = str((payload or {}).get("label") or "").strip()
                        if label and label not in other_years:
                            other_years.append(label)
                year_text = year_label or f"catalogue ID {catoid}"
                extra = ""
                if other_years:
                    extra = (
                        f" A Programs list is already imported for "
                        f"{', '.join(other_years)}, but your STARS report "
                        f"requires {year_text}."
                    )
                result["error"] = (
                    f"Import the USC Programs A–Z page for {year_text} first, "
                    f"then re-import this program from that same catalogue year."
                    f"{extra}"
                )
                return result
            local_matches = app.catalogue.resolve_program(
                catoid, keyword, kind=kind
            )
            if len(local_matches) > 1:
                result["candidates"] = [
                    {
                        "poid": hit.get("poid"),
                        "title": hit.get("title"),
                        "url": hit.get("url"),
                    }
                    for hit in local_matches[:5]
                ]
                result["error"] = (
                    f"More than one catalogue program matched “{keyword}”. "
                    "Choose the exact program before using it to plan."
                )
                return result
            if local_matches:
                program_hit = local_matches[0]
            if program_hit is None:
                result["error"] = f"No catalogue program matched “{keyword}”."
                return result

            result["poid"] = program_hit["poid"]
            result["program_url"] = (
                program_hit.get("url")
                or app.catalogue.program_url(catoid, program_hit["poid"])
            )
            cached = app.storage.get_cached_program(
                catoid, int(program_hit["poid"])
            )
            if not cached:
                result["program_title"] = program_hit.get("title")
                result["error"] = (
                    "Matched the official program identity for this STARS "
                    "catalogue year, but its requirement page has not been "
                    "imported yet. In Root → Import USC page, paste this "
                    "program’s URL from the matching catalogue year and upload "
                    "the saved HTML Only file."
                )
                return result
            program = dict(cached.get("data") or {})
            result["program_source_sha256"] = program.get("source_sha256")
            if not program.get("title") and program_hit.get("title"):
                program["title"] = program_hit["title"]
            result["program_title"] = program.get("title")
            result["program_url"] = program.get("url") or result["program_url"]
            sections = report.get("data", {}).get("sections", [])
            valid_indices = [
                index
                for index in (section_indices or [section_index])
                if 0 <= index < len(sections)
            ]
            if valid_indices:
                selected_sections = [sections[index] for index in valid_indices]
                aggregate_section = {
                    "select_from": [
                        token
                        for section in selected_sections
                        for token in section.get("select_from") or []
                    ],
                    "subrequirements": [
                        sub
                        for section in selected_sections
                        for sub in section.get("subrequirements") or []
                    ],
                }
                result["comparison"] = degree_compare.compare_program(
                    aggregate_section, program
                )
        except CatalogueError as exc:
            result["error"] = str(exc)
        return result

    def _auto_catalogue_checks(
        report: dict, catoid: int | None
    ) -> list[dict]:
        """Run catalogue verification for every major/minor target."""
        if not report or catoid is None:
            return []
        checks: list[dict] = []
        for target in _requirement_targets(report, catoid):
            # Build targets without relying on prior check results.
            checks.append(
                _crosscheck_one(
                    report,
                    catoid=catoid,
                    keyword=target["keyword"],
                    kind=target["kind"],
                    section_index=target["index"],
                    section_indices=target.get("indices"),
                )
            )
        return checks

    def _save_report_with_checks(
        user_id: int,
        *,
        filename: str | None,
        catalog_year: str | None,
        summary: dict,
        data: dict,
        checks: list[dict],
    ) -> dict:
        summary = dict(summary or {})
        summary["catalogue_checks"] = checks
        app.storage.save_stars_report(
            user_id,
            filename=filename,
            catalog_year=catalog_year,
            summary=summary,
            data=data,
        )
        return summary

    def _degree_page_context(user) -> dict:
        """Shared STARS/report context for My plan (and legacy /degree)."""
        report = app.storage.get_stars_report(user.id)
        draft = app.storage.get_stars_draft(user.id)
        summary = None
        if report:
            summary = report.get("summary") or stars_parser.summarize(
                report["data"]
            )
        catalogue = _current_catalogue()
        catalogue_context = _catalogue_year_context(catalogue, summary)
        targets = _requirement_targets(
            report,
            catalogue_context["browse_catoid"],
            verification_catoid=catalogue_context["exact_catoid"],
        )
        has_checks = any(target.get("check") for target in targets)
        if (
            catalogue_context["exact_match"]
            and targets
            and all(target.get("check_verified") for target in targets)
        ):
            catalogue_status = "verified"
        elif not catalogue_context["exact_match"] or has_checks:
            catalogue_status = "review"
        else:
            catalogue_status = "pending"
        return {
            "report": report,
            "draft": draft,
            "summary": summary,
            "catalogue": catalogue,
            "targets": targets,
            "crosscheck_label": (
                catalogue_context["exact_label"]
                or catalogue_context["requested_label"]
            ),
            "catalogue_context": catalogue_context,
            "catalogue_status": catalogue_status,
            "term_label": stars_parser.term_label,
            "outstanding_items": stars_parser.outstanding_items,
        }

    @app.route("/degree")
    @login_required
    def degree():
        # Report exploration lives on My plan; keep /degree as a stable alias.
        target = url_for("plan_home")
        fragment = (request.args.get("to") or "").strip()
        if fragment == "catalogue":
            target += "#catalogue-verification"
        return redirect(target)

    @app.route("/degree/stars", methods=["POST"])
    @login_required
    def degree_stars():
        user = current_user()
        file = request.files.get("stars_pdf")
        if file is None or not file.filename:
            flash("Choose your STARS report PDF to upload.", "error")
            return redirect(url_for("plan_home"))
        if not file.filename.lower().endswith(".pdf"):
            flash("Upload the STARS report as a PDF.", "error")
            return redirect(url_for("plan_home"))

        raw = file.read(MAX_STARS_UPLOAD_BYTES + 1)
        if len(raw) > MAX_STARS_UPLOAD_BYTES:
            flash("That file is too large to be a STARS report.", "error")
            return redirect(url_for("plan_home"))
        if not raw:
            flash("That file was empty.", "error")
            return redirect(url_for("plan_home"))

        try:
            data = stars_parser.parse_pdf(raw)
        except Exception as exc:  # pypdf raises a variety of errors
            logger.info("STARS parse failed for user %s: %s", user.id, exc)
            flash(
                "Couldn't read that PDF as a STARS report. Make sure it's the "
                "PDF you downloaded from OASIS/STARS, not a scan or screenshot.",
                "error",
            )
            return redirect(url_for("plan_home"))

        sections = data.get("sections", [])
        if not sections:
            flash(
                "That PDF didn't look like a STARS report — no requirements "
                "were found. Try re-downloading it from STARS.",
                "error",
            )
            return redirect(url_for("plan_home"))

        app.storage.save_stars_draft(
            user.id,
            filename=Path(file.filename).name,
            source="upload",
            data=data,
            original=data,
        )
        app.storage.log_event(
            "info", "degree",
            f"Parsed a STARS report for review "
            f"({len(sections)} requirement sections).",
            user_id=user.id, username=user.username,
        )
        flash(
            "STARS report parsed. Review the values below and confirm — "
            "or override anything that looks wrong.",
            "success",
        )
        return redirect(url_for("degree_confirm"))

    def _parse_optional_float(raw: str | None) -> float | None:
        text = (raw or "").strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    def _apply_confirm_form(data: dict) -> tuple[dict, list[str]]:
        """Read override fields from the confirm form and apply them."""
        header = {
            "student_name": request.form.get("student_name", ""),
            "degree": request.form.get("degree", ""),
            "major": request.form.get("major", ""),
            "minor": request.form.get("minor", ""),
            "catalog_year_label": request.form.get("catalog_year_label", ""),
            "class_level": request.form.get("class_level", ""),
        }
        units = {
            "required": _parse_optional_float(request.form.get("units_required")),
            "earned": _parse_optional_float(request.form.get("units_earned")),
            "in_process": _parse_optional_float(
                request.form.get("units_in_process")
            ),
            "needs": _parse_optional_float(request.form.get("units_needs")),
        }
        section_statuses: dict[int, str] = {}
        section_needs: dict[int, str] = {}
        sub_states: dict[tuple[int, int], str] = {}
        sub_needs: dict[tuple[int, int], str] = {}
        for key, value in request.form.items():
            if key.startswith("section_status_"):
                try:
                    section_statuses[int(key.rsplit("_", 1)[1])] = value
                except ValueError:
                    continue
            elif key.startswith("section_needs_"):
                try:
                    section_needs[int(key.rsplit("_", 1)[1])] = value
                except ValueError:
                    continue
            elif key.startswith("sub_state_"):
                parts = key.split("_")
                # sub_state_{i}_{j}
                try:
                    sub_states[(int(parts[2]), int(parts[3]))] = value
                except (IndexError, ValueError):
                    continue
            elif key.startswith("sub_needs_"):
                parts = key.split("_")
                try:
                    sub_needs[(int(parts[2]), int(parts[3]))] = value
                except (IndexError, ValueError):
                    continue
        return stars_parser.apply_overrides(
            data,
            header=header,
            units=units,
            section_statuses=section_statuses,
            section_needs=section_needs,
            sub_states=sub_states,
            sub_needs=sub_needs,
        )

    @app.route("/degree/confirm", methods=["GET", "POST"])
    @login_required
    def degree_confirm():
        user = current_user()
        draft = app.storage.get_stars_draft(user.id)
        if not draft:
            flash("Nothing to confirm — upload a STARS report first.", "error")
            return redirect(url_for("plan_home"))

        if request.method == "POST":
            updated, changed = _apply_confirm_form(draft["data"])
            summary = stars_parser.summarize(updated)
            report_for_check = {"data": updated, "summary": summary}
            catalogue = _current_catalogue()
            catoid, _cc_label = _crosscheck_catoid(catalogue, summary)
            checks = _auto_catalogue_checks(report_for_check, catoid)
            _save_report_with_checks(
                user.id,
                filename=draft.get("filename"),
                catalog_year=updated.get("header", {}).get(
                    "catalog_year_label"
                ),
                summary=summary,
                data=updated,
                checks=checks,
            )
            app.storage.clear_stars_draft(user.id)
            note = (
                f"Confirmed STARS report"
                f"{' with overrides' if changed else ''}."
            )
            app.storage.log_event(
                "info", "degree", note,
                user_id=user.id, username=user.username,
            )
            verified = sum(1 for c in checks if c.get("comparison"))
            failed = sum(1 for c in checks if c.get("error"))
            if changed:
                flash(
                    f"STARS report saved with {len(changed)} override"
                    f"{'s' if len(changed) != 1 else ''}.",
                    "success",
                )
            else:
                flash("STARS report confirmed and saved.", "success")
            if verified:
                flash(
                    f"Matched offline catalogue sources for {verified} program"
                    f"{'s' if verified != 1 else ''}.",
                    "success",
                )
            elif failed:
                flash(
                    "Saved, but the catalogue source check couldn't finish. "
                    "Use Recheck source after the matching official program page "
                    "has been imported offline.",
                    "error",
                )
            return redirect(url_for("plan_home"))

        catalogue = _current_catalogue()
        summary = stars_parser.summarize(draft["data"])
        return render_template(
            "degree_confirm.html",
            draft=draft,
            summary=summary,
            catalogue=catalogue,
            term_label=stars_parser.term_label,
        )

    @app.route("/degree/confirm/cancel", methods=["POST"])
    @login_required
    def degree_confirm_cancel():
        user = current_user()
        draft = app.storage.get_stars_draft(user.id)
        app.storage.clear_stars_draft(user.id)
        if draft and draft.get("source") == "upload":
            flash("Upload discarded. Nothing was saved.", "success")
        else:
            flash("Edits discarded.", "success")
        return redirect(url_for("plan_home"))

    @app.route("/degree/edit", methods=["GET", "POST"])
    @login_required
    def degree_edit():
        user = current_user()
        report = app.storage.get_stars_report(user.id)
        if not report:
            flash("Upload a STARS report before editing.", "error")
            return redirect(url_for("plan_home"))
        # Editing works from the current saved report; any prior draft is
        # replaced so the user always starts from what's currently shown.
        data = copy.deepcopy(report["data"])
        app.storage.save_stars_draft(
            user.id,
            filename=report.get("filename"),
            source="edit",
            data=data,
            original=copy.deepcopy(data),
        )
        return redirect(url_for("degree_confirm"))

    @app.route("/degree/stars/clear", methods=["POST"])
    @login_required
    def degree_stars_clear():
        user = current_user()
        cleared_report = app.storage.clear_stars_report(user.id)
        app.storage.clear_stars_draft(user.id)
        if cleared_report:
            app.storage.log_event(
                "info", "degree", "Cleared their STARS report.",
                user_id=user.id, username=user.username,
            )
            flash("STARS report removed.", "success")
        else:
            flash("No STARS report to remove.", "error")
        return redirect(url_for("plan_home"))

    @app.route("/degree/catalogue", methods=["POST"])
    @login_required
    def degree_catalogue():
        user = current_user()
        report = app.storage.get_stars_report(user.id)
        if not report:
            flash("Upload and confirm a STARS report first.", "error")
            return redirect(url_for("plan_home"))
        summary = report.get("summary") or {}
        catalogue = _current_catalogue()
        catalogue_context = _catalogue_year_context(catalogue, summary)
        catoid, _cc_label = _crosscheck_catoid(catalogue, summary)
        keyword = (request.form.get("keyword") or "").strip()
        kind = (request.form.get("kind") or "").strip().lower() or None
        try:
            section_index = int(request.form.get("section_index", "-1"))
        except ValueError:
            section_index = -1

        if not keyword:
            flash("Nothing to look up.", "error")
            return redirect(url_for("plan_home"))
        if catoid is None:
            requested = catalogue_context.get("requested_label") or "your STARS year"
            flash(
                f"USC Catalogue {requested} is not available for exact "
                "verification. The current catalogue link is for browsing only.",
                "error",
            )
            return redirect(url_for("plan_home") + "#catalogue-verification")

        matching_target = next(
            (
                target
                for target in _requirement_targets(
                    report, catoid, verification_catoid=catoid
                )
                if target.get("kind") == kind
                and target.get("keyword") == keyword
            ),
            None,
        )

        check = _crosscheck_one(
            report,
            catoid=catoid,
            keyword=keyword,
            kind=kind,
            section_index=section_index,
            section_indices=(matching_target or {}).get("indices"),
        )
        checks = [
            c
            for c in (summary.get("catalogue_checks") or [])
            if not (
                c.get("kind") == check["kind"]
                and c.get("keyword") == check["keyword"]
            )
        ]
        checks.append(check)
        _save_report_with_checks(
            user.id,
            filename=report.get("filename"),
            catalog_year=report.get("catalog_year"),
            summary=summary,
            data=report["data"],
            checks=checks,
        )
        if check.get("error"):
            flash(check["error"], "error")
            app.storage.log_event(
                "info", "degree",
                f"Catalogue reverify failed for “{keyword}”: {check['error']}",
                user_id=user.id, username=user.username,
            )
        else:
            flash(
                f"Reverified “{check.get('program_title') or keyword}”.",
                "success",
            )
            app.storage.log_event(
                "info", "degree",
                f"Reverified “{check.get('program_title') or keyword}” "
                f"against STARS.",
                user_id=user.id, username=user.username,
            )
        return redirect(url_for("plan_home") + "#catalogue-verification")

    # Keep the new guided-planning flow in its own module while reusing this
    # app's established authentication and catalogue helpers.
    from usc_alarm.planner.routes import register_planner_routes

    def _reverify_catalogue_checks(user_id: int) -> None:
        report = app.storage.get_stars_report(user_id)
        if not report:
            return
        summary = dict(report.get("summary") or {})
        catalogue = _current_catalogue()
        catoid, _label = _crosscheck_catoid(catalogue, summary)
        checks = _auto_catalogue_checks(report, catoid)
        _save_report_with_checks(
            user_id,
            filename=report.get("filename"),
            catalog_year=report.get("catalog_year"),
            summary=summary,
            data=report.get("data") or {},
            checks=checks,
        )

    register_planner_routes(
        app,
        login_required=login_required,
        current_user=current_user,
        current_catalogue=_current_catalogue,
        crosscheck_catoid=_crosscheck_catoid,
        reverify_catalogue_checks=_reverify_catalogue_checks,
        degree_page_context=_degree_page_context,
    )

    # --------------------------------------------------------------- admin

    @app.route("/admin")
    @admin_required
    def admin():
        app.poller.save_progress()
        stats_24h = app.storage.stats_since(24)
        stats_7d = app.storage.stats_since(24 * 7)
        series = app.storage.hourly_series(24)
        watch_counts = app.storage.count_watches()

        polls = stats_24h["polls"]
        avg_latency = stats_24h["total_latency_ms"] // polls if polls else 0
        uptime = None
        if app.poller.started_at:
            uptime = _relative_time(app.poller.started_at.isoformat()) \
                .removesuffix(" ago")

        app.storage.purge_expired_invites()
        pending_users = app.storage.list_users_awaiting_approval()
        return render_template(
            "admin.html",
            users=app.storage.list_users(),
            pending_users=pending_users,
            open_invites=app.storage.list_open_invites(),
            max_section_limit=MAX_SECTION_LIMIT,
            basic_section_limit=BASIC_SECTION_LIMIT,
            expanded_section_limit=EXPANDED_SECTION_LIMIT,
            section_limit_unlimited=SECTION_LIMIT_UNLIMITED,
            watch_counts=watch_counts,
            tracked_sections=app.storage.count_tracked_sections(),
            stats_24h=stats_24h,
            stats_7d=stats_7d,
            avg_latency=avg_latency,
            series=series,
            max_series_polls=max([s["polls"] for s in series] or [1]) or 1,
            db_size_kb=app.storage.database_size_bytes() // 1024,
            poll_interval=app.storage.get_setting("poll_interval_seconds", "30"),
            registration_open=app.storage.get_setting("registration_open", "1")
                == "1",
            approval_required=app.storage.approval_required(),
            last_poll_at=(
                app.poller.last_poll_at.isoformat()
                if app.poller.last_poll_at else None
            ),
            last_poll_ms=app.poller.last_poll_ms,
            uptime=uptime,
            recent_events=app.storage.list_events(limit=8),
            smtp=app.storage.get_smtp_public_config(),
        )

    @app.route("/admin/smtp", methods=["POST"])
    @admin_required
    def admin_smtp():
        admin_user = current_user()
        action = request.form.get("action", "")

        if action == "test":
            to_email = request.form.get("test_email", "").strip()
            if not to_email:
                to_email = admin_user.alert_email or ""
            if not to_email or not EMAIL_RE.match(to_email):
                flash("Enter a valid test email address.", "error")
                return redirect(url_for("admin"))
            if not app.storage.smtp_configured():
                flash("Save SMTP settings (with a password) before testing.", "error")
                return redirect(url_for("admin"))
            result = AlertDelivery(app.storage).send_smtp_test(to_email)
            if result.success:
                flash(f"Test email sent to {to_email}.", "success")
            else:
                flash(f"Test email failed: {result.message}", "error")
            return redirect(url_for("admin"))

        host = request.form.get("smtp_host", "").strip()
        port = _parse_int(request.form.get("smtp_port"), default=587, minimum=1)
        user = request.form.get("smtp_user", "").strip()
        from_addr = request.form.get("smtp_from", "").strip() or user
        password = request.form.get("smtp_password", "")

        if not host or not user:
            flash("SMTP host and username are required.", "error")
            return redirect(url_for("admin"))

        app.storage.set_smtp_config(
            host=host,
            port=min(port, 65535),
            user=user,
            from_addr=from_addr,
            password=password.strip() or None,
        )
        app.storage.log_event(
            "info",
            "admin",
            "SMTP settings updated.",
            user_id=admin_user.id,
            username=admin_user.username,
        )
        flash("SMTP settings saved. The password is stored on the server only.", "success")
        return redirect(url_for("admin"))

    @app.route("/admin/poller", methods=["POST"])
    @admin_required
    def admin_poller():
        user = current_user()
        action = request.form.get("action", "")
        if action == "pause":
            app.storage.set_setting("poller_paused", "1")
            app.storage.log_event("warning", "admin", "Poller paused.",
                                  user_id=user.id, username=user.username)
            flash("Poller paused. No checks or alerts until resumed.", "success")
        elif action == "resume":
            app.storage.set_setting("poller_paused", "0")
            app.storage.log_event("info", "admin", "Poller resumed.",
                                  user_id=user.id, username=user.username)
            flash("Poller resumed.", "success")
        elif action == "interval":
            interval = _parse_int(
                request.form.get("poll_interval_seconds"), default=30, minimum=15
            )
            app.storage.set_setting("poll_interval_seconds", str(interval))
            app.storage.log_event(
                "info", "admin", f"Poll interval set to {interval}s.",
                user_id=user.id, username=user.username,
            )
            flash(f"Poll interval set to {interval}s.", "success")
        elif action == "poll-now":
            app.poller.poll_once()
            flash("Manual poll completed.", "success")
        return redirect(url_for("admin"))

    @app.route("/admin/registration", methods=["POST"])
    @admin_required
    def admin_registration():
        user = current_user()
        opening = request.form.get("action") == "open"
        app.storage.set_setting("registration_open", "1" if opening else "0")
        app.storage.log_event(
            "info", "admin",
            f"Registration {'opened' if opening else 'closed'}.",
            user_id=user.id, username=user.username,
        )
        flash(f"Registration {'opened' if opening else 'closed'}.", "success")
        return redirect(url_for("admin"))

    @app.route("/admin/approval", methods=["POST"])
    @admin_required
    def admin_approval_setting():
        user = current_user()
        enabling = request.form.get("action") == "enable"
        app.storage.set_approval_required(enabling)
        app.storage.log_event(
            "info", "admin",
            f"Account approval {'enabled' if enabling else 'disabled'}.",
            user_id=user.id, username=user.username,
        )
        flash(
            "New accounts will require approval."
            if enabling else
            "New accounts are approved automatically.",
            "success",
        )
        return redirect(url_for("admin"))

    @app.route("/admin/invites", methods=["POST"])
    @admin_required
    def admin_invites():
        admin_user = current_user()
        action = request.form.get("action", "send")

        if action == "revoke":
            invite_id = _parse_int(request.form.get("invite_id"), default=0,
                                   minimum=0)
            if app.storage.revoke_invite(invite_id):
                flash("Invite revoked. The link no longer works.", "success")
            else:
                flash("Invite not found.", "error")
            return redirect(url_for("admin"))

        email = request.form.get("email", "").strip()
        if not EMAIL_RE.match(email):
            flash("Enter a valid email address to invite.", "error")
            return redirect(url_for("admin"))
        if not app.storage.smtp_configured():
            flash(
                "Configure outgoing email (SMTP) below before sending "
                "invites.",
                "error",
            )
            return redirect(url_for("admin"))

        token = app.storage.create_invite(email, admin_user.username)
        invite_url = url_for("register", invite=token, _external=True)
        result = AlertDelivery(app.storage).send_invite(
            email, invite_url, admin_user.username, INVITE_TTL_DAYS
        )
        if result.success:
            app.storage.log_event(
                "info", "admin", f"Invited {email}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(
                f"Invite emailed to {email}. Whoever uses the link is "
                "approved automatically.",
                "success",
            )
        else:
            # Don't leave a live token behind if the mail never went out.
            for invite in app.storage.list_open_invites():
                if invite.email.lower() == email.lower():
                    app.storage.revoke_invite(invite.id)
            app.storage.log_event(
                "error", "admin",
                f"Failed to email invite to {email}: {result.message}",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(f"Couldn't send the invite: {result.message}", "error")
        return redirect(url_for("admin"))

    @app.route("/admin/users/<int:user_id>/permissions", methods=["POST"])
    @admin_required
    def admin_user_permissions(user_id: int):
        admin_user = current_user()
        target = app.storage.get_user(user_id)
        if target is None:
            flash("User not found.", "error")
            return redirect(url_for("admin"))

        # Regular admins cannot change Root Admin capacity or access.
        if target.is_root_admin and not admin_user.is_root_admin:
            flash(
                "Regular admins can't change the Root Admin account.",
                "error",
            )
            return redirect(url_for("admin"))

        level = request.form.get("permission_level", "").strip()
        changes = []

        # Admin accounts keep the admin tier; only their limit is editable —
        # except an admin editing their own stored privilege level (used when
        # they demote themselves).
        editing_own_level = (
            target.id == admin_user.id
            and target.is_admin
            and not target.is_root_admin
        )
        if level and (not target.is_admin or editing_own_level):
            if level not in PERMISSION_LEVELS:
                flash("Unknown permission level.", "error")
                return redirect(url_for("admin"))
            if level != target.permission_level:
                app.storage.set_user_permission_level(target.id, level)
                changes.append(f"level → {level}")

        raw_limit = request.form.get("section_limit", "").strip()
        if not raw_limit:
            raw_limit = request.form.get("course_limit", "").strip()
        no_limit = bool(request.form.get("no_limit"))

        # Resolve the level that will apply after this save (for clamping).
        effective_level = target.permission_level
        if level and not target.is_admin and level in PERMISSION_LEVELS:
            effective_level = level

        if no_limit:
            before = target.course_limit
            app.storage.set_user_section_limit(
                target.id, SECTION_LIMIT_UNLIMITED,
            )
            after = app.storage.get_user(target.id).course_limit
            if after != before:
                if after == SECTION_LIMIT_UNLIMITED:
                    changes.append("section limit → unlimited")
                else:
                    changes.append(f"section limit → {after}")
        elif raw_limit:
            limit = _parse_int(
                raw_limit,
                default=(target.course_limit or BASIC_SECTION_LIMIT),
                minimum=1,
            )
            limit = min(limit, MAX_SECTION_LIMIT)
            if (
                not target.is_admin
                and effective_level == PERMISSION_EXPANDED
            ):
                limit = min(limit, EXPANDED_SECTION_LIMIT)
            if limit != target.course_limit:
                app.storage.set_user_section_limit(target.id, limit)
                changes.append(f"section limit → {limit}")

        if changes:
            summary = ", ".join(changes)
            app.storage.log_event(
                "info", "admin",
                f"Updated permissions for {target.username}: {summary}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(f"Updated {target.username}: {summary}.", "success")
        else:
            flash(f"No permission changes for {target.username}.", "success")
        return redirect(url_for("admin"))

    @app.route("/admin/users/<int:user_id>/approval", methods=["POST"])
    @admin_required
    def admin_user_approval(user_id: int):
        admin_user = current_user()
        target = app.storage.get_user(user_id)
        action = request.form.get("action", "")
        note = request.form.get("note", "").strip()

        if target is None:
            flash("User not found.", "error")
            return redirect(url_for("admin"))
        if target.id == admin_user.id:
            flash("You can't change approval on your own account.", "error")
            return redirect(url_for("admin"))
        if target.is_admin:
            flash("Admin accounts don't need approval.", "error")
            return redirect(url_for("admin"))

        if action == "approve":
            app.storage.set_user_approval_status(target.id, APPROVAL_APPROVED)
            emailed = send_approval_email(target, "approved")
            app.storage.log_event(
                "info", "admin", f"Approved account {target.username}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(
                f"Approved {target.username}."
                + (" Email sent." if emailed else " (No email sent — SMTP off or no address.)"),
                "success",
            )
        elif action == "reject":
            app.storage.set_user_approval_status(target.id, APPROVAL_REJECTED)
            emailed = send_approval_email(target, "rejected", note)
            app.storage.log_event(
                "warning", "admin", f"Rejected account {target.username}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(
                f"Rejected {target.username}."
                + (" Email sent." if emailed else " (No email sent — SMTP off or no address.)"),
                "success",
            )
        elif action == "request-info":
            if not note:
                flash("Add a short note explaining what you need.", "error")
                return redirect(url_for("admin"))
            app.storage.set_user_approval_status(
                target.id, APPROVAL_INFO_REQUESTED
            )
            emailed = send_approval_email(target, "info", note)
            app.storage.log_event(
                "info", "admin",
                f"Requested more info from {target.username}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            if emailed:
                flash(f"Asked {target.username} for more info by email.",
                      "success")
            else:
                flash(
                    f"Marked {target.username} as needing info, but couldn't "
                    "send email (configure SMTP or check their address).",
                    "error",
                )
        else:
            flash("Unknown approval action.", "error")
        return redirect(url_for("admin"))

    @app.route("/admin/users/<int:user_id>", methods=["POST"])
    @admin_required
    def admin_user_action(user_id: int):
        admin_user = current_user()
        target = app.storage.get_user(user_id)
        action = request.form.get("action", "")
        if target is None:
            flash("User not found.", "error")
            return redirect(url_for("admin"))

        self_demote = (
            target.id == admin_user.id
            and action == "toggle-admin"
            and target.is_admin
            and not target.is_root_admin
        )
        if target.id == admin_user.id and action not in (
            "reset-password",
        ) and not self_demote:
            flash("You can't modify your own account here.", "error")
            return redirect(url_for("admin"))

        # Regular admins cannot touch the Root Admin account at all.
        if target.is_root_admin and not admin_user.is_root_admin:
            flash(
                "Regular admins can't change the Root Admin account.",
                "error",
            )
            return redirect(url_for("admin"))

        if target.is_root_admin and action in (
            "toggle-admin", "toggle-disabled", "delete",
        ):
            flash(
                "The Root Admin account can't be revoked, disabled, or deleted.",
                "error",
            )
            return redirect(url_for("admin"))

        # Only Root Admin manages other admins (promote / revoke / disable /
        # delete / reset password). Normal admins may still manage non-admins
        # and may demote themselves.
        if not admin_user.is_root_admin and not self_demote and (
            action == "toggle-admin"
            or (target.is_admin and action in (
                "toggle-disabled", "delete", "reset-password",
            ))
        ):
            flash(
                "Only the Root Admin can manage other admin accounts.",
                "error",
            )
            return redirect(url_for("admin"))

        if action == "toggle-admin":
            demoting = target.is_admin
            try:
                app.storage.set_user_admin(target.id, not target.is_admin)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin"))
            if not demoting:
                # Promoting to admin also clears any pending gate.
                app.storage.set_user_approval_status(
                    target.id, APPROVAL_APPROVED
                )
            # When demoting, apply any privilege level chosen on the form.
            if demoting:
                level = request.form.get("permission_level", "").strip()
                if level in PERMISSION_LEVELS:
                    app.storage.set_user_permission_level(target.id, level)
            verb = "granted to" if not demoting else "revoked from"
            app.storage.log_event(
                "warning", "admin", f"Admin {verb} {target.username}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            if self_demote:
                flash(
                    "Admin access removed from your account. You're now a "
                    f"{app.storage.get_user(target.id).permission_level} user.",
                    "success",
                )
                return redirect(url_for("dashboard"))
            flash(f"Admin {verb} {target.username}.", "success")
        elif action == "toggle-disabled":
            try:
                app.storage.set_user_disabled(target.id, not target.is_disabled)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin"))
            verb = "disabled" if not target.is_disabled else "re-enabled"
            app.storage.log_event(
                "warning", "admin", f"Account {target.username} {verb}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(f"Account {target.username} {verb}.", "success")
        elif action == "reset-password":
            new_password = secrets.token_urlsafe(9)
            app.storage.set_user_password(target.id, new_password)
            app.storage.log_event(
                "warning", "admin", f"Password reset for {target.username}.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(
                f"New password for {target.username}: {new_password} "
                "(share it securely; they should change it after signing in)",
                "success",
            )
        elif action == "delete":
            try:
                app.storage.delete_user(target.id)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("admin"))
            app.storage.log_event(
                "warning", "admin",
                f"Account {target.username} deleted with all watches.",
                user_id=admin_user.id, username=admin_user.username,
            )
            flash(f"Account {target.username} deleted.", "success")
        return redirect(url_for("admin"))

    @app.route("/admin/logs")
    @admin_required
    def admin_logs():
        level = request.args.get("level") or None
        category = request.args.get("category") or None
        query = request.args.get("q", "").strip() or None
        page = _parse_int(request.args.get("page"), default=1, minimum=1)
        per_page = 50

        total = app.storage.count_events(level=level, category=category,
                                         query=query)
        events = app.storage.list_events(
            level=level, category=category, query=query,
            limit=per_page, offset=(page - 1) * per_page,
        )
        return render_template(
            "logs.html",
            events=events,
            level=level or "",
            category=category or "",
            query=query or "",
            page=page,
            total=total,
            pages=max(1, (total + per_page - 1) // per_page),
        )

    # -------------------------------------------------------- root portal

    def _data_dir() -> Path:
        return Path(app.storage.db_path).parent

    def _root_portal_context(browse: str = "data") -> dict:
        data_dir = _data_dir()
        audit_status = audit_log.status(app)
        catalogue_years = catalogue_imports.catalogue_year_choices(
            app.storage, data_dir
        )
        reference_counts = app.storage.catalogue_reference_counts()
        indexed_years = [
            row for row in catalogue_years if row.get("program_count") is not None
        ]
        staged = updater.staged_info(data_dir)
        upload = updater.upload_path(data_dir)
        uploaded = None
        if upload.is_file():
            try:
                uploaded = updater.validate_archive(upload)
            except ValueError as exc:
                uploaded = updater.PackageInfo(
                    filename=upload.name,
                    size_bytes=upload.stat().st_size,
                    sha256="",
                    member_count=0,
                    unpacked_bytes=0,
                    error=str(exc),
                )
        host = diagnostics.collect_diagnostics_cached(
            updater.get_app_root(), data_dir,
        )
        uptime = None
        if app.poller.started_at:
            uptime = _relative_time(app.poller.started_at.isoformat()) \
                .removesuffix(" ago")
        browser = diagnostics.list_directory(
            browse or "data", updater.get_app_root(),
        )
        settings = app.storage.get_settings()
        return {
            "audit": audit_status,
            "app_version": updater.current_version(),
            "python_version": updater.python_version(),
            "app_root": str(updater.get_app_root()),
            "uptime": uptime,
            "poll_interval": settings.get("poll_interval_seconds", "30"),
            "registration_open": settings.get("registration_open", "1") == "1",
            "approval_required": settings.get("approval_required", "0") == "1",
            "maintenance_mode": settings.get("maintenance_mode", "0") == "1",
            "maintenance_message": settings.get("maintenance_message", "") or "",
            "hide_plan": settings.get("hide_plan", "0") == "1",
            "hide_explore": settings.get("hide_explore", "0") == "1",
            "hide_sub_programs": settings.get("hide_sub_programs", "0") == "1",
            "hide_sub_graduate": settings.get("hide_sub_graduate", "0") == "1",
            "hide_schedule": settings.get("hide_schedule", "0") == "1",
            "hide_sub_find_classes": settings.get("hide_sub_find_classes", "0") == "1",
            "hide_sub_seat_alerts": settings.get("hide_sub_seat_alerts", "0") == "1",
            "hide_ratings": settings.get("hide_ratings", "0") == "1",
            "hide_extension": settings.get("hide_extension", "0") == "1",
            "advanced_open": "path" in request.args,
            "user_count": app.storage.count_users(),
            "watch_counts": app.storage.count_watches(),
            "tracked_sections": app.storage.count_tracked_sections(),
            "db_size": diagnostics.format_bytes(
                app.storage.database_size_bytes()
            ),
            "smtp_configured": app.storage.smtp_configured(),
            "uploaded": uploaded,
            "staged": staged,
            "backup_ready": updater.backup_exists(data_dir),
            "server": server_host.status(data_dir, updater.get_app_root()),
            "max_upload_mb": updater.MAX_ARCHIVE_BYTES // (1024 * 1024),
            "max_browser_upload_mb": (
                diagnostics.MAX_BROWSER_UPLOAD_BYTES // (1024 * 1024)
            ),
            "max_catalogue_upload_mb": (
                catalogue_imports.MAX_WEB_HTML_BYTES // (1024 * 1024)
            ),
            "catalogue_years": catalogue_years,
            "catalogue_import_status": {
                **reference_counts,
                "indexed_years": len(indexed_years),
                "searchable_programs": sum(
                    int(row.get("program_count") or 0) for row in indexed_years
                ),
            },
            "catalogue_import_form": session.pop(
                "root_catalogue_import_form", {}
            ),
            "catalogue_import_result": session.pop(
                "root_catalogue_result", None
            ),
            "recent_root_events": app.storage.list_events(
                limit=10, category="root",
            ),
            "host": host,
            "mem": host.memory,
            "browser": browser,
            "fmt_bytes": diagnostics.format_bytes,
            "fmt_duration": diagnostics.format_duration,
        }

    @app.route("/root")
    @root_admin_required
    def root_portal():
        browse = request.args.get("path", "data")
        return render_template(
            "root.html", **_root_portal_context(browse),
        )

    @app.route("/root/accounts")
    @root_admin_required
    def root_accounts():
        actor = session_user()
        users = [
            user for user in app.storage.list_users() if user.id != actor.id
        ]
        return render_template(
            "root_accounts.html",
            users=users,
            acting_as_user=acting_as_user(),
        )

    @app.route("/root/accounts/open", methods=["POST"])
    @root_admin_required
    def root_accounts_open():
        actor = session_user()
        raw_id = request.form.get("user_id", "").strip()
        try:
            target_id = int(raw_id)
        except ValueError:
            flash("Invalid account.", "error")
            return redirect(url_for("root_accounts"))
        if target_id == actor.id:
            flash("That's your own account — use the normal site for it.", "error")
            return redirect(url_for("root_accounts"))
        target = app.storage.get_user(target_id)
        if target is None:
            flash("Account not found.", "error")
            return redirect(url_for("root_accounts"))
        session["acting_as_user_id"] = target.id
        if hasattr(g, "_acting_as_user"):
            delattr(g, "_acting_as_user")
        app.storage.log_event(
            "info",
            "root",
            f"Opened account workspace for {target.username}.",
            user_id=actor.id,
            username=actor.username,
        )
        flash(
            f"You are now in {target.username}'s workspace. "
            "Exit from the banner when you're done.",
            "success",
        )
        return redirect(url_for("dashboard"))

    @app.route("/root/accounts/exit", methods=["POST"])
    @root_admin_required
    def root_accounts_exit():
        actor = session_user()
        target = acting_as_user()
        session.pop("acting_as_user_id", None)
        if hasattr(g, "_acting_as_user"):
            delattr(g, "_acting_as_user")
        if target is not None:
            app.storage.log_event(
                "info",
                "root",
                f"Left account workspace for {target.username}.",
                user_id=actor.id,
                username=actor.username,
            )
        return redirect(url_for("root_accounts"))

    @app.route("/root/catalogue/import", methods=["POST"])
    @root_admin_required
    def root_catalogue_import():
        user = current_user()
        return_to_import = url_for("root_portal") + "#catalogue-import"

        def remember_form(*, keep_url: bool = True) -> None:
            state = {
                "custom_catalogue_label": (
                    (request.form.get("custom_catalogue_label") or "")[:16]
                    if keep_url
                    else ""
                ),
                "source_url": (
                    (request.form.get("source_url") or "")[:1000]
                    if keep_url
                    else ""
                ),
            }
            session["root_catalogue_import_form"] = state

        def show_result(category: str, heading: str, message: str) -> None:
            session["root_catalogue_result"] = {
                "category": category,
                "heading": heading[:100],
                "message": message[:600],
            }

        metadata_warning = False
        try:
            source_url = (request.form.get("source_url") or "").strip()
            identity = catalogue_imports.classify_source_url(source_url)
            catoid = identity.catoid
            selected_kind = identity.kind

            years = catalogue_imports.catalogue_year_choices(
                app.storage, _data_dir()
            )
            known = next(
                (row for row in years if int(row["catoid"]) == catoid),
                None,
            )
            if known is None:
                catalogue_label = catalogue_imports.normalize_catalogue_label(
                    request.form.get("custom_catalogue_label") or ""
                )
            else:
                catalogue_label = str(known["label"])

            upload = request.files.get("catalogue_html")
            if upload is None or not upload.filename:
                raise catalogue_imports.CatalogueImportError(
                    "Choose the USC page you saved as an HTML file."
                )
            if Path(upload.filename).suffix.lower() not in {".html", ".htm"}:
                raise catalogue_imports.CatalogueImportError(
                    "Choose an .html or .htm file saved from the USC catalogue."
                )

            if not catalogue_import_lock.acquire(blocking=False):
                remember_form()
                show_result(
                    "error",
                    "Another import is running",
                    "Try this page again in a moment.",
                )
                return redirect(return_to_import)

            temp_path: Path | None = None
            try:
                temp_path = catalogue_imports.save_temporary_html(
                    upload.stream, _data_dir()
                )
                outcome = catalogue_imports.import_saved_page(
                    temp_path,
                    expected_kind=selected_kind,
                    source_url=source_url,
                    catoid=catoid,
                    catalogue_label=catalogue_label,
                    storage=app.storage,
                    catalogue_client=app.catalogue,
                )
                try:
                    catalogue_imports.register_catalogue_year(
                        app.storage,
                        catoid=catoid,
                        catalogue_label=catalogue_label,
                    )
                except (OSError, sqlite3.Error, ValueError):
                    metadata_warning = True
                    logger.exception(
                        "Imported USC page but could not register catalogue year"
                    )
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning(
                            "Could not remove temporary USC catalogue upload: %s",
                            temp_path,
                        )
                catalogue_import_lock.release()

        except (
            catalogue_imports.CatalogueImportError,
            OverflowError,
            OSError,
            sqlite3.Error,
            ValueError,
        ) as exc:
            message = str(exc).strip() or "OpenSeats could not import this page."
            message = re.sub(r"[\x00-\x1f\x7f]+", " ", message)[:400]
            try:
                app.storage.log_event(
                    "warning",
                    "root",
                    f"USC catalogue import rejected: {message}",
                    user_id=user.id,
                    username=user.username,
                )
            except sqlite3.Error:
                logger.warning("Could not log rejected USC catalogue import")
            remember_form()
            show_result("error", "Couldn’t import this file", message)
            return redirect(return_to_import)

        try:
            app.storage.log_event(
                "warning" if outcome.category == "warning" else "info",
                "root",
                outcome.event_message,
                user_id=user.id,
                username=user.username,
            )
        except sqlite3.Error:
            logger.warning("Could not log successful USC catalogue import")
        remember_form(keep_url=False)
        show_result(outcome.category, outcome.heading, outcome.message)
        if metadata_warning:
            session["root_catalogue_result"]["message"] += (
                " The page imported, but the year list could not be refreshed."
            )
        return redirect(return_to_import)

    @app.route("/root/upload", methods=["POST"])
    @root_admin_required
    def root_upload():
        user = current_user()
        data_dir = _data_dir()
        file = request.files.get("package")
        if file is None or not file.filename:
            flash("Choose a .tar.gz package to upload.", "error")
            return redirect(url_for("root_portal"))
        filename = Path(file.filename).name
        if not filename.lower().endswith((".tar.gz", ".tgz")):
            flash("Upload a .tar.gz (or .tgz) package only.", "error")
            return redirect(url_for("root_portal"))

        dest = updater.upload_path(data_dir)
        updater.updates_dir(data_dir)
        # Replace any previous upload / staging before writing.
        try:
            if dest.exists():
                dest.unlink()
            updater.clear_dir(updater.staging_path(data_dir))
            file.save(dest)
        except OSError as exc:
            flash(f"Could not save upload: {exc}", "error")
            return redirect(url_for("root_portal"))

        try:
            info = updater.stage_archive(dest, data_dir)
        except ValueError as exc:
            if dest.exists():
                dest.unlink()
            flash(str(exc), "error")
            app.storage.log_event(
                "warning", "root",
                f"Rejected update package: {exc}",
                user_id=user.id, username=user.username,
            )
            return redirect(url_for("root_portal"))

        version_bit = (
            f" (claims v{info.version_hint})" if info.version_hint else ""
        )
        app.storage.log_event(
            "info", "root",
            f"Staged update package{version_bit}: "
            f"{info.member_count} files, sha256 {info.sha256[:12]}…",
            user_id=user.id, username=user.username,
        )
        flash(
            f"Package staged{version_bit}. Review the checksum, then install.",
            "success",
        )
        return redirect(url_for("root_portal"))

    @app.route("/root/files/upload", methods=["POST"])
    @root_admin_required
    def root_files_upload():
        user = current_user()
        rel_dir = (request.form.get("path") or "").strip()
        if not rel_dir:
            flash("Choose a folder under data/ first.", "error")
            return redirect(url_for("root_portal", path="data"))
        file = request.files.get("file")
        if file is None or not file.filename:
            flash("Choose a file to upload into data/.", "error")
            return redirect(url_for("root_portal", path=rel_dir or "data"))
        try:
            saved = diagnostics.save_browser_upload(
                rel_dir, file.filename, file.stream,
                app_root=updater.get_app_root(),
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("root_portal", path=rel_dir))
        except OSError as exc:
            flash(f"Upload failed: {exc}", "error")
            return redirect(url_for("root_portal", path=rel_dir))
        app.storage.log_event(
            "info", "root", f"Browser upload saved: {saved}",
            user_id=user.id, username=user.username,
        )
        flash(f"Uploaded {Path(saved).name}.", "success")
        return redirect(url_for("root_portal", path=rel_dir))

    @app.route("/root/files/action", methods=["POST"])
    @root_admin_required
    def root_files_action():
        user = current_user()
        action = request.form.get("action", "").strip()
        current_path = request.form.get("path", "data").strip() or "data"

        if action == "mkdir":
            name = request.form.get("name", "").strip()
            try:
                created = diagnostics.mkdir_browser(
                    current_path, name, app_root=updater.get_app_root(),
                )
            except (ValueError, FileExistsError, OSError) as exc:
                flash(str(exc), "error")
                return redirect(url_for("root_portal", path=current_path))
            app.storage.log_event(
                "info", "root", f"Created folder {created}",
                user_id=user.id, username=user.username,
            )
            flash(f"Created folder {name}.", "success")
            return redirect(url_for("root_portal", path=current_path))

        if action == "delete":
            target = request.form.get("target", "").strip()
            try:
                deleted = diagnostics.delete_browser_file(
                    target, app_root=updater.get_app_root(),
                )
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("root_portal", path=current_path))
            except OSError as exc:
                flash(f"Delete failed: {exc}", "error")
                return redirect(url_for("root_portal", path=current_path))
            app.storage.log_event(
                "warning", "root", f"Deleted {deleted}",
                user_id=user.id, username=user.username,
            )
            flash(f"Deleted {Path(deleted).name}.", "success")
            return redirect(url_for("root_portal", path=current_path))

        flash("Unknown file action.", "error")
        return redirect(url_for("root_portal", path=current_path))

    def _host_action(action: str, user, data_dir: Path):
        """Server maintenance requests, carried out by the root helper."""

        back = redirect(url_for("root_portal") + "#server")
        if not server_host.watcher_enabled():
            flash(
                "The maintenance helper isn't set up on the server yet. "
                "Run the one-time command shown on the Server updates card first.",
                "error",
            )
            return back
        if action == "reboot":
            if request.form.get("confirm", "").strip().upper() != "REBOOT":
                flash("Type REBOOT to confirm a server reboot.", "error")
                return back
            names, note = ("reboot",), "Server reboot requested."
            message = ("Rebooting the server. The site will be down for about "
                       "a minute; refresh after that.")
        elif action == "os-upgrade":
            then_reboot = request.form.get("reboot_if_needed") == "1"
            names = ("upgrade-reboot",) if then_reboot else ("upgrade",)
            note = "Server updates requested" + (
                " (reboot if needed)." if then_reboot else "."
            )
            message = ("Installing updates in the background. This usually takes "
                       "a few minutes; refresh this card to see progress.")
            if then_reboot:
                message += " If Ubuntu needs a reboot, the site will then be down for about a minute."
        else:
            on = request.form.get("value") == "on"
            names = (f"{action}-{'on' if on else 'off'}",)
            label = ("Automatic security updates" if action == "autoupdate"
                     else "Automatic reboots")
            note = f"{label} turned {'on' if on else 'off'}."
            message = note + " The change takes a few seconds to apply."
        server_host.request(data_dir, *names)
        app.storage.log_event(
            "warning" if names[0] in ("reboot", "upgrade-reboot") else "info", "root", note,
            user_id=user.id, username=user.username,
        )
        flash(message, "success")
        return back

    @app.route("/root/action", methods=["POST"])
    @root_admin_required
    def root_action():
        user = current_user()
        data_dir = _data_dir()
        action = request.form.get("action", "").strip()

        if action == "install":
            confirm = request.form.get("confirm", "").strip().upper()
            if confirm != "INSTALL":
                flash('Type INSTALL to confirm the update.', "error")
                return redirect(url_for("root_portal"))
            run_pip = request.form.get("run_pip") == "1"
            result = updater.install_staged(
                data_dir, run_pip=run_pip, restart=True,
            )
            level = "info" if result.success else "error"
            app.storage.log_event(
                level, "root", result.message,
                user_id=user.id, username=user.username,
            )
            flash(result.message, "success" if result.success else "error")
            return redirect(url_for("root_portal"))

        if action == "rollback":
            confirm = request.form.get("confirm", "").strip().upper()
            if confirm != "ROLLBACK":
                flash("Type ROLLBACK to confirm.", "error")
                return redirect(url_for("root_portal"))
            result = updater.rollback_from_backup(data_dir, restart=True)
            level = "warning" if result.success else "error"
            app.storage.log_event(
                level, "root", result.message,
                user_id=user.id, username=user.username,
            )
            flash(result.message, "success" if result.success else "error")
            return redirect(url_for("root_portal"))

        if action == "clear-package":
            updater.clear_update_artifacts(data_dir, keep_backup=True)
            flash("Cleared staged upload.", "success")
            return redirect(url_for("root_portal"))

        if action == "maintenance":
            enabled = request.form.get("enabled") == "1"
            message = request.form.get("message", "").strip()[:280]
            app.storage.set_setting(
                "maintenance_mode", "1" if enabled else "0",
            )
            app.storage.set_setting("maintenance_message", message)
            state = "on" if enabled else "off"
            app.storage.log_event(
                "warning", "root",
                f"Maintenance mode turned {state}.",
                user_id=user.id, username=user.username,
            )
            flash(f"Maintenance mode is now {state}.", "success")
            return redirect(url_for("root_portal"))

        if action == "poller":
            sub = request.form.get("subaction", "")
            if sub == "pause":
                app.storage.set_setting("poller_paused", "1")
                flash("Poller paused.", "success")
            elif sub == "resume":
                app.storage.set_setting("poller_paused", "0")
                flash("Poller resumed.", "success")
            elif sub == "poll-now":
                app.poller.poll_once()
                flash("Poll completed.", "success")
            elif sub == "interval":
                seconds = _parse_int(
                    request.form.get("poll_interval_seconds"),
                    default=30, minimum=15,
                )
                app.storage.set_setting("poll_interval_seconds", str(seconds))
                flash(f"Poll interval set to {seconds}s.", "success")
            else:
                flash("Unknown poller action.", "error")
                return redirect(url_for("root_portal"))
            app.storage.log_event(
                "info", "root", f"Root poller control: {sub}",
                user_id=user.id, username=user.username,
            )
            return redirect(url_for("root_portal"))

        if action == "registration":
            open_reg = request.form.get("open") == "1"
            app.storage.set_setting(
                "registration_open", "1" if open_reg else "0",
            )
            flash(
                "Registration opened." if open_reg else "Registration closed.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "approval":
            required = request.form.get("required") == "1"
            app.storage.set_approval_required(required)
            flash(
                "Account approval required."
                if required else "Account approval turned off.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "features":
            shown = set(request.form.getlist("show"))
            alarms, search = "alarms" in shown, "search" in shown
            programs, graduate = "programs" in shown, "graduate" in shown
            for key, visible in {
                "hide_schedule": alarms or search,
                "hide_sub_seat_alerts": alarms,
                "hide_sub_find_classes": search,
                "hide_ratings": "ratings" in shown,
                "hide_extension": "extension" in shown,
                "hide_plan": "plan" in shown,
                "hide_explore": programs or graduate,
                "hide_sub_programs": programs,
                "hide_sub_graduate": graduate,
            }.items():
                app.storage.set_setting(key, "0" if visible else "1")
            if not alarms:
                app.poller.stop()
            elif start_poller:
                app.poller.start()
            app.storage.log_event(
                "info", "root",
                "Features shown: " + (", ".join(sorted(shown)) or "none"),
                user_id=user.id, username=user.username,
            )
            flash("Features saved.", "success")
            return redirect(url_for("root_portal"))

        if action == "hide_plan":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_plan", "1" if hidden else "0")
            app.storage.log_event(
                "info", "root",
                "My plan section hidden." if hidden else "My plan section visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "My plan section hidden." if hidden else "My plan section visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_explore":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_explore", "1" if hidden else "0")
            app.storage.log_event(
                "info", "root",
                "Explore section hidden." if hidden else "Explore section visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Explore section hidden." if hidden else "Explore section visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_sub_programs":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_sub_programs", "1" if hidden else "0")
            app.storage.log_event(
                "info", "root",
                "Programs sub-tab hidden." if hidden else "Programs sub-tab visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Programs sub-tab hidden." if hidden else "Programs sub-tab visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_sub_graduate":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_sub_graduate", "1" if hidden else "0")
            app.storage.log_event(
                "info", "root",
                "Graduate goal sub-tab hidden." if hidden else "Graduate goal sub-tab visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Graduate goal sub-tab hidden." if hidden else "Graduate goal sub-tab visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_schedule":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_schedule", "1" if hidden else "0")
            hide_alerts = app.storage.get_setting("hide_sub_seat_alerts", "0") == "1"
            if hidden or hide_alerts:
                app.poller.stop()
            elif start_poller:
                app.poller.start()
            app.storage.log_event(
                "info", "root",
                "Schedule section hidden." if hidden else "Schedule section visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Schedule section hidden." if hidden else "Schedule section visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_sub_find_classes":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_sub_find_classes", "1" if hidden else "0")
            app.storage.log_event(
                "info", "root",
                "Find classes sub-tab hidden." if hidden else "Find classes sub-tab visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Find classes sub-tab hidden." if hidden else "Find classes sub-tab visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "hide_sub_seat_alerts":
            hidden = request.form.get("hidden") == "1"
            app.storage.set_setting("hide_sub_seat_alerts", "1" if hidden else "0")
            hide_sched = app.storage.get_setting("hide_schedule", "0") == "1"
            if hidden or hide_sched:
                app.poller.stop()
            elif start_poller:
                app.poller.start()
            app.storage.log_event(
                "info", "root",
                "Seat alerts sub-tab hidden." if hidden else "Seat alerts sub-tab visible.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Seat alerts sub-tab hidden." if hidden else "Seat alerts sub-tab visible.",
                "success",
            )
            return redirect(url_for("root_portal"))

        if action == "purge-logs":
            removed = app.storage.purge_old_data()
            flash(f"Pruned {removed} old log/stat rows.", "success")
            app.storage.log_event(
                "info", "root", f"Manual purge removed {removed} rows.",
                user_id=user.id, username=user.username,
            )
            return redirect(url_for("root_portal"))

        if action == "vacuum":
            try:
                with app.storage._connect() as conn:
                    conn.execute("VACUUM")
                flash("Database vacuum completed.", "success")
                app.storage.log_event(
                    "info", "root", "Database vacuumed.",
                    user_id=user.id, username=user.username,
                )
            except sqlite3.Error as exc:
                flash(f"Vacuum failed: {exc}", "error")
            return redirect(url_for("root_portal"))

        if action == "memory-gc":
            collected, detail = diagnostics.force_python_gc()
            diagnostics.clear_diagnostics_cache()
            app.storage.log_event(
                "info", "root",
                f"Python GC: {detail}",
                user_id=user.id, username=user.username,
            )
            flash(detail, "success")
            return redirect(url_for("root_portal") + "#memory")

        if action == "memory-drop-caches":
            level = _parse_int(request.form.get("level"), default=3, minimum=1)
            level = min(level, 3)
            ok, message = diagnostics.reclaim_page_cache(level)
            diagnostics.clear_diagnostics_cache()
            app.storage.log_event(
                "info" if ok else "warning", "root",
                f"drop_caches({level}): {message}",
                user_id=user.id, username=user.username,
            )
            flash(message, "success" if ok else "error")
            return redirect(url_for("root_portal") + "#memory")

        if action == "memory-trim":
            # Soft reclaim path for e2-micro: prune DB noise, vacuum, GC.
            removed = app.storage.purge_old_data()
            vacuum_ok = True
            vacuum_msg = ""
            try:
                with app.storage._connect() as conn:
                    conn.execute("VACUUM")
            except sqlite3.Error as exc:
                vacuum_ok = False
                vacuum_msg = str(exc)
            _collected, gc_detail = diagnostics.force_python_gc()
            drop_ok, drop_msg = diagnostics.reclaim_page_cache(3)
            diagnostics.clear_diagnostics_cache()
            parts = [
                f"pruned {removed} log/stat rows",
                "vacuumed DB" if vacuum_ok else f"vacuum failed ({vacuum_msg})",
                gc_detail,
            ]
            if drop_ok:
                parts.append(drop_msg)
            elif "cannot write" not in drop_msg.lower():
                parts.append(drop_msg)
            summary = "Memory trim: " + "; ".join(parts)
            app.storage.log_event(
                "info", "root", summary,
                user_id=user.id, username=user.username,
            )
            flash(summary, "success" if vacuum_ok else "error")
            return redirect(url_for("root_portal") + "#memory")
        if action == "restart":
            confirm = request.form.get("confirm", "").strip().upper()
            if confirm != "RESTART":
                flash("Type RESTART to confirm a service restart.", "error")
                return redirect(url_for("root_portal"))
            app.storage.log_event(
                "warning", "root", "Manual service restart requested.",
                user_id=user.id, username=user.username,
            )
            flash(
                "Restart scheduled. Refresh in a few seconds.",
                "success",
            )
            updater.schedule_process_exit()
            return redirect(url_for("root_portal"))

        if action in ("reboot", "os-upgrade", "autoupdate", "autoreboot"):
            return _host_action(action, user, data_dir)

        flash("Unknown action.", "error")
        return redirect(url_for("root_portal"))

    # ------------------------------------------------------------- privacy

    @app.route("/privacy")
    def privacy():
        """Public privacy policy for the website and browser extension.

        The Chrome Web Store listing links here, so the page must stay
        reachable without a login and during maintenance mode.
        """

        return render_template("privacy.html")

    # -------------------------------------------------------------- health

    @app.route("/healthz")
    def healthz():
        last = app.poller.last_poll_at
        ok = app.guardian.healthy()
        # An outside monitor needs only the status code: 503 means seats
        # should be getting checked and aren't.
        return jsonify(
            {
                "ok": ok,
                "usc_silent_seconds": round(app.poller.usc_silent_seconds()),
                "email_ok": app.guardian.email_ok,
                "poller_running": app.poller.running,
                "poller_paused": app.poller.paused,
                # A thread can be alive and stuck; this says it is working.
                "seconds_since_check": (
                    None if last is None else round(
                        (datetime.now(timezone.utc) - last).total_seconds()
                    )
                ),
                "maintenance": app.storage.get_setting(
                    "maintenance_mode", "0"
                ) == "1",
            }
        ), 200 if ok else 503

    # Temporary one-week performance audit (see audit_log.py). Production
    # only: the real server is the one that starts the poller.
    audit_log.register_routes(app, root_admin_required)
    if start_poller and os.environ.get("COURSEPILOT_AUDIT", "1") != "0":
        audit_log.install(app)
    if start_poller:
        app.guardian.start()
        threading.Thread(
            target=_warm_up, args=(app,), name="warm-up", daemon=True
        ).start()

    return app
