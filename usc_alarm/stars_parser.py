"""Parse a USC STARS (Degree Progress) report PDF into structured data.

STARS is the authoritative record of a student's degree progress. This module
turns an uploaded STARS PDF into JSON-serializable data the Degree Status
Planner can display and cross-check against the USC catalogue. It never invents
or overrides a status — it only reflects what STARS already says.

The text layout produced by ``pypdf`` collapses each page into long,
space-joined runs with rows of underscores marking section boundaries. The
parser is written against that shape and is deliberately tolerant: anything it
can't confidently classify is preserved as raw text so the UI can still show it.
"""

from __future__ import annotations

import copy
import re
from typing import Any

# A run of underscores separates sections in the report.
_DIVIDER_RE = re.compile(r"_{10,}")
# Course row: 5-digit term (or 99993 transfer) then the rest up to the next
# row, requirement subgroup marker (e.g. "+  1)"), or divider.
_COURSE_RE = re.compile(
    r"(?P<term>\d{5}|99993)\s+(?P<rest>.*?)"
    r"(?=(?:\d{5}|99993)\s+[A-Z]"
    r"|(?:IP\+|IP\-|\+R|\+|\-)\s*\d+\)"
    r"|NEEDS:|SELECT FROM:|IN-PROCESS:|IN-P\b|EARNED:|-->\s*NEEDS:"
    r"|\d+\s+(?:COURSE|COURSES|SET|SETS)\s+TAKEN"
    r"|_{5,}|$)",
    re.DOTALL,
)
_UNITS_RE = re.compile(r"\d{1,3}\.\d")
# Requirement subgroup markers: +, -, +R, IP+, IP- followed by "N)".
_SUBREQ_RE = re.compile(r"(IP\+|IP\-|\+R|\+|\-)\s*(\d+)\)")
# Course-code-ish tokens inside "SELECT FROM:" lists.
_SELECT_TOKEN_RE = re.compile(
    r"CATEGORY\s+[A-Z][A-Z0-9-]*"
    r"|[A-Z]{2,5}\s?\d{2,3}[A-Z]?"
    r"|[A-Z]{2,5}\s?\d\*{2,}"
    r"|[A-Z]{2,5}\s?\*{2,}"
)

_STATUS_RE = re.compile(r"^(OK|NO|IP)\b")

# Markers where a section's descriptive title ends.
_TITLE_STOP_RE = re.compile(
    r"EARNED:|IN-PROCESS:|IN-P\b|-->\s*NEEDS:|NEEDS:|SELECT FROM:|NOTE:"
    r"|(?:IP\+|IP\-|\+R|\+|\-)\s*\d+\)|(?:IP\+|IP\-|\+R)\s|(?:\d{5}|99993)\s+[A-Z]"
    r"|[\d.]+\s*UNITS\s+EARNED"
    r"|\d+\s+(?:COURSE|COURSES|SET|SETS)\s+TAKEN|\d+\s+SUB-GROUP"
)

_SKIP_PREFIXES = (
    "PRINT REPORT",
    "YOU MAY DIRECTLY ACCESS",
    "COMPLETED DEGREE REQUIREMENTS",
    "PERTINENT DATA",
    "STARS REPORT FOR",
    "****",
    "NOTE: THE LEGEND",
    "LEGEND",
    "####",
    "PLEASE NOTE THE FOLLOWING",
    "THE DEGREE PROGRESS ADVISEMENT",
    "END OF ANALYSIS",
    "AT LEAST ONE REQUIREMENT",
    "ALL REQUIREMENTS FOR THIS",
    "NEED HELP",
    "TECHNICAL ISSUES",
    "PRIVACY NOTICE",
)

_SEASONS = {"1": "Spring", "2": "Summer", "3": "Fall"}


def term_label(code: str | int | None) -> str:
    """Turn a STARS term code like 20263 into 'Fall 2026'."""
    if code is None:
        return ""
    text = str(code).strip()
    # 99993 is STARS' sentinel for transfer/AP credit, not a real term.
    if text == "99993":
        return "Transfer"
    if len(text) != 5 or not text.isdigit():
        return text
    year = text[:4]
    season = _SEASONS.get(text[4], "")
    return f"{season} {year}".strip()


