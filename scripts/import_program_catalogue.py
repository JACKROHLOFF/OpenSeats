#!/usr/bin/env python3
"""Import one browser-saved USC program page into CoursePilot.

This bounded operator command performs no network access. It accepts one
explicit ``preview_program.php`` page, validates its official USC source URL,
parses compact requirement data, and stores only that parsed data in the
existing catalogue-program cache.
"""

from __future__ import annotations

import argparse
import hashlib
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

from usc_alarm.catalogue import parse_program  # noqa: E402
from usc_alarm.catalogue_identity import saved_page_links  # noqa: E402
from usc_alarm.storage import DEFAULT_DB_PATH, Storage  # noqa: E402


MAX_HTML_BYTES = 12 * 1024 * 1024


class ImportInputError(ValueError):
    """Raised when the saved page or its asserted provenance is invalid."""


@dataclass(frozen=True)
class PreparedProgram:
    path: Path
    catoid: int
    poid: int
    source_url: str
    source_hash: str
    data: dict[str, object]

    @property
    def title(self) -> str:
        return str(self.data["title"])


def _positive_integer(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def validate_source_url(source_url: str, *, catoid: int, poid: int) -> str:
    """Require the canonical official program page for the asserted IDs."""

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
        and re.fullmatch(r"/preview_program\.php", parsed.path, re.IGNORECASE)
        is not None
        and not parsed.fragment
        and set(query) == {"catoid", "poid"}
        and query.get("catoid") == [str(catoid)]
        and query.get("poid") == [str(poid)]
    )
    if not valid:
        raise ImportInputError(
            "The source URL must be an official HTTPS USC catalogue "
            "preview_program.php page with exactly the requested catoid and poid."
        )
    return normalized


def _read_saved_html(path: Path) -> bytes:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ImportInputError(f"Saved HTML file does not exist: {resolved}")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise ImportInputError(f"Could not inspect saved HTML: {exc}") from exc
    if size > MAX_HTML_BYTES:
        raise ImportInputError(
            f"Saved HTML exceeds the {MAX_HTML_BYTES}-byte import limit."
        )
    try:
        return resolved.read_bytes()
    except OSError as exc:
        raise ImportInputError(f"Could not read saved HTML: {exc}") from exc


def _decode_html(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("windows-1252")
        except UnicodeDecodeError as exc:
            raise ImportInputError("Saved HTML could not be decoded.") from exc


def validate_saved_page_identity(html: str, *, catoid: int, poid: int) -> None:
    """Require the page's own print/portfolio link to match the asserted IDs."""

    for path, query in saved_page_links(html):
        if (
            path in {"/preview_program.php", "/portfolio_nopop.php"}
            and query.get("catoid") == [str(catoid)]
            and query.get("poid") == [str(poid)]
            and ("print" in query or query.get("add") == ["1"])
        ):
            return
    raise ImportInputError(
        "The saved program page does not match the asserted catoid/poid URL."
    )


def prepare_program_import(
    html_file: Path,
    *,
    catoid: int,
    poid: int,
    source_url: str,
) -> PreparedProgram:
    """Validate and parse the local page before a database can be opened."""

    if catoid <= 0 or poid <= 0:
        raise ImportInputError("catoid and poid must be positive integers.")
    official_url = validate_source_url(source_url, catoid=catoid, poid=poid)
    path = html_file.expanduser().resolve()
    raw = _read_saved_html(path)
    html = _decode_html(raw)
    validate_saved_page_identity(html, catoid=catoid, poid=poid)
    try:
        parsed = parse_program(html)
    except (TypeError, ValueError) as exc:
        raise ImportInputError(f"Could not parse saved program page: {exc}") from exc
    title = str(parsed.get("title") or "").strip()
    requirements = parsed.get("requirements")
    courses = parsed.get("courses")
    if not title:
        raise ImportInputError("Saved HTML has no identifiable program title.")
    if not isinstance(requirements, list) or not isinstance(courses, list):
        raise ImportInputError("Saved HTML did not produce structured requirements.")
    if not requirements and not courses:
        raise ImportInputError(
            "Saved HTML contains no identifiable program requirements."
        )

    data: dict[str, object] = dict(parsed)
    data.update(
        {
            "title": title,
            "catoid": catoid,
            "poid": poid,
            "source_url": official_url,
            "source_sha256": hashlib.sha256(raw).hexdigest(),
            "source_kind": "operator-saved official USC catalogue page",
        }
    )
    return PreparedProgram(
        path=path,
        catoid=catoid,
        poid=poid,
        source_url=official_url,
        source_hash=str(data["source_sha256"]),
        data=data,
    )


def import_program_catalogue(
    *,
    storage: Storage,
    prepared: PreparedProgram,
    stdout: TextIO = sys.stdout,
) -> None:
    storage.save_cached_program(
        prepared.catoid,
        prepared.poid,
        title=prepared.title,
        data=prepared.data,
    )
    requirement_count = len(prepared.data.get("requirements") or [])
    course_count = len(prepared.data.get("courses") or [])
    print(
        f"Imported {prepared.title} (catoid {prepared.catoid}, poid "
        f"{prepared.poid}): {requirement_count} requirement blocks and "
        f"{course_count} listed courses.",
        file=stdout,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Import one browser-saved official USC preview_program page into "
            "CoursePilot's local program cache. No network requests are made."
        )
    )
    parser.add_argument("html_file", type=Path, help="saved program HTML file")
    parser.add_argument(
        "--catoid",
        required=True,
        type=_positive_integer,
        help="USC catalogue ID in the program URL",
    )
    parser.add_argument(
        "--poid",
        required=True,
        type=_positive_integer,
        help="USC program ID in the program URL",
    )
    parser.add_argument(
        "--source-url",
        required=True,
        help="canonical official USC preview_program.php source URL",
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
        prepared = prepare_program_import(
            args.html_file,
            catoid=args.catoid,
            poid=args.poid,
            source_url=args.source_url,
        )
        import_program_catalogue(
            storage=Storage(args.db),
            prepared=prepared,
            stdout=sys.stdout,
        )
    except (ImportInputError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
