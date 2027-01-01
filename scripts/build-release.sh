#!/usr/bin/env bash
set -euo pipefail

# Build the upload accepted by the Root portal. The source list is deliberately
# explicit: adding a new top-level project path requires a conscious change here
# and in usc_alarm/updater.py.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
OUTPUT_PATH="${1:-$PROJECT_ROOT/usc-alarm.tar.gz}"

if [[ "$OUTPUT_PATH" != /* ]]; then
    OUTPUT_PATH="$(pwd)/$OUTPUT_PATH"
fi

OUTPUT_DIR="$(dirname -- "$OUTPUT_PATH")"
if [[ ! -d "$OUTPUT_DIR" ]]; then
    echo "Release output directory does not exist: $OUTPUT_DIR" >&2
    exit 1
fi

required=(
    "run.py"
    "requirements.txt"
    "usc_alarm/__init__.py"
    "usc_alarm/updater.py"
    "usc_alarm/web.py"
)

for path in "${required[@]}"; do
    if [[ ! -f "$PROJECT_ROOT/$path" ]]; then
        echo "Cannot build release: missing required file $path" >&2
        exit 1
    fi
done

allowlist=(
    ".gitignore"
    "README.md"
    "STYLE.md"
    "requirements.txt"
    "reset_root_password.py"
    "run.py"
    "deploy"
    "scripts"
    "tests"
    "usc_alarm"
)

# Optional allowlisted paths may be absent in a minimal checkout.
entries=()
for path in "${allowlist[@]}"; do
    if [[ -e "$PROJECT_ROOT/$path" ]]; then
        entries+=("$path")
    fi
done

# These patterns apply inside allowlisted directories. Server-local data/ is
# excluded structurally because it is not in the allowlist; usc_alarm/data/ is
# retained because it contains versioned, non-sensitive catalogue data.
exclude_patterns=(
    ".venv" "*/.venv" "*/.venv/*"
    "venv" "*/venv" "*/venv/*"
    ".git" ".git/*" "*/.git" "*/.git/*"
    ".hg" ".hg/*" "*/.hg" "*/.hg/*"
    ".svn" ".svn/*" "*/.svn" "*/.svn/*"
    "__pycache__" "*/__pycache__" "*/__pycache__/*"
    "*.[pP][yY][cC]" "*.[pP][yY][oO]" "*.[pP][yY][dD]"
    ".DS_Store" "*/.DS_Store" "._*" "*/._*"
    "__MACOSX" "__MACOSX/*" "*/__MACOSX" "*/__MACOSX/*"
    "*.[pP][dD][fF]"
    "*.[dD][bB]" "*.[dD][bB]-[wW][aA][lL]"
    "*.[dD][bB]-[sS][hH][mM]" "*.[dD][bB]-[jJ][oO][uU][rR][nN][aA][lL]"
    "*.[sS][qQ][lL][iI][tT][eE]" "*.[sS][qQ][lL][iI][tT][eE]3"
    "*.[sS][qQ][lL][iI][tT][eE]-[wW][aA][lL]"
    "*.[sS][qQ][lL][iI][tT][eE]-[sS][hH][mM]"
    "*.[sS][qQ][lL][iI][tT][eE]-[jJ][oO][uU][rR][nN][aA][lL]"
    "*.[sS][qQ][lL][iI][tT][eE]3-[jJ][oO][uU][rR][nN][aA][lL]"
    "*-[wW][aA][lL]" "*-[sS][hH][mM]"
    "*.[tT][aA][rR]" "*.[tT][aA][rR].[gG][zZ]"
    "*.[tT][gG][zZ]" "*.[zZ][iI][pP]" "*.[gG][zZ]"
    "*.[bB][zZ]2" "*.[xX][zZ]" "*.7[zZ]" "*.[rR][aA][rR]"
    "*.[zZ][sS][tT]" "*.[lL][zZ]4"
    "*.[wW][hH][lL]"
    "*/.env" "*/.env.*"
    "*/secret" "*/secret.*" "*/secret_*" "*/secrets" "*/secrets/*"
    "*/credentials" "*/credentials.*" "*/credentials_*" "*/credentials-*"
    "*/service-account*.json" "*/service_account*.json"
    "*/smtp_password" "*/api_key" "*/api-key"
    "*/access_token" "*/refresh_token"
    "*/id_rsa" "*/id_rsa.*" "*/id_ed25519" "*/id_ed25519.*"
    "*/id_ecdsa" "*/id_ecdsa.*" "*/id_dsa" "*/id_dsa.*"
    "*.[pP][eE][mM]" "*.[kK][eE][yY]" "*.[pP]12" "*.[pP][fF][xX]"
)

tar_excludes=()
for pattern in "${exclude_patterns[@]}"; do
    tar_excludes+=("--exclude=$pattern")
done

tmp_archive="$(mktemp "${TMPDIR:-/tmp}/usc-alarm-release.XXXXXX")"
tmp_record="$(mktemp -d "${TMPDIR:-/tmp}/usc-alarm-record.XXXXXX")"
trap 'rm -rf -- "$tmp_archive" "$tmp_record"' EXIT

COPYFILE_DISABLE=1 tar -cf "$tmp_record/release.tar" \
    "${tar_excludes[@]}" --exclude="usc_alarm/RELEASE.json" \
    -C "$PROJECT_ROOT" \
    "${entries[@]}"

# Record which commit this is and a fingerprint of every file, so the server
# can say whether it still runs exactly this. See usc_alarm/source_snapshot.py.
mkdir -p "$tmp_record/usc_alarm"
PYTHONPATH="$PROJECT_ROOT" PYTHONDONTWRITEBYTECODE=1 \
    python3 - "$PROJECT_ROOT" "$tmp_record" <<'PY'
import hashlib
import json
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from usc_alarm import __version__

root, record = Path(sys.argv[1]).resolve(), Path(sys.argv[2])


def git(*args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True
        )
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


top = git("rev-parse", "--show-toplevel")
mine = top is not None and Path(top).resolve() == root
commit = git("rev-parse", "HEAD") if mine else None
clean = commit is not None and git("status", "--porcelain") == ""
pushed = commit is not None and bool(git("branch", "-r", "--contains", commit))
with tarfile.open(record / "release.tar") as package:
    files = {
        member.name: hashlib.sha256(package.extractfile(member).read()).hexdigest()
        for member in package.getmembers() if member.isfile()
    }
(record / "usc_alarm/RELEASE.json").write_text(json.dumps({
    "version": __version__,
    "commit": commit,
    "branch": git("rev-parse", "--abbrev-ref", "HEAD") if commit else None,
    "clean": clean,
    "pushed": pushed,
    "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "files": files,
}, indent=1))
if mine and not clean:
    print("WARNING: building from uncommitted changes. Commit first.", file=sys.stderr)
elif mine and not pushed:
    print("WARNING: this commit is not on GitHub yet. Push it.", file=sys.stderr)
PY

COPYFILE_DISABLE=1 tar -rf "$tmp_record/release.tar" \
    -C "$tmp_record" "usc_alarm/RELEASE.json"
gzip -c "$tmp_record/release.tar" > "$tmp_archive"

# Fail closed if tar exclusion semantics ever differ across platforms. This
# also rejects links and special files, which the in-app updater will reject.
python3 - "$tmp_archive" <<'PY'
from __future__ import annotations

import sys
import tarfile
from pathlib import PurePosixPath

archive = sys.argv[1]
allowed_top_level = {
    ".gitignore",
    "README.md",
    "STYLE.md",
    "requirements.txt",
    "reset_root_password.py",
    "run.py",
    "deploy",
    "scripts",
    "tests",
    "usc_alarm",
}
required = {
    "run.py",
    "requirements.txt",
    "usc_alarm/__init__.py",
    "usc_alarm/web.py",
}
forbidden_components = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__macosx",
    "__pycache__",
}
archive_suffixes = (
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
database_suffixes = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
    ".sqlite3-journal",
    ".db-journal",
    "-wal",
    "-shm",
)
secret_suffixes = (".pem", ".key", ".p12", ".pfx")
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


