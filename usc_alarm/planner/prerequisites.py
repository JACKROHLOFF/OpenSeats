"""Conservative offline parsing of saved USC catalogue course pages.

This module deliberately recognizes only a very small prerequisite grammar.
It never treats a missing label as evidence that a course has no
prerequisites, and it never turns alternatives or prose restrictions into a
verified dependency list.  The resulting plain dictionaries can be supplied
directly to :func:`usc_alarm.planner.solver.build_graduation_plans`.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .offerings import normalize_course_code


MAX_HTML_CHARS = 2_000_000
MAX_VISIBLE_TEXT_CHARS = 100_000
MAX_RAW_PREREQUISITE_CHARS = 2_000
MAX_COURSE_HEADINGS = 24
MAX_PREREQUISITE_LABELS = 8
MAX_PREREQUISITES = 32
MAX_CATALOGUE_LABEL_CHARS = 80
MAX_SOURCE_URL_CHARS = 1_000

_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "dd",
    "div",
    "dl",
    "dt",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "td",
    "th",
    "tr",
    "ul",
}
_IGNORED_TAGS = {"script", "style", "template", "noscript", "svg"}

_HEADING_HTML_RE = re.compile(
    r"<(?P<tag>h[1-3])\b(?P<attrs>[^>]*)>(?P<body>.*?)</(?P=tag)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COURSE_HEADING_RE = re.compile(
    r"^\s*(?P<department>[A-Za-z]{2,8})\s*"
    r"(?P<number>\d{2,4}[A-Za-z]?)\s*"
    r"(?:[-\u2013\u2014:]\s+)(?P<title>.+?)\s*$",
    re.DOTALL,
)
_PREREQUISITE_LABEL_RE = re.compile(
    r"\bPrerequisite(?:s|\(s\))?\s*:\s*", re.IGNORECASE
)
_NEXT_FIELD_RE = re.compile(
    r"\b(?:"
    r"Prerequisite(?:s|\(s\))?|"
    r"Co-?requisite(?:s|\(s\))?|Corequisite(?:s|\(s\))?|"
    r"Concurrent(?:\s+Enrollment)?|Registration\s+Restriction(?:s)?|"
    r"Recommended\s+Preparation|Grading\s+(?:Option|Type)|"
    r"Instruction\s+Mode|Course\s+Notes?|Note|Cross-?listed|"
    r"Terms?\s+Offered|Duplicate\s+Credit|Units?"
    r")\s*:",
    re.IGNORECASE,
)
_COURSE_CODE_TEXT = r"[A-Za-z]{2,8}\s*\d{2,4}[A-Za-z]?"
_SIMPLE_LIST_RE = re.compile(
    rf"^(?:{_COURSE_CODE_TEXT})"
    rf"(?:\s*(?:,\s*(?:and\s+)?|;\s*(?:and\s+)?|and\s+)"
    rf"(?:{_COURSE_CODE_TEXT}))*$",
    re.IGNORECASE,
)
_COURSE_CODE_RE = re.compile(rf"\b({_COURSE_CODE_TEXT})\b", re.IGNORECASE)
_EXPLICIT_NONE_RE = re.compile(
    r"^(?:none|no\s+prerequisite(?:s|\(s\))?)\.?$", re.IGNORECASE
)

_AMBIGUOUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:or|either|one\s+of|any\s+of|choose)\b", re.IGNORECASE),
        "Alternative or one-of prerequisites require review.",
    ),
    (
        re.compile(
            r"\b(?:co-?requisite|corequisite|concurrent(?:ly)?|simultaneous(?:ly)?)\b",
            re.IGNORECASE,
        ),
        "Co-requisite or concurrent-enrollment rules require review.",
    ),
    (
        re.compile(r"\b(?:permission|consent|approval|authorization)\b", re.IGNORECASE),
        "Permission or consent requirements require review.",
    ),
    (
        re.compile(
            r"\b(?:standing|freshman|sophomore|junior|senior|graduate\s+student)\b",
            re.IGNORECASE,
        ),
        "Class-standing requirements require review.",
    ),
    (
        re.compile(r"\b(?:GPA|grade|minimum\s+grade|better)\b", re.IGNORECASE),
        "GPA or grade requirements require review.",
    ),
    (
        re.compile(
            r"\b(?:placement|qualifying\s+(?:test|exam)|assessment\s+score)\b",
            re.IGNORECASE,
        ),
        "Placement or examination requirements require review.",
    ),
    (
        re.compile(
            r"\b(?:restriction|restricted|majors?\s+only|open\s+only)\b",
            re.IGNORECASE,
        ),
        "Registration restrictions require review.",
    ),
)


class _VisibleTextParser(HTMLParser):
    """Extract bounded visible text while preserving logical line breaks."""

    def __init__(self, *, limit: int = MAX_VISIBLE_TEXT_CHARS) -> None:
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.parts: list[str] = []
        self.length = 0
        self.truncated = False
        self._ignored_depth = 0

    def _append(self, value: str) -> None:
        if not value or self.truncated:
            return
        available = self.limit - self.length
        if available <= 0:
            self.truncated = True
            return
        if len(value) > available:
            self.parts.append(value[:available])
            self.length += available
            self.truncated = True
            return
        self.parts.append(value)
        self.length += len(value)

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        del attrs
        tag = tag.lower()
        if self._ignored_depth:
            if tag in _IGNORED_TAGS:
                self._ignored_depth += 1
            return
        if tag in _IGNORED_TAGS:
            self._ignored_depth = 1
            return
        if tag == "br" or tag in _BLOCK_TAGS:
            self._append("\n")

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._ignored_depth:
            if tag in _IGNORED_TAGS:
                self._ignored_depth -= 1
            return
        if tag in _BLOCK_TAGS:
            self._append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self._append(data)

    def text(self) -> str:
        lines = [re.sub(r"\s+", " ", line).strip() for line in self.parts_text().splitlines()]
        return "\n".join(line for line in lines if line)

    def parts_text(self) -> str:
        return "".join(self.parts)


def _visible_text(html: str, *, limit: int = MAX_VISIBLE_TEXT_CHARS) -> tuple[str, bool]:
    parser = _VisibleTextParser(limit=limit)
    parser.feed(html)
    parser.close()
    return parser.text(), parser.truncated


def _fragment_text(fragment: str) -> str:
    text, _ = _visible_text(fragment, limit=2_000)
    return re.sub(r"\s+", " ", text).strip()


def _obvious_markup_issue(html: str) -> str | None:
    """Find definite truncation without demanding XML-style browser HTML."""

    if "\x00" in html:
        return "The saved HTML contains a null byte and may be malformed."
    stripped = html.rstrip()
    if stripped.rfind("<") > stripped.rfind(">"):
        return "The saved HTML ends inside an unfinished tag."
    if html.count("<!--") != html.count("-->"):
        return "The saved HTML contains an unfinished comment."
    if re.search(r"<html\b", html, re.IGNORECASE) and not re.search(
        r"</html\s*>", html, re.IGNORECASE
    ):
        return "The saved full HTML document is missing its closing html tag."
    if re.search(r"<body\b", html, re.IGNORECASE) and not re.search(
        r"</body\s*>", html, re.IGNORECASE
    ):
        return "The saved full HTML document is missing its closing body tag."
    return None


def _course_identity(html: str) -> tuple[str | None, str | None, str | None]:
    matches = list(_HEADING_HTML_RE.finditer(html))
    if len(matches) > MAX_COURSE_HEADINGS:
        return None, None, "The page contains too many course-like headings to identify one course."

    candidates: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in matches:
        heading = _fragment_text(match.group("body"))
        course_match = _COURSE_HEADING_RE.fullmatch(heading)
        if course_match is None:
            continue
        code = normalize_course_code(
            f"{course_match.group('department')} {course_match.group('number')}"
        )
        title = re.sub(r"\s+", " ", course_match.group("title")).strip()
        if not title or len(title) > 300:
            continue
        key = (code, title.casefold())
        if key not in seen:
            seen.add(key)
            candidates.append((code, title))

    if not candidates:
        return None, None, "No single identifiable course heading was found."
    if len(candidates) != 1:
        return None, None, "The page contains multiple conflicting course headings."
    return candidates[0][0], candidates[0][1], None


def _units(text: str) -> float | None:
    values: set[float] = set()
    for line in text.splitlines():
        match = re.fullmatch(
            r"Units?\s*:\s*(\d+(?:\.\d+)?)\s*(?:units?)?\.?",
            line,
            re.IGNORECASE,
        )
        if match is None:
            continue
        value = float(match.group(1))
        if 0 < value <= 24:
            values.add(value)
    if len(values) == 1:
        return next(iter(values))
    return None


_TERMS_OFFERED_LABEL_RE = re.compile(
    r"Terms?\s+Offered\s*:\s*(?P<value>.+)", re.IGNORECASE
)
# Prefer full season names, then USC's Fa/Sp/Sm abbreviations so "Fall" is not
# reduced through a brittle substring match alone.
_SEASON_TOKEN_RE = re.compile(
    r"\b(?:Fall|Spring|Summer|Winter|Fa|Sp|Sm|Su|Wi)\b",
    re.IGNORECASE,
)
_SEASON_BY_TOKEN = {
    "fa": "Fall",
    "fall": "Fall",
    "sp": "Spring",
    "spring": "Spring",
    "sm": "Summer",
    "su": "Summer",
    "summer": "Summer",
    "wi": "Winter",
    "winter": "Winter",
}
_SEASON_ORDER = {"Fall": 0, "Spring": 1, "Summer": 2, "Winter": 3}


def _terms_offered(text: str) -> str | None:
    """Extract USC's authoritative "Terms Offered: FaSpSm" field, if present.

    Returns a deterministic, canonical comma list such as ``"Fall,Spring"``
    (ordered Fall, Spring, Summer, Winter) so the value is stable regardless of
    how the source lists the seasons. Unrecognized text yields ``None`` rather
    than a guess.
    """

    for line in text.splitlines():
        match = _TERMS_OFFERED_LABEL_RE.search(line)
        if match is None:
            continue
        value = match.group("value")
        # Catalogue HTML sometimes collapses Units and Terms Offered onto one
        # line, or trails the seasons with the next labelled field.
        next_field = _NEXT_FIELD_RE.search(value)
        if next_field is not None and next_field.start() > 0:
            value = value[: next_field.start()]
        # Compact abbreviations like FaSpSm have no word boundaries between
        # tokens; scan those with the shorter pattern as a fallback.
        tokens = _SEASON_TOKEN_RE.findall(value)
        if not tokens:
            tokens = re.findall(r"Fa|Sp|Sm|Su|Wi", value, flags=re.IGNORECASE)
        seasons: list[str] = []
        for token in tokens:
            name = _SEASON_BY_TOKEN.get(token.lower())
            if name and name not in seasons:
                seasons.append(name)
        if seasons:
            seasons.sort(key=lambda season: _SEASON_ORDER.get(season, 9))
            return ",".join(seasons)
        return None
    return None


def _prerequisite_values(text: str) -> tuple[list[str], bool]:
    matches = list(_PREREQUISITE_LABEL_RE.finditer(text))
    if not matches:
        return [], False
    if len(matches) > MAX_PREREQUISITE_LABELS:
        return [], True

    values: list[str] = []
    for match in matches:
        remainder = text[match.end() :]
        remainder = remainder.lstrip(" \t")
        if remainder.startswith("\n"):
            remainder = remainder.lstrip()
        value = remainder.split("\n", 1)[0].strip()
        next_field = _NEXT_FIELD_RE.search(value)
        if next_field is not None:
            value = value[: next_field.start()].strip()
        normalized = re.sub(r"\s+", " ", value).strip()
        if normalized not in values:
            values.append(normalized)
    return values, True


def _source_details(
    *,
    catoid: int,
    catalogue_label: str,
    source_url: str,
    verified_at: str | date | datetime | None,
) -> tuple[str, str | None]:
    try:
        parsed = urlsplit(source_url)
        query = parse_qs(parsed.query, keep_blank_values=True)
        port = parsed.port
    except ValueError:
        parsed = urlsplit("")
        query = {}
        port = None
    issue: str | None = None
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != "catalogue.usc.edu"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or bool(parsed.fragment)
    ):
        issue = "The source URL is not an official HTTPS USC catalogue course page."
    elif not re.fullmatch(r"/preview_course(?:_nopop)?\.php", parsed.path, re.IGNORECASE):
        issue = "The source URL does not identify a USC catalogue course preview page."
    elif set(query) != {"catoid", "coid"}:
        issue = "The source URL contains unexpected or missing parameters."
    elif query.get("catoid") != [str(catoid)]:
        issue = "The source URL catalogue ID does not match the supplied catoid."
    elif len(query.get("coid", [])) != 1 or not re.fullmatch(
        r"[1-9]\d*", query["coid"][0]
    ):
        issue = "The source URL does not contain one valid course ID."

    stamp = ""
    if verified_at is not None:
        if isinstance(verified_at, datetime):
            normalized_stamp = verified_at.isoformat(timespec="seconds")
        elif isinstance(verified_at, date):
            normalized_stamp = verified_at.isoformat()
        else:
            normalized_stamp = re.sub(r"\s+", " ", str(verified_at)).strip()
            if len(normalized_stamp) > 64:
                raise ValueError("verified_at must be at most 64 characters.")
            try:
                datetime.fromisoformat(normalized_stamp.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("verified_at must be an ISO-8601 date or datetime.") from exc
        stamp = f"; checked {normalized_stamp}"

    source = (
        f"USC Catalogue {catalogue_label} (catoid {catoid}); "
        f"{source_url}{stamp}"
    )
    return source, issue


def _unverified_record(
    *,
    course_code: str | None,
    title: str | None,
    units: float | None,
    raw_text: str | None,
    issue: str,
    source: str,
    terms_offered: str | None = None,
) -> dict[str, Any]:
    return {
        "course_code": course_code,
        "title": title,
        "units": units,
        "raw_prerequisite_text": raw_text,
        "prerequisites": [],
        "verified": False,
        "needs_review": True,
        "issue": issue,
        "source": source,
        "terms_offered": terms_offered,
    }


def parse_saved_course_html(
    html: str,
    *,
    catoid: int,
    catalogue_label: str,
    source_url: str,
    verified_at: str | date | datetime | None = None,
) -> dict[str, Any]:
    """Parse one saved USC course page into an exact-only solver record.

    Only an explicit list joined by commas, semicolons, or ``and`` is marked
    verified.  Alternatives, restrictions, prose, missing labels, and suspect
    source metadata are returned for review with the raw field text retained.
    The function performs no network or filesystem access.
    """

    if not isinstance(html, str):
        raise TypeError("html must be a string.")
    if len(html) > MAX_HTML_CHARS:
        raise ValueError(f"html must be at most {MAX_HTML_CHARS} characters.")
    if isinstance(catoid, bool) or not isinstance(catoid, int) or not 0 < catoid <= 1_000_000:
        raise ValueError("catoid must be a positive integer.")

    catalogue_label = re.sub(r"\s+", " ", str(catalogue_label or "")).strip()
    if not catalogue_label or len(catalogue_label) > MAX_CATALOGUE_LABEL_CHARS:
        raise ValueError(
            f"catalogue_label must be 1-{MAX_CATALOGUE_LABEL_CHARS} characters."
        )
    source_url = unescape(str(source_url or "").strip())
    if not source_url or len(source_url) > MAX_SOURCE_URL_CHARS:
        raise ValueError(f"source_url must be 1-{MAX_SOURCE_URL_CHARS} characters.")

    source, source_issue = _source_details(
        catoid=catoid,
        catalogue_label=catalogue_label,
        source_url=source_url,
        verified_at=verified_at,
    )
    markup_issue = _obvious_markup_issue(html)
    course_code, title, identity_issue = _course_identity(html)
    visible, text_truncated = _visible_text(html)
    units = _units(visible)
    terms_offered = _terms_offered(visible)
    raw_values, has_label = _prerequisite_values(visible)

    raw_text: str | None
    if not has_label:
        raw_text = None
    elif not raw_values:
        raw_text = ""
    elif len(raw_values) == 1:
        raw_text = raw_values[0]
    else:
        raw_text = " | ".join(raw_values)

    raw_truncated = raw_text is not None and len(raw_text) > MAX_RAW_PREREQUISITE_CHARS
    if raw_truncated:
        raw_text = raw_text[: MAX_RAW_PREREQUISITE_CHARS - 1].rstrip() + "\u2026"

    context_issue = next(
        (
            item
            for item in (
                source_issue,
                markup_issue,
                identity_issue,
                (
                    "The saved course page text exceeded the safe parsing limit."
                    if text_truncated
                    else None
                ),
            )
            if item
        ),
        None,
    )
    if context_issue:
        return _unverified_record(
            course_code=course_code,
            title=title,
            units=units,
            raw_text=raw_text,
            issue=context_issue,
            source=source,
            terms_offered=terms_offered,
        )
    if not has_label:
        return _unverified_record(
            course_code=course_code,
            title=title,
            units=units,
            raw_text=None,
            issue=(
                "No explicit prerequisite label was found; absence does not prove that "
                "the course has no prerequisites."
            ),
            source=source,
            terms_offered=terms_offered,
        )
    if len(raw_values) > 1:
        return _unverified_record(
            course_code=course_code,
            title=title,
            units=units,
            raw_text=raw_text,
            issue="Multiple conflicting prerequisite fields require review.",
            source=source,
            terms_offered=terms_offered,
        )
    if raw_text == "":
        return _unverified_record(
            course_code=course_code,
            title=title,
            units=units,
            raw_text=raw_text,
            issue="The prerequisite label has no value and may be truncated.",
            source=source,
            terms_offered=terms_offered,
        )
    if raw_truncated:
        return _unverified_record(
            course_code=course_code,
            title=title,
            units=units,
            raw_text=raw_text,
            issue="The prerequisite field exceeded the safe parsing limit.",
            source=source,
            terms_offered=terms_offered,
        )

    assert raw_text is not None
    if _EXPLICIT_NONE_RE.fullmatch(raw_text):
        prerequisites: list[str] = []
    else:
        for pattern, issue in _AMBIGUOUS_PATTERNS:
            if pattern.search(raw_text):
                return _unverified_record(
                    course_code=course_code,
                    title=title,
                    units=units,
                    raw_text=raw_text,
                    issue=issue,
                    source=source,
                )

        grammar_value = re.sub(r"\.\s*$", "", raw_text).strip()
        if _SIMPLE_LIST_RE.fullmatch(grammar_value) is None:
            return _unverified_record(
                course_code=course_code,
                title=title,
                units=units,
                raw_text=raw_text,
                issue=(
                    "The prerequisite field is not a simple explicit conjunction or "
                    "list of course codes."
                ),
                source=source,
            )
        codes = [
            normalize_course_code(match.group(1))
            for match in _COURSE_CODE_RE.finditer(grammar_value)
        ]
        if len(codes) > MAX_PREREQUISITES:
            return _unverified_record(
                course_code=course_code,
                title=title,
                units=units,
                raw_text=raw_text,
                issue=f"The prerequisite list exceeds the {MAX_PREREQUISITES}-course limit.",
                source=source,
            )
        prerequisites = list(dict.fromkeys(codes))
        if course_code in prerequisites:
            return _unverified_record(
                course_code=course_code,
                title=title,
                units=units,
                raw_text=raw_text,
                issue="The course appears to list itself as a prerequisite.",
                source=source,
            )

    return {
        "course_code": course_code,
        "title": title,
        "units": units,
        "raw_prerequisite_text": raw_text,
        "prerequisites": prerequisites,
        "verified": True,
        "needs_review": False,
        "issue": None,
        "source": source,
        "terms_offered": terms_offered,
    }