def catalog_year_label(code: str | None) -> str:
    """Turn a catalog-year code like 20253 into '2025-2026'."""
    if not code:
        return ""
    text = str(code).strip()
    if len(text) < 4 or not text[:4].isdigit():
        return text
    year = int(text[:4])
    return f"{year}-{year + 1}"


def _clean(text: str) -> str:
    """Collapse whitespace runs to single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def extract_text(pdf_bytes: bytes) -> str:
    """Extract raw text from a STARS PDF using pypdf.

    Imported lazily so the text parser can be used (and tested) without the
    optional PDF dependency installed.
    """
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join(
        _strip_page_chrome(page.extract_text() or "", page_number=index)
        for index, page in enumerate(reader.pages, start=1)
    )


def _strip_page_chrome(text: str, *, page_number: int = 1) -> str:
    """Remove Safari/iOS print headers that can land inside STARS rows.

    Printed STARS PDFs repeat a timestamp, document title, private report URL,
    and page counter on each page. PDF text ordering sometimes appends that
    chrome directly to a course name or requirement title. It is not academic
    evidence and must never enter a saved plan.
    """
    text = text.replace("\u202f", " ").replace("\u00a0", " ")
    cleaned: list[str] = []
    timestamp_title = re.compile(
        r"(?:^|\s+)\d{1,2}/\d{1,2}/\d{2,4},\s+\d{1,2}:\d{2}\s+[AP]M"
        r"\s+USC STARS Report.*$",
        re.IGNORECASE,
    )
    private_url_suffix = re.compile(
        r"(?:^|\s+)https?://stars\.usc\.edu/\S+.*$", re.IGNORECASE
    )
    for line in text.splitlines():
        line = timestamp_title.sub("", line)
        line = private_url_suffix.sub("", line)
        stripped = line.strip()
        if not stripped:
            cleaned.append("")
            continue
        if re.match(r"https?://stars\.usc\.edu/", stripped, re.IGNORECASE):
            continue
        if re.fullmatch(r"(?:Page\s+)?\d+\s+(?:of|/)\s*\d+", stripped, re.I):
            continue
        # Some browser print layouts emit the title without its timestamp on
        # later pages. Preserve page one's real "STARS Report for ..." header.
        if page_number > 1 and stripped.casefold() == "usc stars report":
            continue
        cleaned.append(line.rstrip())
    return "\n".join(cleaned)


def canonical_course_code(code: str | None) -> str:
    """Return one display/key form for ordinary USC course codes."""
    raw = re.sub(r"\s+", " ", (code or "").strip().upper())
    match = re.fullmatch(r"([A-Z]{2,7})\s*(\d{2,4}[A-Z]?)", raw)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    return raw


def transcript_courses(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return canonical, de-duplicated course attempts from parsed STARS.

    STARS intentionally repeats the same course beneath each requirement it
    satisfies. The planner needs transcript attempts, not those repeated
    requirement appearances, so the key includes term, course, units, grade,
    and progress state while retaining the cleanest available course name.
    """
    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    for section in data.get("sections", []):
        groups = [section]
        groups.extend(section.get("subrequirements") or [])
        for group in groups:
            for course in group.get("courses") or []:
                normalized = dict(course)
                normalized["code"] = canonical_course_code(course.get("code"))
                key = (
                    normalized.get("term"),
                    normalized.get("code"),
                    normalized.get("units"),
                    normalized.get("grade"),
                    bool(normalized.get("in_progress")),
                )
                prior = by_key.get(key)
                if prior is None or len(normalized.get("name") or "") < len(
                    prior.get("name") or ""
                ):
                    by_key[key] = normalized
    return sorted(
        by_key.values(),
        key=lambda course: (
            str(course.get("term") or ""),
            str(course.get("code") or ""),
        ),
    )


