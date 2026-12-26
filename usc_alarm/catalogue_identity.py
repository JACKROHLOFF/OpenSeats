"""Strict link extraction for browser-saved USC catalogue pages."""

from __future__ import annotations

import re
from html import unescape
from typing import Iterator
from urllib.parse import parse_qs, urljoin, urlsplit


_USC_ORIGIN = "https://catalogue.usc.edu/"
_HREF_RE = re.compile(
    r"(?:^|[\s<])href\s*=\s*(?P<quote>[\"'])(?P<url>[^\"'<>]*)(?P=quote)",
    re.IGNORECASE,
)
_ACALOG_POPUP_RE = re.compile(
    r"\bacalogPopup\(\s*(?P<quote>[\"'])(?P<url>[^\"'<>]*)(?P=quote)",
    re.IGNORECASE,
)


def _raw_link_candidates(html: str, maximum: int) -> Iterator[str]:
    # Limit each syntax independently so a link-heavy Programs page cannot
    # hide an early popup target by exhausting a shared allowance.
    for pattern in (_HREF_RE, _ACALOG_POPUP_RE):
        for index, match in enumerate(pattern.finditer(html)):
            if index >= maximum:
                break
            yield match.group("url")


def saved_page_links(
    html: str, *, maximum: int = 2_000
) -> Iterator[tuple[str, dict[str, list[str]]]]:
    """Yield official-absolute or same-origin-relative links from saved HTML.

    An absolute link must name the exact USC catalogue HTTPS origin. Relative
    links are resolved against that origin because browser-saved Acalog pages
    commonly use paths such as ``/preview_course.php?...``.
    """

    for raw_candidate in _raw_link_candidates(html, maximum):
        raw = unescape(raw_candidate).strip()
        if not raw:
            continue
        candidate = "https:" + raw if raw.startswith("//") else raw
        try:
            initial = urlsplit(candidate)
            if initial.scheme or initial.netloc:
                parsed = initial
            else:
                parsed = urlsplit(urljoin(_USC_ORIGIN, candidate))
            port = parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != "catalogue.usc.edu"
            or port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            continue
        yield (
            parsed.path.lower(),
            parse_qs(parsed.query, keep_blank_values=True),
        )
