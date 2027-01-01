"""Safe in-app update installer for root-admin package uploads.

Accepts a project tarball (e.g. usc-alarm.tar.gz), validates it, stages it,
and copies allowed files into the running install while preserving data/ and
.venv/. Never reads or writes secrets from /etc or env files.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_APP_ROOT = Path(__file__).resolve().parent.parent


def get_app_root() -> Path:
    """Install target. Override with USC_ALARM_APP_ROOT for tests/isolation."""
    override = os.environ.get("USC_ALARM_APP_ROOT", "").strip()
    if override:
        return Path(override).resolve()
    return _DEFAULT_APP_ROOT


# Back-compat alias used by templates / callers that want a Path snapshot.
APP_ROOT = _DEFAULT_APP_ROOT

UPDATES_DIR_NAME = "updates"
STAGING_NAME = "staging"
BACKUP_NAME = "backup"
UPLOAD_NAME = "upload.tar.gz"

MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_BYTES = 120 * 1024 * 1024
MAX_MEMBER_COUNT = 4000

ALLOWED_TOP_LEVEL = frozenset({
    "run.py",
    "reset_root_password.py",
    "requirements.txt",
    "README.md",
    "STYLE.md",
    ".gitignore",
    "usc_alarm",
    "deploy",
    "scripts",
    "tests",
})

REQUIRED_MEMBERS = frozenset({
    "run.py",
    "requirements.txt",
    "usc_alarm/__init__.py",
    "usc_alarm/web.py",
})

PRESERVE_TOP_LEVEL = frozenset({
    "data",
    ".venv",
    ".env",
    ".git",
})

# macOS / Finder noise that often sneaks into tar.gz uploads.
IGNORABLE_TOP_LEVEL = frozenset({
    "__MACOSX",
    ".DS_Store",
})

FORBIDDEN_RELEASE_COMPONENTS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__macosx",
    "__pycache__",
})

FORBIDDEN_ARCHIVE_SUFFIXES = (
    ".tar",
    ".tar.gz",
    ".tgz",
    ".zip",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".whl",
    ".zst",
    ".lz4",
)

FORBIDDEN_DATABASE_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
    ".sqlite3-journal",
    "-wal",
    "-shm",
)

FORBIDDEN_PRIVATE_KEY_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _is_ignorable_member(normalized: str) -> bool:
    """True for AppleDouble forks, Finder metadata, and similar junk."""
    parts = normalized.split("/")
    lower_parts = tuple(part.lower() for part in parts)
    if lower_parts[0] in {part.lower() for part in IGNORABLE_TOP_LEVEL}:
        return True
    return any(
        part == ".ds_store" or part.startswith("._")
        for part in lower_parts
    )


def refused_in_release(name: str) -> bool:
    """True for private, generated or junk files no release may contain."""
    return (
        _is_ignorable_member(name)
        or _forbidden_release_member_reason(name) is not None
    )


def _forbidden_release_member_reason(normalized: str) -> str | None:
    """Describe private or generated content forbidden inside release paths.

    The official builder excludes these names before creating an archive and
    independently audits the result. Uploaded packages must fail closed on the
    same nested content instead of relying on the package having been produced
    by that builder.
    """
    parts = tuple(part.lower() for part in normalized.split("/") if part)
    if not parts:
        return None
    basename = parts[-1]

    if any(part in FORBIDDEN_RELEASE_COMPONENTS for part in parts):
        return "a forbidden generated or repository directory"
    if basename.endswith((".pyc", ".pyo", ".pyd", ".pdf")):
        return "a private or generated file"
    if basename.endswith(FORBIDDEN_ARCHIVE_SUFFIXES):
        return "a nested archive"
    if basename.endswith(FORBIDDEN_DATABASE_SUFFIXES):
        return "database or WAL state"
    if basename.endswith(FORBIDDEN_PRIVATE_KEY_SUFFIXES):
        return "private key material"
    if any(part == ".env" or part.startswith(".env.") for part in parts):
        return "an environment secret file"

    secret_names = {
        "secret",
        "secrets",
        "credentials",
        "smtp_password",
        "api_key",
        "api-key",
        "access_token",
        "refresh_token",
        "client_secret",
        "flask_secret_key",
    }
    secret_file_stems = {
        "smtp_password",
        "api_key",
        "api-key",
        "access_token",
        "refresh_token",
        "client_secret",
        "flask_secret_key",
    }
    private_key_names = {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}
    for part in parts:
        if (
            part in secret_names
            or any(part.startswith(f"{stem}.") for stem in secret_file_stems)
            or part.startswith((
                "secret.",
                "secret_",
                "credentials",
                "service-account",
                "service_account",
            ))
        ):
            return "secret material"
    if (
        basename in private_key_names
        or basename.startswith(tuple(f"{name}." for name in private_key_names))
    ):
        return "private key material"
    return None


@dataclass
class PackageInfo:
    filename: str
    size_bytes: int
    sha256: str
    member_count: int
    unpacked_bytes: int
    top_level: list[str] = field(default_factory=list)
    version_hint: str | None = None
    staged: bool = False
    error: str | None = None


@dataclass
class InstallResult:
    success: bool
    message: str
    pip_ok: bool | None = None
    pip_output: str = ""
    restart_scheduled: bool = False


def updates_dir(data_dir: Path) -> Path:
    path = data_dir / UPDATES_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def upload_path(data_dir: Path) -> Path:
    return updates_dir(data_dir) / UPLOAD_NAME


def staging_path(data_dir: Path) -> Path:
    return updates_dir(data_dir) / STAGING_NAME


def backup_path(data_dir: Path) -> Path:
    return updates_dir(data_dir) / BACKUP_NAME


def clear_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _normalize_member(name: str) -> str | None:
    """Return a safe relative path.

    Returns None for empty/directory-only entries. Raises ValueError for
    absolute paths, parent traversal, or other unsafe members.
    """
    # Tar members may use forward slashes on all platforms.
    raw = name.replace("\\", "/").strip()
    if not raw or raw.endswith("/"):
        # Directory entries are fine structurally; skip content checks.
        cleaned = raw.rstrip("/")
        if not cleaned:
            return None
        raw = cleaned
    if raw.startswith("/") or raw.startswith("~"):
        raise ValueError(f"Unsafe path in package: {name!r}")
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Unsafe path in package: {name!r}")
    # A tar created from the project root commonly contains a harmless `.`
    # directory entry (or `./` after trimming). It has no extractable content.
    if not parts:
        return None
    return "/".join(parts)


def _top_level(member: str) -> str:
    return member.split("/", 1)[0]


def _is_preserved_member(member: str) -> bool:
    """True when an archive member belongs to server-local state.

    These paths are deliberately never staged or installed. Skipping them
    makes an update archive resilient to an accidental `tar ... .` while
    keeping the server's database, virtualenv, Git metadata, and env file out
    of the release payload.
    """
    return _top_level(member) in PRESERVE_TOP_LEVEL


def validate_archive(archive: Path) -> PackageInfo:
    """Inspect a .tar.gz without extracting. Raises ValueError on hard failures."""
    if not archive.is_file():
        raise ValueError("No upload found. Choose a .tar.gz package first.")
    size = archive.stat().st_size
    if size <= 0:
        raise ValueError("Uploaded file is empty.")
    if size > MAX_ARCHIVE_BYTES:
        raise ValueError(
            f"Package is too large ({size // (1024 * 1024)} MB). "
            f"Max is {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB."
        )

    digest = hashlib.sha256()
    with archive.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    sha256 = digest.hexdigest()

    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            members = tar.getmembers()
    except tarfile.TarError as exc:
        raise ValueError(f"Not a valid .tar.gz package: {exc}") from exc

    if len(members) > MAX_MEMBER_COUNT:
        raise ValueError("Package has too many files.")

    names: list[str] = []
    seen_normalized: set[str] = set()
    top_levels: set[str] = set()
    unpacked = 0
    for member in members:
        # Skip AppleDouble / Finder junk before path-safety checks so
        # macOS uploads don't fail on ._run.py style members.
        raw_name = member.name.replace("\\", "/").strip().rstrip("/")
        if raw_name and _is_ignorable_member(raw_name.lstrip("/")):
            continue
        try:
            normalized = _normalize_member(member.name)
        except ValueError:
            raise
        if normalized is None:
            if not member.isdir():
                if member.issym() or member.islnk():
                    raise ValueError("Package contains symbolic or hard links.")
                raise ValueError(
                    f"Package contains unsupported entry type: {member.name}"
                )
            continue
        if _is_preserved_member(normalized):
            continue
        if normalized in seen_normalized:
            raise ValueError(
                f"Package contains duplicate normalized path: {normalized!r}."
            )
        seen_normalized.add(normalized)
        forbidden_reason = _forbidden_release_member_reason(normalized)
        if forbidden_reason is not None:
            raise ValueError(
                f"Package contains {forbidden_reason}: {normalized!r}."
            )
        if member.issym() or member.islnk():
            raise ValueError("Package contains symbolic or hard links.")
        if not (member.isfile() or member.isdir()):
            raise ValueError(
                f"Package contains unsupported entry type: {member.name}"
            )
        top = _top_level(normalized)
        if top not in ALLOWED_TOP_LEVEL:
            raise ValueError(
                f"Package includes disallowed top-level path: {top!r}. "
                f"Allowed: {', '.join(sorted(ALLOWED_TOP_LEVEL))}."
            )
        top_levels.add(top)
        if member.isfile():
            if member.size < 0:
                raise ValueError("Package reports a negative file size.")
            unpacked += member.size
            if unpacked > MAX_UNPACKED_BYTES:
                raise ValueError("Unpacked package would be too large.")
            names.append(normalized)

    missing = sorted(REQUIRED_MEMBERS - set(names))
    if missing:
        raise ValueError(
            "Package is missing required files: " + ", ".join(missing)
        )

    version_hint = None
    # Peek at version from a staged extract later; for validate-only, try reading
    # the member from the archive if present.
    init_name = "usc_alarm/__init__.py"
    if init_name in names:
        try:
            with tarfile.open(archive, mode="r:gz") as tar:
                # Archives made with `tar ... .` store members as `./...`.
                # Match by normalized path so version detection works for
                # both that form and the cleaner root-relative form.
                init_member = next(
                    (
                        candidate
                        for candidate in tar.getmembers()
                        if _normalize_member(candidate.name) == init_name
                    ),
                    None,
                )
                extracted = (
                    tar.extractfile(init_member) if init_member is not None else None
                )
                if extracted is not None:
                    text = extracted.read(4096).decode("utf-8", errors="replace")
                    for line in text.splitlines():
                        if line.strip().startswith("__version__"):
                            # __version__ = "1.2.3"
                            parts = line.split("=", 1)
                            if len(parts) == 2:
                                version_hint = parts[1].strip().strip("\"'")
                            break
        except (tarfile.TarError, OSError, UnicodeError):
            version_hint = None

    return PackageInfo(
        filename=archive.name,
        size_bytes=size,
        sha256=sha256,
        member_count=len(names),
        unpacked_bytes=unpacked,
        top_level=sorted(top_levels),
        version_hint=version_hint,
        staged=False,
    )


def stage_archive(archive: Path, data_dir: Path) -> PackageInfo:
    """Validate and extract the archive into data/updates/staging."""
    info = validate_archive(archive)
    dest = staging_path(data_dir)
    clear_dir(dest)

    def _safe_extract(tar: tarfile.TarFile, path: Path) -> None:
        seen_normalized: set[str] = set()
        for member in tar.getmembers():
            raw_name = member.name.replace("\\", "/").strip().rstrip("/")
            if raw_name and _is_ignorable_member(raw_name.lstrip("/")):
                continue
            normalized = _normalize_member(member.name)
            if normalized is None:
                if not member.isdir():
                    if member.issym() or member.islnk():
                        raise ValueError("Package contains symbolic or hard links.")
                    raise ValueError(
                        f"Package contains unsupported entry type: {member.name}"
                    )
                continue
            if _is_preserved_member(normalized):
                continue
            if normalized in seen_normalized:
                raise ValueError(
                    f"Package contains duplicate normalized path: {normalized!r}."
                )
            seen_normalized.add(normalized)
            forbidden_reason = _forbidden_release_member_reason(normalized)
            if forbidden_reason is not None:
                raise ValueError(
                    f"Package contains {forbidden_reason}: {normalized!r}."
                )
            if member.isdir():
                (path / normalized).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError(f"Unsupported entry: {member.name}")
            target = path / normalized
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            if source is None:
                raise ValueError(f"Could not read {member.name}")
            with source, target.open("wb") as out:
                shutil.copyfileobj(source, out)
            # Don't preserve exotic modes from the archive.
            target.chmod(0o644)

    try:
        with tarfile.open(archive, mode="r:gz") as tar:
            _safe_extract(tar, dest)
    except Exception:
        clear_dir(dest)
        raise

    # Re-check required files landed on disk.
    for required in REQUIRED_MEMBERS:
        if not (dest / required).is_file():
            clear_dir(dest)
            raise ValueError(f"Staging failed: missing {required}")

    info.staged = True
    return info


def _backup_current(data_dir: Path, app_root: Path | None = None) -> None:
    root = app_root or get_app_root()
    dest = backup_path(data_dir)
    clear_dir(dest)
    for name in sorted(ALLOWED_TOP_LEVEL):
        src = root / name
        if not src.exists():
            continue
        target = dest / name
        if src.is_dir():
            shutil.copytree(src, target, symlinks=False, dirs_exist_ok=False)
        else:
            shutil.copy2(src, target)


def _copy_staged_into_app(
    data_dir: Path, app_root: Path | None = None,
) -> None:
    root = app_root or get_app_root()
    src_root = staging_path(data_dir)
    if not src_root.is_dir() or not any(src_root.iterdir()):
        raise ValueError("Nothing is staged. Upload and stage a package first.")

    for child in src_root.iterdir():
        name = child.name
        if name in PRESERVE_TOP_LEVEL:
            continue
        if name not in ALLOWED_TOP_LEVEL:
            raise ValueError(f"Staged package has unexpected path: {name}")
        dest = root / name
        if child.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(child, dest, symlinks=False)
        else:
            shutil.copy2(child, dest)


def run_pip_install(app_root: Path | None = None) -> tuple[bool, str]:
    """Install requirements into the local .venv when present."""
    root = app_root or get_app_root()
    req = root / "requirements.txt"
    if not req.is_file():
        return True, "No requirements.txt; skipped."
    venv_python = root / ".venv" / "bin" / "python"
    if not venv_python.is_file():
        # Dev / test environments may not use a project-local venv.
        return True, "No project .venv found; skipped pip install."
    try:
        completed = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "-r", str(req)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            env={
                **os.environ,
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_INPUT": "1",
            },
        )
    except subprocess.TimeoutExpired:
        return False, "pip install timed out after 180s."
    except OSError as exc:
        return False, f"pip install failed to start: {exc}"

    output = (completed.stdout or "")[-2000:]
    err = (completed.stderr or "")[-2000:]
    combined = (output + ("\n" + err if err else "")).strip()
    if completed.returncode != 0:
        return False, combined or f"pip exited with code {completed.returncode}"
    return True, combined or "Dependencies already satisfied."


def schedule_process_exit(delay_seconds: float = 1.25) -> None:
    """Exit the process so systemd (Restart=always) can bring it back."""

    def _exit() -> None:
        time.sleep(delay_seconds)
        logger.warning("Exiting process for update restart.")
        # Prefer a clean signal so Waitress can wind down; fall back to hard exit.
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except OSError:
            os._exit(0)
        time.sleep(2.0)
        os._exit(0)

    threading.Thread(target=_exit, name="update-restart", daemon=True).start()


def install_staged(
    data_dir: Path,
    *,
    run_pip: bool = True,
    restart: bool = True,
    app_root: Path | None = None,
) -> InstallResult:
    """Backup current code, copy staged package in, optionally pip + restart."""
    root = app_root or get_app_root()
    stage = staging_path(data_dir)
    if not (stage / "run.py").is_file():
        return InstallResult(False, "Nothing is staged. Upload a package first.")

    try:
        _backup_current(data_dir, root)
        _copy_staged_into_app(data_dir, root)
    except Exception as exc:
        logger.exception("Update install failed")
        return InstallResult(False, f"Install failed: {exc}")

    pip_ok: bool | None = None
    pip_output = ""
    if run_pip:
        pip_ok, pip_output = run_pip_install(root)
        if not pip_ok:
            return InstallResult(
                False,
                "Code files were copied, but dependency install failed. "
                "Fix requirements or install manually, then restart.",
                pip_ok=False,
                pip_output=pip_output,
            )

    # Staging is no longer needed after a successful copy.
    try:
        clear_dir(stage)
        upload = upload_path(data_dir)
        if upload.exists():
            upload.unlink()
    except OSError:
        logger.warning("Could not clean update staging after install", exc_info=True)

    if restart:
        schedule_process_exit()

    msg = "Update installed."
    if restart:
        msg += " Service restart scheduled — refresh in a few seconds."
    return InstallResult(
        True,
        msg,
        pip_ok=pip_ok,
        pip_output=pip_output,
        restart_scheduled=restart,
    )


def rollback_from_backup(
    data_dir: Path,
    *,
    restart: bool = True,
    app_root: Path | None = None,
) -> InstallResult:
    """Restore the last pre-install backup into the app root."""
    root = app_root or get_app_root()
    src = backup_path(data_dir)
    if not src.is_dir() or not any(src.iterdir()):
        return InstallResult(False, "No backup available to roll back to.")

    try:
        for child in src.iterdir():
            name = child.name
            if name not in ALLOWED_TOP_LEVEL:
                continue
            dest = root / name
            if child.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(child, dest, symlinks=False)
            else:
                shutil.copy2(child, dest)
    except Exception as exc:
        logger.exception("Rollback failed")
        return InstallResult(False, f"Rollback failed: {exc}")

    if restart:
        schedule_process_exit()
    msg = "Rolled back to the previous backup."
    if restart:
        msg += " Service restart scheduled."
    return InstallResult(True, msg, restart_scheduled=restart)


DEGREE_PAGE = Path("usc_alarm/templates/partials/degree_report.html")
DEGREE_PAGE_STAND_IN = "stand-in-degree-page"


def restore_degree_page(data_dir: Path, app_root: Path | None = None) -> bool:
    """Put the server's own degree report page back after an update.

    Packages built without that page carry a stand-in. Installing replaces the
    whole usc_alarm folder, so the original is taken from the install backup.
    """
    current = (app_root or get_app_root()) / DEGREE_PAGE
    original = backup_path(data_dir) / DEGREE_PAGE
    try:
        if DEGREE_PAGE_STAND_IN not in current.read_text(encoding="utf-8"):
            return False
        text = original.read_text(encoding="utf-8")
        if DEGREE_PAGE_STAND_IN in text:
            return False
        current.write_text(text, encoding="utf-8")
    except OSError:
        return False
    return True


def staged_info(data_dir: Path) -> PackageInfo | None:
    """Return info about the currently staged package, if any."""
    stage = staging_path(data_dir)
    marker = stage / "run.py"
    if not marker.is_file():
        return None
    version_hint = None
    init = stage / "usc_alarm" / "__init__.py"
    if init.is_file():
        try:
            for line in init.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("__version__"):
                    parts = line.split("=", 1)
                    if len(parts) == 2:
                        version_hint = parts[1].strip().strip("\"'")
                    break
        except OSError:
            pass
    files = [p for p in stage.rglob("*") if p.is_file()]
    unpacked = sum(p.stat().st_size for p in files)
    top = sorted({p.relative_to(stage).parts[0] for p in stage.iterdir()})
    return PackageInfo(
        filename="staged",
        size_bytes=unpacked,
        sha256="",
        member_count=len(files),
        unpacked_bytes=unpacked,
        top_level=top,
        version_hint=version_hint,
        staged=True,
    )


def backup_exists(data_dir: Path) -> bool:
    path = backup_path(data_dir)
    return path.is_dir() and any(path.iterdir())


def clear_update_artifacts(data_dir: Path, *, keep_backup: bool = True) -> None:
    upload = upload_path(data_dir)
    if upload.exists():
        upload.unlink()
    clear_dir(staging_path(data_dir))
    if not keep_backup:
        clear_dir(backup_path(data_dir))


def current_version() -> str:
    try:
        from usc_alarm import __version__
        return str(__version__)
    except Exception:
        return "unknown"


def python_version() -> str:
    return (
        f"{sys.version_info.major}.{sys.version_info.minor}."
        f"{sys.version_info.micro}"
    )