def _course_flags(code_part: str) -> tuple[str, list[str]]:
    """Split the pre-units chunk into a course code and any suffix flags."""
    tokens = code_part.split()
    if not tokens:
        return "", []
    first = tokens[0]
    rest = tokens[1:]
    # Department split across two tokens: "IR 210", "OT 310", "TRNSFR WORK".
    if re.fullmatch(r"[A-Z]{2,7}", first) and rest and re.fullmatch(
        r"\d+[A-Z]?|WORK", rest[0]
    ):
        code = f"{first} {rest[0]}"
        flag_tokens = rest[1:]
    else:
        code = first
        flag_tokens = rest
    flags = [t for t in flag_tokens if re.fullmatch(r"[A-Z]{1,2}", t)]
    return code, flags


def _parse_course(term: str, rest: str) -> dict[str, Any] | None:
    rest = rest.strip()
    units_match = _UNITS_RE.search(rest)
    if not units_match:
        return None
    code_part = rest[: units_match.start()].strip()
    code, flags = _course_flags(code_part)
    if not code:
        return None
    units = units_match.group(0)
    tail = rest[units_match.end():].strip()

    grade_match = re.match(r"([A-Z]{1,2}[+\-]?)", tail)
    grade = grade_match.group(1) if grade_match else ""
    remainder = tail[grade_match.end():].strip() if grade_match else tail
    course_flags: list[str] = []
    # Status flags like ">IP" are glued to the name (">IPIntroduction ...").
    # Match the ">"-prefixed form without a word boundary, or a standalone
    # flag token followed by one.
    while True:
        flag_match = re.match(r">(IP|IX|EX|OS|FF|MG|D|Z|R|P)", remainder)
        if not flag_match:
            flag_match = re.match(r"(IP|IX|EX|OS|FF|MG|D|Z|R|P)\b", remainder)
        if not flag_match:
            break
        course_flags.append(flag_match.group(1))
        remainder = remainder[flag_match.end():].strip()

    name = _clean(remainder)
    in_progress = grade == "RG" or "IP" in course_flags
    transfer = grade == "TR"
    completed = bool(re.fullmatch(r"[A-F][+\-]?", grade)) and not in_progress
    return {
        "term": term,
        "term_label": term_label(term),
        "code": code,
        "units": units,
        "grade": grade,
        "suffix_flags": flags,
        "course_flags": course_flags,
        "name": name,
        "in_progress": in_progress,
        "transfer": transfer,
        "completed": completed,
    }


def extract_courses(text: str) -> list[dict[str, Any]]:
    """Pull every course row out of a (flattened) block of STARS text."""
    courses: list[dict[str, Any]] = []
    for match in _COURSE_RE.finditer(text):
        parsed = _parse_course(match.group("term"), match.group("rest"))
        if parsed:
            courses.append(parsed)
    return courses


def _select_tokens(text: str) -> list[str]:
    return [_clean(tok) for tok in _SELECT_TOKEN_RE.findall(text)]


def _extract_select_from(text: str) -> list[str]:
    """Collect course tokens from every 'SELECT FROM:' clause in a block."""
    tokens: list[str] = []
    clause = re.compile(
        r"SELECT FROM:\s*(.*?)"
        r"(?=SELECT FROM:|(?:IP\+|IP\-|\+R|\+|\-)\s*\d+\)|NEEDS:|EARNED:|$)"
    )
    for match in clause.finditer(text):
        tokens.extend(_select_tokens(match.group(1)))
    # De-dupe while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return unique


def _first_metric(text: str, label: str) -> str | None:
    """Return the value after a metric label (EARNED:, NEEDS:, …).

    STARS sometimes puts each metric on its own line and sometimes collapses
    them onto one long run. Capture only through the end of the current line
    or the next known metric/token so we never bleed across blank ``IP``
    banners into the following course rows.
    """
    match = re.search(
        rf"{label}\s*([^\n]*?)\s*(?="
        rf"IN-PROCESS:|-->\s*NEEDS:|NEEDS:|SELECT FROM:|EARNED:|NOTE:"
        rf"|IN-P\b|(?:IP\+|IP\-|\+R|\+|\-)\s*\d+\)"
        rf"|(?:\d{{5}}|99993)\s+[A-Z]|\n|$)",
        text,
    )
    if not match:
        return None
    value = _clean(match.group(1))
    return value or None


def _section_title(body: str) -> str:
    stop = _TITLE_STOP_RE.search(body)
    title = body[: stop.start()] if stop else body
    return _clean(title).rstrip(":")


