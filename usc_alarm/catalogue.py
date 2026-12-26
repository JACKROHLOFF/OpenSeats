"""USC catalogue metadata and offline-import support.

CoursePilot never contacts catalogue.usc.edu. The catalogue sits behind an
AWS WAF challenge and USC's robots policy disallows its AJAX/search routes, so
operators save official pages in a browser and import compact parsed records
offline. The current catalogue year is the newest one imported (or the
built-in default). URLs built here are only links for people to open.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_URL = "https://catalogue.usc.edu"

# The catalogue year used until a newer one is imported.
FALLBACK_CATALOGUE = {
    "catoid": 22,
    "year_start": 2026,
    "year_end": 2027,
    "label": "2026-2027",
    "archived": False,
    "current": True,
}

# Navoid for the "Programs, Minors and Certificates" listing page.
PROGRAMS_LIST_NAVOID = 9396

BUNDLED_DATA_DIR = Path(__file__).resolve().parent / "data"


class CatalogueError(Exception):
    """The catalogue could not be read."""


def _tags_to_text(html: str) -> str:
    """Strip HTML tags/entities to readable text."""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&#160;", " ")
        .replace("&rsquo;", "'")
        .replace("&ndash;", "-")
        .replace("&mdash;", "-")
    )
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------------ year discovery

_OPTION_RE = re.compile(
    r"<option\s+value=\"(?P<catoid>\d+)\"(?P<attrs>[^>]*)>\s*"
    r"USC Catalogue\s+(?P<start>\d{4})-(?P<end>\d{4})(?P<trailer>[^<]*)",
    re.IGNORECASE,
)


def parse_catalogues(html: str) -> list[dict[str, Any]]:
    """Parse the catalogue-year <option> list from the landing page."""
    catalogues: list[dict[str, Any]] = []
    for match in _OPTION_RE.finditer(html):
        trailer = match.group("trailer") or ""
        attrs = match.group("attrs") or ""
        archived = "ARCHIVED" in trailer.upper()
        catalogues.append(
            {
                "catoid": int(match.group("catoid")),
                "year_start": int(match.group("start")),
                "year_end": int(match.group("end")),
                "label": f"{match.group('start')}-{match.group('end')}",
                "archived": archived,
                "current": ("selected" in attrs.lower()) and not archived,
            }
        )
    return catalogues


def pick_current(catalogues: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose the live catalogue: the selected non-archived one, else newest."""
    if not catalogues:
        return None
    for cat in catalogues:
        if cat["current"]:
            return cat
    live = [c for c in catalogues if not c["archived"]] or catalogues
    return max(live, key=lambda c: c["year_start"])


# ---------------------------------------------------------- program index

