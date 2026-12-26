"""Explainable, bounded graduation planning built on confirmed STARS data.

The web layer's primary entry point is :func:`build_graduation_plans`.
Everything returned is composed of JSON-serializable dictionaries and lists.
"""

from .offerings import (
    AcademicTerm,
    parse_term,
    summarize_offering_pattern,
    terms_through,
)
from .requirements import derive_remaining_items
from .solver import build_graduation_plans

# A concise alias for callers that already live in a planner namespace.
build_plans = build_graduation_plans

__all__ = [
    "AcademicTerm",
    "build_graduation_plans",
    "build_plans",
    "derive_remaining_items",
    "parse_term",
    "summarize_offering_pattern",
    "terms_through",
]