def _classify(title: str) -> str:
    upper = title.upper()
    if "MAJOR REQUIREMENTS FOR" in upper:
        return "major"
    if "MINOR REQUIREMENTS FOR" in upper or (
        "MINOR" in upper and "UNIQUE" in upper
    ):
        return "minor"
    if "GENERAL EDUCATION" in upper:
        return "ge"
    if "WRITING" in upper or "COMPOSITION" in upper:
        return "writing"
    if "FOREIGN LANGUAGE" in upper:
        return "language"
    if "GPA" in upper:
        return "gpa"
    if "CURRENT REGISTRATION" in upper:
        return "registration"
    if "OTHER COURSES" in upper:
        return "other_courses"
    if "TIME TO DEGREE" in upper:
        return "time"
    # Marshall / business-school core blocks that aren't titled as the major
    # but still belong with major progress.
    if "BUSINESS COURSES" in upper or "CORE BUSINESS" in upper:
        return "major"
    if "UNIT" in upper or "LIMIT OF" in upper or "COLLEGE" in upper:
        return "units"
    return "other"


# Display grouping for Explore your report. Order is intentional.
REQUIREMENT_CATEGORY_ORDER: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("general_education", "General Ed", ("writing", "ge", "language")),
    ("gpa", "GPA", ("gpa",)),
    ("units", "Units", ("units",)),
    ("major", "Major Requirements", ("major",)),
    ("minor", "Minor Requirements", ("minor",)),
    ("registration", "Current registration", ("registration",)),
    ("other_courses", "Other courses", ("other_courses",)),
    ("other", "Other", ("other",)),
)

_TITLE_ACRONYMS = {
    "usc": "USC",
    "gpa": "GPA",
    "ge": "GE",
    "ba": "BA",
    "bs": "BS",
    "bfa": "BFA",
    "ma": "MA",
    "ms": "MS",
    "mba": "MBA",
    "phd": "PhD",
    "stars": "STARS",
    "oasis": "OASIS",
}


def format_stars_title(title: str | None) -> str:
    """Turn STARS ALL-CAPS titles into readable sentence case."""
    text = _clean(title or "")
    if not text:
        return ""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return text
    if sum(1 for c in letters if c.isupper()) / len(letters) < 0.65:
        return text

    protected: list[str] = []

    def _protect(match: re.Match[str]) -> str:
        protected.append(f"{match.group(1).upper()}.{match.group(2).upper()}.")
        return f"\0{len(protected) - 1}\0"

    # Trailing \b fails after a period (both sides are non-word chars).
    work = re.sub(r"\b([A-Za-z])\.\s*([A-Za-z])\.(?=\s|$|:|,)", _protect, text)
    work = work.lower()
    if work[:1].isalpha():
        work = work[0].upper() + work[1:]

    def _acronym(match: re.Match[str]) -> str:
        word = match.group(0)
        return _TITLE_ACRONYMS.get(word.lower(), word)

    work = re.sub(r"\b[a-z]{2,}\b", _acronym, work)
    for index, value in enumerate(protected):
        work = work.replace(f"\0{index}\0", value)
    return work