_INDEX_LINK_RE = re.compile(
    r"href=\"(?:https://catalogue\.usc\.edu)?/?preview_program\.php\?"
    r"catoid=(?P<catoid>\d+)&(?:amp;)?poid=(?P<poid>\d+)[^\"]*\""
    r"[^>]*>(?P<text>.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)


def parse_program_index(html: str) -> list[dict[str, Any]]:
    """Parse every program link from a saved programs-list catalogue page."""
    programs: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for match in _INDEX_LINK_RE.finditer(html):
        catoid = int(match.group("catoid"))
        poid = int(match.group("poid"))
        title = _tags_to_text(match.group("text"))
        if not title:
            continue
        key = (catoid, poid)
        if key in seen:
            continue
        seen.add(key)
        programs.append(
            {
                "catoid": catoid,
                "poid": poid,
                "title": title,
                "url": (
                    f"{BASE_URL}/preview_program.php?catoid={catoid}&poid={poid}"
                ),
            }
        )
    return programs


def _search_tokens(raw: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9]+", raw.strip().lower()) if tok]


def _title_core(title: str) -> str:
    """Strip degree suffixes so STARS names match catalogue titles.

    "Political Economy (BA)" / "Business Finance Minor" → cores that line up
    with STARS header names like "Political Economy" / "Business Finance".
    """
    cleaned = title.strip().rstrip("*").strip()
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()
    if cleaned.casefold().endswith(" minor"):
        cleaned = cleaned[: -len(" minor")].strip()
    if cleaned.casefold().endswith(" certificate"):
        cleaned = cleaned[: -len(" certificate")].strip()
    return cleaned


def rank_program_matches(
    programs: list[dict[str, Any]],
    keyword: str,
    *,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """Rank local index entries for a STARS major/minor keyword."""
    kw = keyword.strip()
    if not kw or not programs:
        return []

    kw_cf = kw.casefold()
    tokens = _search_tokens(kw)
    wants_minor = (kind or "").lower() == "minor" or "minor" in kw_cf
    wants_major = (kind or "").lower() == "major"

    exact = [p for p in programs if p["title"].casefold() == kw_cf]
    if exact:
        return exact

    core_exact = [
        p for p in programs if _title_core(p["title"]).casefold() == kw_cf
    ]
    if core_exact:
        if wants_minor:
            minors = [p for p in core_exact if "minor" in p["title"].casefold()]
            if minors:
                return minors
        if wants_major:
            # A STARS undergraduate major such as "Economics" also core-
            # matches USC's MS and PhD entries. Prefer unambiguously
            # undergraduate degrees; never let list ordering select a
            # graduate program for degree verification.
            undergraduate = [
                p for p in core_exact
                if re.search(
                    r"\((?:BA|BS|BFA|BARCH|BM|BMus|BDes|BLA)\)\s*$",
                    p["title"],
                    re.IGNORECASE,
                )
            ]
            if undergraduate:
                return undergraduate
            majors = [
                p for p in core_exact
                if "minor" not in p["title"].casefold()
                and not re.search(
                    r"\((?:MA|MS|MBA|MFA|MARCH|PHD|EDD|JD|MD)\)\s*$",
                    p["title"],
                    re.IGNORECASE,
                )
            ]
            if majors:
                return majors
        return core_exact

    candidates: list[dict[str, Any]] = []
    for program in programs:
        title_cf = program["title"].casefold()
        core_cf = _title_core(program["title"]).casefold()
        if (
            kw_cf in title_cf
            or kw_cf in core_cf
            or all(token in title_cf for token in tokens)
        ):
            candidates.append(program)

    def sort_key(program: dict[str, Any]) -> tuple[int, int, str]:
        title = program["title"]
        title_cf = title.casefold()
        core_cf = _title_core(title).casefold()
        score = len(title)
        is_minor = "minor" in title_cf
        if wants_minor:
            score += -100 if is_minor else 80
        elif wants_major:
            score += 80 if is_minor else -20
        elif is_minor:
            score += 40
        if core_cf == kw_cf:
            score -= 120
        if core_cf.startswith(kw_cf) or title_cf.startswith(kw_cf):
            score -= 50
        if kw_cf in core_cf:
            score -= 25
        if re.search(r"\((BA|BS|BFA|BArch|BM)\)", title) and not is_minor:
            score -= 10
        return (score, len(title), title_cf)

    candidates.sort(key=sort_key)
    return candidates


# ------------------------------------------------------------ program page

_H_RE = re.compile(r"<h(?P<lvl>[1-4])[^>]*>(?P<text>.*?)</h(?P=lvl)>", re.S | re.I)
_COURSE_ANCHOR_RE = re.compile(
    r"<a[^>]*href=\"(?P<url>[^\"]*preview_course[^\"]*)\"[^>]*>(?P<text>.*?)</a>",
    re.S | re.I,
)
_BLOCK_TEXT_RE = re.compile(r"<(?:p|li)[^>]*>(?P<text>.*?)</(?:p|li)>", re.S | re.I)
_COURSE_TEXT_RE = re.compile(
    r"^(?P<code>[A-Z]{2,5}\s?\d{2,4}[A-Za-z]{0,3})\s*[-–:]?\s*(?P<title>.*)$"
)
_UNITS_AFTER_RE = re.compile(r"Units?:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_FB_TITLE_RE = re.compile(r"I just discovered '([^']+)'", re.IGNORECASE)
_ARIA_COURSE_RE = re.compile(
    r'aria-label="View course details for\s+([^"]+)"', re.IGNORECASE
)
_AJAX_COURSE_LINK_RE = re.compile(
    r">([A-Z]{2,5}\s?\d{2,4}[A-Za-z]{0,3}[^<]{0,120}?)</a>\s*Units?:\s*"
    r"(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _course_from_anchor(text: str, following: str) -> dict[str, Any] | None:
    label = _tags_to_text(text)
    match = _COURSE_TEXT_RE.match(label)
    if not match:
        return None
    units_match = _UNITS_AFTER_RE.search(following[:60])
    return {
        "code": re.sub(r"\s+", " ", match.group("code")).strip(),
        "title": match.group("title").strip(),
        "units": units_match.group(1) if units_match else None,
    }


def _course_from_label(label: str, units: str | None = None) -> dict[str, Any] | None:
    cleaned = re.sub(r"\s+", " ", label).strip()
    match = _COURSE_TEXT_RE.match(cleaned)
    if not match:
        return None
    if units is None:
        units_match = _UNITS_AFTER_RE.search(cleaned)
        units = units_match.group(1) if units_match else None
    return {
        "code": re.sub(r"\s+", " ", match.group("code")).strip(),
        "title": match.group("title").strip(),
        "units": units,
    }


def parse_program(html: str) -> dict[str, Any]:
    """Parse a catalogue ``preview_program.php`` page into structured data."""
    title = None
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
    if h1:
        title = _tags_to_text(h1.group("text") if "text" in h1.groupdict() else h1.group(1))

    if not title:
        fb = _FB_TITLE_RE.search(html)
        if fb:
            title = fb.group(1).strip()
    if not title:
        for match in _H_RE.finditer(html):
            heading = _tags_to_text(match.group("text"))
            if heading and not heading.lower().startswith("total:"):
                title = heading
                break

    # Scope to the region after the program title to avoid nav/switcher noise.
    content = html
    if h1:
        content = html[h1.end():]

    events: list[tuple[int, str, Any]] = []
    for match in _H_RE.finditer(content):
        heading = _tags_to_text(match.group("text"))
        if heading:
            events.append((match.start(), "heading", (int(match.group("lvl")), heading)))
    for match in _COURSE_ANCHOR_RE.finditer(content):
        course = _course_from_anchor(
            match.group("text"), content[match.end():]
        )
        if course:
            events.append((match.start(), "course", course))
    anchor_codes = {
        payload["code"]
        for _pos, kind, payload in events
        if kind == "course"
    }
    for match in _ARIA_COURSE_RE.finditer(content):
        course = _course_from_label(match.group(1).strip())
        if course and course["code"] not in anchor_codes:
            events.append((match.start(), "course", course))
            anchor_codes.add(course["code"])
    for match in _AJAX_COURSE_LINK_RE.finditer(content):
        window = content[max(0, match.start() - 120): match.start()].lower()
        if "preview_course" in window:
            continue
        course = _course_from_label(match.group(1), match.group(2))
        if course and course["code"] not in anchor_codes:
            events.append((match.start(), "course", course))
            anchor_codes.add(course["code"])
    for match in _BLOCK_TEXT_RE.finditer(content):
        if "preview_course" in match.group("text").lower():
            continue
        note = _tags_to_text(match.group("text"))
        if len(note) >= 12 and not note.lower().startswith("units:"):
            events.append((match.start(), "note", note))

    events.sort(key=lambda item: item[0])

    requirements: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    flat_courses: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    def start_block(level: int, heading: str) -> dict[str, Any]:
        block = {"heading": heading, "level": level, "courses": [], "notes": []}
        requirements.append(block)
        return block

    for _pos, kind, payload in events:
        if kind == "heading":
            level, heading = payload
            current = start_block(level, heading)
        elif kind == "course":
            if current is None:
                current = start_block(2, "Requirements")
            current["courses"].append(payload)
            if payload["code"] not in seen_codes:
                seen_codes.add(payload["code"])
                flat_courses.append(payload)
        elif kind == "note":
            if current is not None:
                current["notes"].append(payload)

    total = None
    total_match = re.search(
        r"Total:\s*(\d+)\s*units", _tags_to_text(content), re.IGNORECASE
    )
    if total_match:
        total = int(total_match.group(1))

    return {
        "title": title,
        "total_units": total,
        "requirements": requirements,
        "courses": flat_courses,
        "course_codes": sorted(seen_codes),
    }


# ---------------------------------------------------------------- client


class CatalogueClient:
    """Local program indexes plus links to the official catalogue pages."""

    def __init__(
        self,
        base_url: str = BASE_URL,
        data_dir: Path | str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.data_dir = Path(data_dir) if data_dir else None
        self._index_cache: dict[int, dict[str, Any]] = {}

    # --- URL builders (also used for the "open in browser" fallback) --------

    def program_url(self, catoid: int, poid: int) -> str:
        return f"{self.base_url}/preview_program.php?catoid={catoid}&poid={poid}"

    def programs_list_url(self, catoid: int) -> str:
        source_navoid = PROGRAMS_LIST_NAVOID
        try:
            payload = self.load_program_index(catoid)
        except CatalogueError:
            payload = None
        try:
            imported_navoid = int((payload or {}).get("source_navoid"))
        except (TypeError, ValueError, OverflowError):
            imported_navoid = 0
        if imported_navoid > 0:
            source_navoid = imported_navoid
        return (
            f"{self.base_url}/content.php?catoid={catoid}"
            f"&navoid={source_navoid}"
        )

    def search_url(self, catoid: int, keyword: str) -> str:
        from urllib.parse import quote_plus

        return (
            f"{self.base_url}/search_advanced.php?cur_cat_oid={catoid}"
            f"&search_database=Search&filter%5Bkeyword%5D={quote_plus(keyword)}"
            f"&filter%5B3%5D=1&filter%5B31%5D=1&filter%5B1%5D=1&location=3"
        )

    def _index_path(self, catoid: int) -> Path | None:
        name = f"catalogue_program_index_{catoid}.json"
        if self.data_dir is not None:
            override = self.data_dir / name
            if override.is_file():
                return override
        bundled = BUNDLED_DATA_DIR / name
        return bundled if bundled.is_file() else None

    def load_program_index(self, catoid: int) -> dict[str, Any] | None:
        """Return the shipped or data-dir program index for a catalogue year."""
        if catoid in self._index_cache:
            return self._index_cache[catoid]
        path = self._index_path(catoid)
        if path is None:
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CatalogueError(f"Could not read program index: {exc}") from exc
        if not isinstance(payload, dict) or not payload.get("programs"):
            return None
        self._index_cache[catoid] = payload
        return payload

    def resolve_program(
        self,
        catoid: int,
        keyword: str,
        *,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """Match a major/minor keyword against the local program index."""
        payload = self.load_program_index(catoid)
        if not payload:
            return []
        return rank_program_matches(
            payload.get("programs", []), keyword, kind=kind
        )

    def has_program_index(self, catoid: int) -> bool:
        return self.load_program_index(catoid) is not None

    def save_program_index_from_html(
        self,
        html: str,
        *,
        catoid: int,
        label: str,
        source_navoid: int = PROGRAMS_LIST_NAVOID,
    ) -> dict[str, Any]:
        """Parse and atomically persist a saved programs-list page.

        This is deliberately an offline import path: callers provide the HTML
        and a writable ``data_dir``. Links for other catalogue years (which can
        appear in page navigation) are excluded from the requested index.
        """
        if self.data_dir is None:
            raise CatalogueError(
                "A writable data directory is required to save a program index."
            )
        if not isinstance(catoid, int) or isinstance(catoid, bool) or catoid <= 0:
            raise CatalogueError("Catalogue ID must be a positive integer.")
        label = label.strip()
        if not label:
            raise CatalogueError("Catalogue label must not be empty.")
        if (
            not isinstance(source_navoid, int)
            or isinstance(source_navoid, bool)
            or source_navoid <= 0
        ):
            raise CatalogueError("Source navigation ID must be a positive integer.")

        parsed_programs = parse_program_index(html)
        programs = [p for p in parsed_programs if p.get("catoid") == catoid]
        if not programs:
            found = sorted({p.get("catoid") for p in parsed_programs})
            suffix = f" Found catalogue IDs: {found}." if found else ""
            raise CatalogueError(
                f"No program links for catalogue ID {catoid} were found in the "
                f"saved HTML.{suffix}"
            )

        payload = {
            "catoid": catoid,
            "label": label,
            "source_navoid": source_navoid,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "count": len(programs),
            "programs": programs,
        }

        destination = self.data_dir / f"catalogue_program_index_{catoid}.json"
        temporary: Path | None = None
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            file_descriptor, temporary_name = tempfile.mkstemp(
                dir=self.data_dir,
                prefix=f".{destination.name}.",
                suffix=".tmp",
            )
            temporary = Path(temporary_name)
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o644)
            os.replace(temporary, destination)
            temporary = None
        except OSError as exc:
            raise CatalogueError(f"Could not save program index: {exc}") from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

        self._index_cache[catoid] = payload
        return payload
