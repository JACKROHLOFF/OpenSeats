"""Cross-check STARS requirements against a parsed USC catalogue program.

STARS is always the authority. This module only produces *cross-check*
information: which courses a STARS requirement lists that are (or aren't) found
on the catalogue page, plus soft warnings that usually point to a catalog-year
mismatch. It never changes a STARS status.
"""

from __future__ import annotations

import re
from typing import Any


def normalize_code(code: str) -> str:
    """Normalize a course code for comparison.

    'ECON 203g' -> 'ECON203', 'IR 210gw' -> 'IR210', 'ECON351' -> 'ECON351'.
    Trailing GE suffix letters are dropped; wildcards keep their asterisks.
    """
    cleaned = re.sub(r"[^A-Za-z0-9*]", "", code).upper()
    if "*" in cleaned:
        return cleaned
    # Drop a trailing suffix of letters after the course number (e.g. G, GW).
    return re.sub(r"^([A-Z]+\d+)[A-Z]+$", r"\1", cleaned)


def _section_select_from(section: dict[str, Any]) -> list[str]:
    tokens: list[str] = list(section.get("select_from") or [])
    for sub in section.get("subrequirements") or []:
        tokens.extend(sub.get("select_from") or [])
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return unique


def _catalogue_codes(program: dict[str, Any]) -> set[str]:
    codes = set(program.get("course_codes") or [])
    for course in program.get("courses") or []:
        if course.get("code"):
            codes.add(course["code"])
    return {normalize_code(c) for c in codes}


def compare_program(
    section: dict[str, Any], program: dict[str, Any]
) -> dict[str, Any]:
    """Compare one STARS requirement section against a catalogue program."""
    catalogue = _catalogue_codes(program)
    concrete: list[str] = []
    wildcards: list[str] = []
    for token in _section_select_from(section):
        (wildcards if ("*" in token or "CATEGORY" in token.upper()) else concrete).append(token)

    matched = [t for t in concrete if normalize_code(t) in catalogue]
    missing = [t for t in concrete if normalize_code(t) not in catalogue]

    warnings: list[str] = []
    if catalogue and missing:
        warnings.append(
            f"{len(missing)} course option(s) on your STARS report were not "
            f"found on the matching catalogue page. This can reflect an "
            f"alternative, exception, or an unstructured rule; verify it with "
            f"your advisor."
        )
    if not catalogue:
        warnings.append(
            "The catalogue page had no course list to compare against."
        )

    return {
        "program_title": program.get("title"),
        "program_url": program.get("url"),
        "total_units": program.get("total_units"),
        "catalogue_course_count": len(catalogue),
        "matched": matched,
        "missing": missing,
        "wildcards": wildcards,
        "warnings": warnings,
    }