def group_requirement_sections(
    sections: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Group parsed STARS sections into display categories."""
    kind_to_key = {
        kind: key
        for key, _label, kinds in REQUIREMENT_CATEGORY_ORDER
        for kind in kinds
    }
    buckets: dict[str, list[dict[str, Any]]] = {
        key: [] for key, _label, _kinds in REQUIREMENT_CATEGORY_ORDER
    }
    for index, section in enumerate(sections or []):
        if not section.get("title"):
            continue
        key = kind_to_key.get(str(section.get("kind") or "other"), "other")
        buckets[key].append({**section, "_index": index + 1})
    return [
        {"key": key, "label": label, "sections": buckets[key]}
        for key, label, _kinds in REQUIREMENT_CATEGORY_ORDER
        if buckets[key]
    ]


def _parse_subrequirements(body: str) -> list[dict[str, Any]]:
    markers = list(_SUBREQ_RE.finditer(body))
    subreqs: list[dict[str, Any]] = []
    for idx, match in enumerate(markers):
        end = markers[idx + 1].start() if idx + 1 < len(markers) else len(body)
        chunk = body[match.start():end]
        marker = match.group(1)
        inner = chunk[match.end() - match.start():]
        taken = re.search(r"(\d+)\s+(?:COURSE|COURSES|SET|SETS)\s+TAKEN", inner)
        subreqs.append(
            {
                "marker": marker,
                "number": int(match.group(2)),
                "met": marker.startswith("+"),
                "in_progress": marker.startswith("IP"),
                "title": _section_title(inner),
                "needs": _first_metric(inner, "NEEDS:"),
                "select_from": _extract_select_from(inner),
                "courses": extract_courses(inner),
                "taken": int(taken.group(1)) if taken else None,
            }
        )
    return subreqs


def _parse_section(chunk: str) -> dict[str, Any] | None:
    chunk = chunk.strip()
    if not chunk:
        return None
    upper = chunk.upper()
    for prefix in _SKIP_PREFIXES:
        if upper.startswith(prefix):
            return None

    status_match = _STATUS_RE.match(chunk)
    status = status_match.group(1) if status_match else None
    body = chunk[status_match.end():].strip() if status_match else chunk

    title = _section_title(body)
    kind = _classify(title)
    if kind in ("time",):
        return None
    if not title and not status:
        return None

    earned = _first_metric(body, "EARNED:")
    in_process = None
    ip_match = re.search(r"IN-PROCESS:\s*([\d.]+)\s*UNITS", body)
    if ip_match:
        in_process = f"{ip_match.group(1)} UNITS"
    needs = _first_metric(body, r"-->\s*NEEDS:") or _first_metric(body, "NEEDS:")

    return {
        "status": status,
        "kind": kind,
        "title": title,
        "earned": earned,
        "in_process": in_process,
        "needs": needs,
        "select_from": _extract_select_from(body),
        "courses": extract_courses(body),
        "subrequirements": _parse_subrequirements(body),
        "raw": _clean(chunk),
    }


def _parse_units(full: str) -> dict[str, Any]:
    units: dict[str, Any] = {}
    req = re.search(r"A MINIMUM OF\s+(\d+)\s+UNITS IS REQUIRED FOR DEGREE", full)
    if not req:
        req = re.search(r"units REQUIRED for this Degree:\s*([\d.]+)", full)
    if req:
        units["required"] = float(req.group(1))
    block = re.search(
        r"REQUIRED FOR DEGREE COMPLETION.*?EARNED:\s*([\d.]+)\s*UNITS"
        r"\s*IN-PROCESS:\s*([\d.]+)\s*UNITS\s*-->\s*NEEDS:\s*([\d.]+)\s*UNITS",
        full,
        re.DOTALL,
    )
    if block:
        units["earned"] = float(block.group(1))
        units["in_process"] = float(block.group(2))
        units["needs"] = float(block.group(3))
    return units


def parse_stars(text: str) -> dict[str, Any]:
    """Parse extracted STARS text into structured, JSON-serializable data."""
    full = _clean(text)

    def find(pattern: str, group: int = 1) -> str | None:
        match = re.search(pattern, full)
        return _clean(match.group(group)) if match else None

    program_code = find(r"PROGRAM:\s*(\d+)")
    catalog_year = find(r"CATALOG YEAR:\s*(\d{5})")
    major = None
    if program_code:
        # e.g. "1472 Political Economy AT LEAST" or "486 Business Administration\n"
        major = find(
            rf"\b{re.escape(program_code)}\s+"
            rf"([A-Z][A-Za-z][A-Za-z ,&/'-]+?)"
            rf"(?=\s*(?:\n|AT LEAST|https?:|_|$))"
        )
    if not major:
        # Standalone ALL-CAPS major line just above the pertinent-data divider.
        major = find(
            r"\n([A-Z][A-Z][A-Z ]{2,60}?)\s*\n\s*_{5,}\s*\n\s*PERTINENT DATA"
        )
        if major:
            major = major.title()
    if not major:
        # Fall back to the requirement heading, e.g.
        # "MAJOR REQUIREMENTS FOR BUSINESS ADMINISTRATION - ACCOUNTING COURSES:"
        # or "MAJOR REQUIREMENTS FOR B.A. POLITICAL ECONOMY:"
        major = find(
            r"MAJOR REQUIREMENTS FOR\s+(.+?)(?:\s+COURSES)?\s*:"
        )
        if major:
            major = re.sub(r"\s*-\s*", " — ", major)
            major = major.title()

    header = {
        "student_name": find(r"STARS Report for\s+(.+?)\s+ID#"),
        "program_code": program_code,
        "degree": find(r"(BACHELOR OF [A-Z]+|MASTER OF [A-Z ]+?|DOCTOR OF [A-Z ]+?)\s"),
        "major": major,
        "minor": find(r"MINOR:\s*([A-Za-z][A-Za-z ]+?)\s+\d{5}"),
        "catalog_year": catalog_year,
        "catalog_year_label": catalog_year_label(catalog_year),
        "class_level": find(r"Current Class Level\s+([A-Za-z]+)"),
        "term_of_entrance": find(r"Term of USC Entrance\s+(\d{5})"),
        "prepared": find(r"PREPARED:\s*([\d/]+\s*-\s*[\d:]+)"),
    }
    header["term_of_entrance_label"] = term_label(header["term_of_entrance"])

    overall_status = None
    if re.search(r"AT LEAST ONE REQUIREMENT HAS NOT BEEN SATISFIED", full):
        overall_status = "At least one requirement has not been satisfied."
    elif re.search(r"ALL REQUIREMENTS.*SATISFIED", full):
        overall_status = "All requirements satisfied."

    time_match = re.search(
        r"TIME TO DEGREE COMPLETION STATUS\s*\**\s*(.*?)\s*_{2,}", full
    )
    time_to_degree = _clean(time_match.group(1)) if time_match else None

    sections: list[dict[str, Any]] = []
    for chunk in _DIVIDER_RE.split(text):
        section = _parse_section(chunk)
        if section:
            sections.append(section)

    return {
        "header": header,
        "overall_status": overall_status,
        "time_to_degree": time_to_degree,
        "units": _parse_units(full),
        "sections": sections,
    }


def summarize(data: dict[str, Any]) -> dict[str, Any]:
    """Build a small, display-friendly summary from parsed STARS data."""
    header = data.get("header", {})
    units = data.get("units", {})
    sections = data.get("sections", [])

    def count(kind: str) -> int:
        return sum(1 for s in sections if s.get("kind") == kind)

    satisfied = sum(1 for s in sections if s.get("status") == "OK")
    outstanding = sum(1 for s in sections if s.get("status") == "NO")
    in_progress = sum(1 for s in sections if s.get("status") == "IP")

    required = units.get("required")
    earned = units.get("earned")
    percent = None
    if required and earned is not None:
        try:
            percent = max(0, min(100, round((earned / required) * 100)))
        except ZeroDivisionError:
            percent = None

    return {
        "student_name": header.get("student_name"),
        "degree": header.get("degree"),
        "major": header.get("major"),
        "minor": header.get("minor"),
        "catalog_year_label": header.get("catalog_year_label"),
        "overall_status": data.get("overall_status"),
        "units": units,
        "unit_percent": percent,
        "counts": {
            "major": count("major"),
            "minor": count("minor"),
            "ge": count("ge"),
            "satisfied": satisfied,
            "outstanding": outstanding,
            "in_progress": in_progress,
            "sections": len(sections),
        },
    }


# Sections that describe context rather than something the student must do.
_NON_ACTIONABLE_KINDS = {"gpa", "registration", "other_courses"}


def outstanding_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten everything still outstanding into a graduation to-do list.

    Walks the parsed requirements and returns the concrete, unmet pieces:
    for requirements with subgroups, each subgroup that is neither met nor in
    progress; otherwise the requirement itself when its status is ``NO``.
    In-progress work is intentionally excluded — it's already handled.
    """
    items: list[dict[str, Any]] = []
    for section in data.get("sections", []):
        kind = section.get("kind")
        if kind in _NON_ACTIONABLE_KINDS:
            continue
        subs = section.get("subrequirements") or []
        if subs:
            for sub in subs:
                if sub.get("met") or sub.get("in_progress"):
                    continue
                items.append(
                    {
                        "requirement": section.get("title"),
                        "kind": kind,
                        "detail": sub.get("title"),
                        "needs": sub.get("needs"),
                        "options": sub.get("select_from") or [],
                    }
                )
        elif section.get("status") == "NO":
            items.append(
                {
                    "requirement": section.get("title"),
                    "kind": kind,
                    "detail": None,
                    "needs": section.get("needs"),
                    "options": section.get("select_from") or [],
                }
            )
    return items


def apply_overrides(
    data: dict[str, Any],
    *,
    header: dict[str, str] | None = None,
    units: dict[str, float | None] | None = None,
    section_statuses: dict[int, str] | None = None,
    section_needs: dict[int, str] | None = None,
    sub_states: dict[tuple[int, int], str] | None = None,
    sub_needs: dict[tuple[int, int], str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Apply user overrides onto a deep copy of parsed STARS data.

    Returns ``(updated_data, changed_field_labels)``. Status values for
    sections are ``OK`` / ``NO`` / ``IP`` / ``""``. Sub-requirement states
    are ``met`` / ``outstanding`` / ``in_progress``.
    """
    out = copy.deepcopy(data)
    changed: list[str] = []
    hdr = out.setdefault("header", {})
    if header:
        for key, label in (
            ("student_name", "Student name"),
            ("degree", "Degree"),
            ("major", "Major"),
            ("minor", "Minor"),
            ("catalog_year_label", "Catalog year"),
            ("class_level", "Class level"),
        ):
            if key not in header:
                continue
            new = (header[key] or "").strip() or None
            old = hdr.get(key)
            if (old or None) != new:
                changed.append(label)
            hdr[key] = new

    if units is not None:
        current = out.setdefault("units", {})
        for key, label in (
            ("required", "Units required"),
            ("earned", "Units earned"),
            ("in_process", "Units in progress"),
            ("needs", "Units needed"),
        ):
            if key not in units:
                continue
            new = units[key]
            old = current.get(key)
            if old != new:
                changed.append(label)
            current[key] = new

    sections = out.get("sections") or []
    for idx, section in enumerate(sections):
        if section_statuses and idx in section_statuses:
            new_status = section_statuses[idx]
            if new_status not in ("OK", "NO", "IP", ""):
                new_status = section.get("status") or ""
            if (section.get("status") or "") != new_status:
                changed.append(
                    f"Status · {(section.get('title') or 'Requirement')[:48]}"
                )
            section["status"] = new_status or None
        if section_needs and idx in section_needs:
            new_needs = (section_needs[idx] or "").strip() or None
            if (section.get("needs") or None) != new_needs:
                changed.append(
                    f"Needs · {(section.get('title') or 'Requirement')[:48]}"
                )
            section["needs"] = new_needs
        for j, sub in enumerate(section.get("subrequirements") or []):
            if sub_states and (idx, j) in sub_states:
                state = sub_states[(idx, j)]
                was_met = bool(sub.get("met"))
                was_ip = bool(sub.get("in_progress"))
                if state == "met":
                    sub["met"] = True
                    sub["in_progress"] = False
                    sub["marker"] = "+"
                elif state == "in_progress":
                    sub["met"] = False
                    sub["in_progress"] = True
                    sub["marker"] = "IP+"
                else:
                    sub["met"] = False
                    sub["in_progress"] = False
                    sub["marker"] = "-"
                if was_met != sub["met"] or was_ip != sub["in_progress"]:
                    changed.append(
                        f"Sub · {(sub.get('title') or 'Sub-group')[:48]}"
                    )
            if sub_needs and (idx, j) in sub_needs:
                new_needs = (sub_needs[(idx, j)] or "").strip() or None
                if (sub.get("needs") or None) != new_needs:
                    changed.append(
                        f"Needs · {(sub.get('title') or 'Sub-group')[:48]}"
                    )
                sub["needs"] = new_needs

    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique = []
    for item in changed:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    out["overrides"] = unique
    return out, unique


def parse_pdf(pdf_bytes: bytes) -> dict[str, Any]:
    """Convenience: extract text from a STARS PDF and parse it."""
    return parse_stars(extract_text(pdf_bytes))
