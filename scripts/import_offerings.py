#!/usr/bin/env python3
"""CLI for explicit USC Schedule of Classes observations.

The import logic lives in ``usc_alarm.planner.offering_import`` so the My plan
Review step can reuse the same bounded lookups.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make the script work both from the repository and from an installed release.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from usc_alarm.planner.offering_import import (  # noqa: E402
    ImportInputError,
    import_observed_offerings,
    validate_request,
)
from usc_alarm.storage import DEFAULT_DB_PATH, Storage  # noqa: E402
from usc_alarm.usc_api import USCClient  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Import explicit course-offering observations from classes.usc.edu. "
            "Repeat --term and --course for each explicit value."
        )
    )
    parser.add_argument(
        "--term",
        action="append",
        required=True,
        help="USC term code such as 20263, or a label such as 'Fall 2026'.",
    )
    parser.add_argument(
        "--course",
        action="append",
        required=True,
        help="Course code such as ECON-351 or 'ECON 351'.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"SQLite database path (default: {DEFAULT_DB_PATH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        # Validate before opening/migrating a database or making any requests.
        validate_request(args.term, args.course)
    except ImportInputError as exc:
        parser.error(str(exc))

    summary = import_observed_offerings(
        storage=Storage(args.db),
        client=USCClient(),
        terms=args.term,
        courses=args.course,
    )
    return 0 if summary.complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
