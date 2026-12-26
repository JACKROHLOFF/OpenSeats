#!/usr/bin/env python3
"""Import explicit browser-saved USC course pages into CoursePilot.

This operator command performs no network access.  It parses only the local
HTML files named on the command line, stores compact prerequisite records, and
keeps ambiguous records available for review without treating them as facts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO
from urllib.parse import parse_qs, urlsplit


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from usc_alarm.planner.prerequisites import (  # noqa: E402
    MAX_HTML_CHARS,
    parse_saved_course_html,
)
from usc_alarm.catalogue_identity import saved_page_links  # noqa: E402
from usc_alarm.storage import DEFAULT_DB_PATH, Storage  # noqa: E402


MAX_HTML_BYTES = MAX_HTML_CHARS * 4 + 3
MAX_MANIFEST_BYTES = 256 * 1024
MAX_FILES = 4_096


class ImportInputError(ValueError):
    """Raised when local import input is invalid, unsafe, or ambiguous."""


@dataclass(frozen=True)
class PreparedCourse:
    path: Path
    source_url: str
    source_hash: str
    record: dict[str, object]


@dataclass(frozen=True)
class ImportSummary:
    imported: int
    verified: int
    needs_review: int


def _positive_integer(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _read_bounded(path: Path, *, maximum: int, label: str) -> bytes:
    if not path.is_file():
        raise ImportInputError(f"{label} does not exist: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ImportInputError(f"Could not inspect {label.lower()}: {exc}") from exc
    if size > maximum:
        raise ImportInputError(
            f"{label} is larger than the {maximum}-byte import limit: {path}"
        )
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ImportInputError(f"Could not read {label.lower()}: {exc}") from exc


def _decode_html(raw: bytes, path: Path) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("windows-1252")
        except UnicodeDecodeError as exc:
            raise ImportInputError(f"Saved HTML could not be decoded: {path}") from exc


def validate_saved_page_identity(
    html: str, *, catoid: int, coid: int
) -> None:
    """Require the page's own print/portfolio link to match the source URL."""

    for path, query in saved_page_links(html):
        if (
            path in {
                "/preview_course.php",
                "/preview_course_nopop.php",
                "/portfolio_nopop.php",
            }
            and query.get("catoid") == [str(catoid)]
            and query.get("coid") == [str(coid)]
            and ("print" in query or query.get("add") == ["1"])
        ):
            return
    raise ImportInputError(
        "The saved course page does not match its asserted catoid/coid URL."
    )


def validate_source_url(source_url: str, catoid: int) -> str:
    """Require one official USC course page for the requested catalogue."""

    normalized = str(source_url or "").strip()
    try:
        parsed = urlsplit(normalized)
        query = parse_qs(parsed.query, keep_blank_values=True)
        port = parsed.port
    except ValueError as exc:
        raise ImportInputError("The source URL is invalid.") from exc
    valid = (
        parsed.scheme.lower() == "https"
        and parsed.hostname == "catalogue.usc.edu"
        and port is None
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
        and re.fullmatch(
            r"/preview_course(?:_nopop)?\.php", parsed.path, re.IGNORECASE
        )
        is not None
        and set(query) == {"catoid", "coid"}
        and query.get("catoid") == [str(catoid)]
        and len(query.get("coid", [])) == 1
        and re.fullmatch(r"[1-9]\d*", query["coid"][0]) is not None
    )
    if not valid:
        raise ImportInputError(
            "Each source URL must be an official HTTPS USC catalogue course "
            f"page with catoid={catoid} and one positive coid."
        )
    return normalized


def load_manifest(path: Path, catoid: int) -> dict[Path, str]:
    """Load a bounded JSON object mapping local paths to official URLs."""

    raw = _read_bounded(path, maximum=MAX_MANIFEST_BYTES, label="Manifest")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImportInputError("Manifest must be a UTF-8 JSON object.") from exc
    if not isinstance(payload, dict) or not payload:
        raise ImportInputError(
            "Manifest must be a non-empty JSON object mapping file paths to URLs."
        )
    if len(payload) > MAX_FILES:
        raise ImportInputError(f"Manifest may contain at most {MAX_FILES} entries.")

    result: dict[Path, str] = {}
    for raw_path, raw_url in payload.items():
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ImportInputError("Every manifest key must be a non-empty file path.")
        local_path = Path(raw_path).expanduser()
        if not local_path.is_absolute():
            local_path = path.parent / local_path
        resolved = local_path.resolve()
        if resolved in result:
            raise ImportInputError(f"Manifest contains a duplicate file path: {raw_path}")
        result[resolved] = validate_source_url(str(raw_url or ""), catoid)
    return result


