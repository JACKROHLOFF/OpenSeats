"""The code this server is really running, and whether it matches the release.

Goes into the audit download, so work can start from what is deployed even if
a change was never committed. ``scripts/build-release.sh`` writes RELEASE.json
with the commit a package was built from and a fingerprint of every file.

Only files a release may contain are ever read: never ``data/`` (accounts,
database, passwords), ``.env``, keys, or anything else the updater refuses.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from usc_alarm import __version__, updater

RELEASE_FILE = "usc_alarm/RELEASE.json"
# The public code carries a stand-in for this page and the server keeps its
# own, so a copy must not travel in a file that gets passed around.
PRIVATE_FILES = frozenset({updater.DEGREE_PAGE.as_posix()})


def source_files(root: Path | None = None) -> dict[str, bytes]:
    """Every source file on disk, by its path in the project."""
    root = root or updater.get_app_root()
    found: dict[str, bytes] = {}
    for top in sorted(updater.ALLOWED_TOP_LEVEL):
        start = root / top
        paths = sorted(start.rglob("*")) if start.is_dir() else [start]
        for path in paths:
            name = path.relative_to(root).as_posix()
            if (
                path.is_symlink() or not path.is_file()
                or updater.refused_in_release(name)
            ):
                continue
            try:
                found[name] = path.read_bytes()
            except OSError:
                continue
    return found


def fingerprints(files: dict[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


@lru_cache(maxsize=1)
def at_start() -> dict[str, str]:
    """Fingerprints from when the process started: what is in memory."""
    return fingerprints(source_files())


def compare(
    files: dict[str, bytes], loaded: dict[str, str] | None = None
) -> dict[str, Any]:
    """What is on disk against the release it came from."""
    now = fingerprints(files)
    try:
        release = json.loads(files[RELEASE_FILE])
        shipped = dict(release.pop("files"))
    except (KeyError, TypeError, ValueError):
        release, shipped = None, {}
    ours = {n: h for n, h in now.items() if n not in PRIVATE_FILES | {RELEASE_FILE}}
    theirs = {n: h for n, h in shipped.items() if n not in PRIVATE_FILES}
    both = ours.keys() & theirs.keys()
    result: dict[str, Any] = {
        "version": __version__,
        "release": release,
        "changed": sorted(n for n in both if ours[n] != theirs[n]),
        "missing": sorted(theirs.keys() - ours.keys()) if release else [],
        "extra": sorted(ours.keys() - theirs.keys()) if release else [],
        "left_out": sorted(PRIVATE_FILES & files.keys()),
        "files": ours,
    }
    result["matches_release"] = bool(release) and not (
        result["changed"] or result["missing"] or result["extra"]
    )
    if loaded is not None:
        # Edited after the app started, so the running process predates it.
        result["edited_since_start"] = sorted(
            n for n in now.keys() | loaded.keys() if now.get(n) != loaded.get(n)
        )
    return result


def snapshot() -> tuple[dict[str, Any], dict[str, bytes]]:
    """(the comparison, the files to hand out)."""
    files = source_files()
    check = compare(files, at_start())
    return check, {n: d for n, d in files.items() if n not in PRIVATE_FILES}


def describe(check: dict[str, Any]) -> tuple[str, bool]:
    """One line for the Root page, and whether all is well."""
    release = check["release"]
    if not release:
        return f"Code: {check['version']}, not installed from a built release", False
    name = f"Code: {check['version']}"
    if release.get("commit"):
        name += f" ({release['commit'][:7]})"
    differ = len(check["changed"]) + len(check["missing"]) + len(check["extra"])
    if differ:
        return f"{name}, but {differ} file{'s' * (differ != 1)} changed since install", False
    if check.get("edited_since_start"):
        return f"{name}, edited since the app started", False
    if not release.get("commit") or not release.get("clean"):
        return f"{name}, built from uncommitted changes", False
    if not release.get("pushed"):
        return f"{name}, built before it was pushed to GitHub", False
    return f"{name}, exactly as committed", True