def fail(message: str) -> None:
    raise SystemExit(f"Unsafe release archive: {message}")


names: set[str] = set()
seen_members: set[str] = set()
with tarfile.open(archive, "r:gz") as package:
    for member in package.getmembers():
        raw = member.name.replace("\\", "/").strip().rstrip("/")
        parts = tuple(part for part in raw.split("/") if part not in ("", "."))
        if not parts:
            continue
        if raw.startswith(("/", "~")) or ".." in parts:
            fail(f"unsafe path {member.name!r}")
        normalized = "/".join(parts)
        if normalized in seen_members:
            fail(f"duplicate normalized path {normalized!r}")
        seen_members.add(normalized)
        path = PurePosixPath(normalized)
        lower_parts = tuple(part.lower() for part in path.parts)
        basename = lower_parts[-1]
        if path.parts[0] not in allowed_top_level:
            fail(f"disallowed top-level path {path.parts[0]!r}")
        if any(part in forbidden_components for part in lower_parts):
            fail(f"forbidden directory in {normalized!r}")
        if basename == ".ds_store" or basename.startswith("._"):
            fail(f"Finder metadata {normalized!r}")
        if basename.endswith((".pyc", ".pyo", ".pyd", ".pdf")):
            fail(f"private/generated file {normalized!r}")
        if basename.endswith(archive_suffixes):
            fail(f"nested archive {normalized!r}")
        if basename.endswith(database_suffixes):
            fail(f"database state {normalized!r}")
        if basename.endswith(secret_suffixes):
            fail(f"private key material {normalized!r}")
        if any(part == ".env" or part.startswith(".env.") for part in lower_parts):
            fail(f"environment secret {normalized!r}")
        if any(
            part in secret_names
            or any(part.startswith(f"{stem}.") for stem in secret_file_stems)
            or part.startswith((
                "secret.",
                "secret_",
                "credentials",
                "service-account",
                "service_account",
            ))
            for part in lower_parts
        ):
            fail(f"secret material {normalized!r}")
        if (
            basename in private_key_names
            or basename.startswith(tuple(f"{name}." for name in private_key_names))
        ):
            fail(f"private key material {normalized!r}")
        if member.issym() or member.islnk():
            fail(f"link entry {normalized!r}")
        if not (member.isfile() or member.isdir()):
            fail(f"special entry {normalized!r}")
        if member.isfile():
            names.add(normalized)

missing = sorted(required - names)
if missing:
    fail("missing required files: " + ", ".join(missing))
PY

# Apply the installer's own resource limits and member policy before replacing
# the previous release. Keeping this as the final check prevents the builder
# and Root-portal validator from drifting apart.
PYTHONPATH="$PROJECT_ROOT" python3 - "$tmp_archive" <<'PY'
from pathlib import Path
import sys

from usc_alarm.updater import validate_archive

try:
    validate_archive(Path(sys.argv[1]))
except ValueError as exc:
    raise SystemExit(f"Unsafe release archive: {exc}") from exc
PY

mv -f -- "$tmp_archive" "$OUTPUT_PATH"

file_count="$(tar -tzf "$OUTPUT_PATH" | wc -l | tr -d ' ')"
archive_size="$(du -h "$OUTPUT_PATH" | awk '{print $1}')"
echo "Built $OUTPUT_PATH ($file_count entries, $archive_size)."