def source_urls_for_files(
    html_files: list[Path],
    *,
    catoid: int,
    source_url: str | None,
    manifest_path: Path | None,
) -> dict[Path, str]:
    if not html_files:
        raise ImportInputError("At least one saved HTML file is required.")
    if len(html_files) > MAX_FILES:
        raise ImportInputError(f"At most {MAX_FILES} saved HTML files are allowed.")
    resolved = [path.expanduser().resolve() for path in html_files]
    if len(set(resolved)) != len(resolved):
        raise ImportInputError("The saved HTML file list contains a duplicate path.")
    if source_url and manifest_path:
        raise ImportInputError("Use either --source-url or --manifest, not both.")
    if source_url:
        if len(resolved) != 1:
            raise ImportInputError("--source-url can only be used with one HTML file.")
        return {resolved[0]: validate_source_url(source_url, catoid)}
    if manifest_path is None:
        raise ImportInputError(
            "Use --source-url for one HTML file or --manifest for one or more files."
        )

    manifest = load_manifest(manifest_path.expanduser().resolve(), catoid)
    missing = [path for path in resolved if path not in manifest]
    if missing:
        raise ImportInputError(
            "Manifest has no source URL for: " + ", ".join(str(path) for path in missing)
        )
    return {path: manifest[path] for path in resolved}


def prepare_course_imports(
    html_files: list[Path],
    *,
    catoid: int,
    catalogue_label: str,
    source_url: str | None = None,
    manifest_path: Path | None = None,
    verified_at: str | None = None,
) -> list[PreparedCourse]:
    """Read and parse every file before any database row is written."""

    urls = source_urls_for_files(
        html_files,
        catoid=catoid,
        source_url=source_url,
        manifest_path=manifest_path,
    )
    prepared: list[PreparedCourse] = []
    seen_codes: set[str] = set()
    for path, official_url in urls.items():
        raw = _read_bounded(path, maximum=MAX_HTML_BYTES, label="Saved HTML file")
        html = _decode_html(raw, path)
        source_query = parse_qs(
            urlsplit(official_url).query, keep_blank_values=True
        )
        coid = int(source_query["coid"][0])
        validate_saved_page_identity(html, catoid=catoid, coid=coid)
        try:
            record = parse_saved_course_html(
                html,
                catoid=catoid,
                catalogue_label=catalogue_label,
                source_url=official_url,
                verified_at=verified_at,
            )
        except (TypeError, ValueError) as exc:
            raise ImportInputError(f"Could not parse {path}: {exc}") from exc
        course_code = record.get("course_code")
        if not course_code:
            issue = str(record.get("issue") or "course identity was not found")
            raise ImportInputError(f"Could not import {path}: {issue}")
        normalized_code = str(course_code)
        if normalized_code in seen_codes:
            raise ImportInputError(
                f"Multiple input files identify {normalized_code}; import is ambiguous."
            )
        seen_codes.add(normalized_code)
        prepared.append(
            PreparedCourse(
                path=path,
                source_url=official_url,
                source_hash=hashlib.sha256(raw).hexdigest(),
                record=record,
            )
        )
    return prepared


def import_course_catalogue(
    *,
    storage: Storage,
    prepared: list[PreparedCourse],
    catoid: int,
    catalogue_label: str,
    verified_at: str | None = None,
    stdout: TextIO = sys.stdout,
) -> ImportSummary:
    verified = needs_review = 0
    for item in prepared:
        storage.save_course_catalog_record(
            catoid,
            catalogue_label,
            item.record,
            item.source_url,
            item.source_hash,
            verified_at,
        )
        course_code = str(item.record["course_code"])
        if item.record.get("verified") is True:
            verified += 1
            print(
                f"IMPORTED {course_code}: verified exact prerequisite record.",
                file=stdout,
            )
        else:
            needs_review += 1
            issue = str(item.record.get("issue") or "manual review required")
            print(f"REVIEW {course_code}: {issue}", file=stdout)
    summary = ImportSummary(
        imported=len(prepared),
        verified=verified,
        needs_review=needs_review,
    )
    print(
        "Summary: "
        f"{summary.imported} imported, {summary.verified} verified, "
        f"{summary.needs_review} need review.",
        file=stdout,
    )
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Import browser-saved USC course pages into CoursePilot's compact "
            "offline prerequisite catalogue. No network requests are made."
        )
    )
    parser.add_argument(
        "html_files", nargs="+", type=Path, help="saved course HTML"
    )
    parser.add_argument(
        "--catoid",
        required=True,
        type=_positive_integer,
        help="USC catalogue ID shared by all input pages (for example, 21)",
    )
    parser.add_argument(
        "--label",
        required=True,
        help="human-readable catalogue year (for example, 2025-2026)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--source-url",
        help="official course URL; allowed only when importing one HTML file",
    )
    source.add_argument(
        "--manifest",
        type=Path,
        help="JSON object mapping local HTML paths to official course URLs",
    )
    parser.add_argument(
        "--verified-at",
        help="optional ISO-8601 date or datetime when the saved pages were checked",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite database path (default: {DEFAULT_DB_PATH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        # Preflight every input before Storage can create or migrate a DB.
        prepared = prepare_course_imports(
            args.html_files,
            catoid=args.catoid,
            catalogue_label=args.label,
            source_url=args.source_url,
            manifest_path=args.manifest,
            verified_at=args.verified_at,
        )
        import_course_catalogue(
            storage=Storage(args.db),
            prepared=prepared,
            catoid=args.catoid,
            catalogue_label=args.label,
            verified_at=args.verified_at,
            stdout=sys.stdout,
        )
    except (ImportInputError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
