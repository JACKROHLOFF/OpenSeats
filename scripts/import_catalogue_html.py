#!/usr/bin/env python3
"""Import a browser-saved USC programs-list page into CoursePilot.

This command reads only the local HTML file supplied by the operator. It does
not contact USC or any other network service.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from usc_alarm.catalogue import (  # noqa: E402
    PROGRAMS_LIST_NAVOID,
    CatalogueClient,
    CatalogueError,
)


MAX_HTML_BYTES = 50 * 1024 * 1024


def _positive_integer(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _read_saved_html(path: Path) -> str:
    if not path.is_file():
        raise CatalogueError(f"Saved HTML file does not exist: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CatalogueError(f"Could not inspect saved HTML: {exc}") from exc
    if size > MAX_HTML_BYTES:
        raise CatalogueError(
            f"Saved HTML is larger than the {MAX_HTML_BYTES // (1024 * 1024)} MB "
            "import limit."
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CatalogueError(f"Could not read saved HTML: {exc}") from exc
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Older catalogue exports can contain Windows-1252 punctuation even
        # when their metadata does not declare an encoding.
        return raw.decode("windows-1252")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build CoursePilot's local program index from a browser-saved USC "
            "catalogue programs-list page. No network requests are made."
        )
    )
    parser.add_argument("html_file", type=Path, help="saved catalogue HTML file")
    parser.add_argument(
        "--catoid",
        required=True,
        type=_positive_integer,
        help="USC catalogue ID contained in the saved page (for example, 21)",
    )
    parser.add_argument(
        "--label",
        required=True,
        help="human-readable catalogue year (for example, 2025-2026)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data"),
        help="CoursePilot data directory (default: ./data)",
    )
    parser.add_argument(
        "--source-navoid",
        type=_positive_integer,
        default=PROGRAMS_LIST_NAVOID,
        help=f"source page navigation ID (default: {PROGRAMS_LIST_NAVOID})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        html = _read_saved_html(args.html_file)
        client = CatalogueClient(data_dir=args.output_dir)
        payload = client.save_program_index_from_html(
            html,
            catoid=args.catoid,
            label=args.label,
            source_navoid=args.source_navoid,
        )
    except CatalogueError as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1

    destination = (
        args.output_dir / f"catalogue_program_index_{args.catoid}.json"
    ).resolve()
    print(
        f"Imported {payload['count']} programs for {payload['label']} "
        f"(catalogue ID {payload['catoid']}) to {destination}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
