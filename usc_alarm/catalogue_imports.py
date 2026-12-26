"""Bounded, offline USC catalogue imports for Root and My plan Review.

The web workflow deliberately accepts one browser-saved HTML page at a time.
It never fetches the supplied USC URL and never retains the uploaded HTML.
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import BinaryIO, Literal
from urllib.parse import parse_qs, urlsplit

# Shared by Root and the planner Review import form.
catalogue_import_lock = threading.Lock()

from scripts import import_course_catalogue as course_import
from scripts import import_program_catalogue as program_import

from usc_alarm import catalogue as catalogue_mod
from usc_alarm.catalogue import CatalogueClient, CatalogueError
from usc_alarm.catalogue_identity import saved_page_links
from usc_alarm.storage import Storage


PageKind = Literal["program_index", "program", "course"]

MAX_WEB_HTML_BYTES = 8 * 1024 * 1024
# Multipart boundaries and the two short text fields need a little headroom.
MAX_WEB_REQUEST_BYTES = MAX_WEB_HTML_BYTES + 256 * 1024
MAX_SOURCE_URL_CHARS = 1_000
MAX_CATALOGUE_ID = 2_147_483_647
# USC's complete Programs A–Z page currently contains well over 1,000 rows.
# This conservative floor rejects detail pages and most truncated saves before
# they can become a first-time index.
MIN_PROGRAM_INDEX_ROWS = 900
MAX_PROGRAM_INDEX_ROWS = 10_000
MAX_PROGRAM_REQUIREMENT_GROUPS = 10_000
MAX_PROGRAM_COURSE_REFERENCES = 25_000
MAX_PROGRAM_JSON_BYTES = 8 * 1024 * 1024
_YEAR_RE = re.compile(r"^(?P<start>20\d{2})\s*[-\u2013\u2014]\s*(?P<end>20\d{2})$")
_POSITIVE_ID_RE = re.compile(r"[1-9]\d*")


class CatalogueImportError(ValueError):
    """A Root catalogue upload was invalid or could not be imported."""


@dataclass(frozen=True)
class SourceIdentity:
    kind: PageKind
    catoid: int
    source_url: str
    navoid: int | None = None
    poid: int | None = None
    coid: int | None = None


@dataclass(frozen=True)
class ImportOutcome:
    kind: PageKind
    heading: str
    message: str
    event_message: str
    category: str = "success"
    changed: bool = True


def _bounded_positive_id(raw: str | None, *, field: str) -> int:
    value = str(raw or "")
    if _POSITIVE_ID_RE.fullmatch(value) is None:
        raise CatalogueImportError(
            f"The USC URL does not contain one valid {field}."
        )
    parsed = int(value)
    if parsed > MAX_CATALOGUE_ID:
        raise CatalogueImportError(f"The USC URL contains an invalid {field}.")
    return parsed


# USC navigation leftovers that appear on real catalogue links (for example
# when opening a program from Programs A–Z). They do not change the page
# identity and are stripped from the canonical URL we store.
_ALLOWED_EXTRA_QUERY_PARAMS = frozenset({"returnto"})


def _require_catalogue_ids(
    query: dict[str, list[str]],
    required: set[str],
    *,
    page_label: str,
) -> None:
    keys = set(query)
    if not required.issubset(keys):
        raise CatalogueImportError(
            f"Paste the exact USC {page_label} URL from the address bar."
        )
    extras = keys - required
    if extras - _ALLOWED_EXTRA_QUERY_PARAMS:
        unexpected = ", ".join(sorted(extras - _ALLOWED_EXTRA_QUERY_PARAMS))
        raise CatalogueImportError(
            f"Paste the exact USC {page_label} URL without extra parameters "
            f"({unexpected})."
        )
    for key in required:
        if len(query.get(key, [])) != 1:
            raise CatalogueImportError(
                f"The USC {page_label} URL has duplicate IDs."
            )


def _canonical_catalogue_url(path: str, **ids: int) -> str:
    query = "&".join(f"{key}={ids[key]}" for key in sorted(ids))
    return f"https://catalogue.usc.edu{path}?{query}"


def classify_source_url(source_url: str) -> SourceIdentity:
    """Identify one exact, canonical USC catalogue page without fetching it."""

    normalized = str(source_url or "").strip()
    if not normalized or len(normalized) > MAX_SOURCE_URL_CHARS:
        raise CatalogueImportError(
            "Paste the full catalogue.usc.edu URL from the page you saved."
        )
    try:
        parsed = urlsplit(normalized)
        query = parse_qs(parsed.query, keep_blank_values=True)
        port = parsed.port
    except ValueError as exc:
        raise CatalogueImportError("That USC URL is not valid.") from exc

    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != "catalogue.usc.edu"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or parsed.fragment
    ):
        raise CatalogueImportError(
            "Use the original HTTPS catalogue.usc.edu URL from the saved tab."
        )

    path = parsed.path.lower()
    if path == "/content.php":
        _require_catalogue_ids(query, {"catoid", "navoid"}, page_label="Programs page")
        catoid = _bounded_positive_id(
            query.get("catoid", [None])[0], field="catalogue ID"
        )
        navoid = _bounded_positive_id(
            query.get("navoid", [None])[0], field="Programs page ID"
        )
        return SourceIdentity(
            "program_index",
            catoid,
            _canonical_catalogue_url("/content.php", catoid=catoid, navoid=navoid),
            navoid=navoid,
        )

    if path == "/preview_program.php":
        _require_catalogue_ids(query, {"catoid", "poid"}, page_label="program")
        catoid = _bounded_positive_id(query["catoid"][0], field="catalogue ID")
        poid = _bounded_positive_id(query["poid"][0], field="program ID")
        return SourceIdentity(
            "program",
            catoid,
            _canonical_catalogue_url(
                "/preview_program.php", catoid=catoid, poid=poid
            ),
            poid=poid,
        )

    if path in {"/preview_course.php", "/preview_course_nopop.php"}:
        _require_catalogue_ids(query, {"catoid", "coid"}, page_label="course")
        catoid = _bounded_positive_id(query["catoid"][0], field="catalogue ID")
        coid = _bounded_positive_id(query["coid"][0], field="course ID")
        return SourceIdentity(
            "course",
            catoid,
            _canonical_catalogue_url(path, catoid=catoid, coid=coid),
            coid=coid,
        )

    raise CatalogueImportError(
        "Use a USC Programs list, program requirements, or course page URL."
    )


def _saved_page_matches_identity(html: str, identity: SourceIdentity) -> bool:
    """Bind the pasted USC URL to a self-link inside the uploaded page."""

    for path, query in saved_page_links(html):
        if query.get("catoid") != [str(identity.catoid)]:
            continue
        is_self_action = "print" in query or query.get("add") == ["1"]
        if identity.kind == "program_index":
            if (
                path == "/content.php"
                and query.get("navoid") == [str(identity.navoid)]
                and is_self_action
            ):
                return True
        elif identity.kind == "program":
            if (
                path in {"/preview_program.php", "/portfolio_nopop.php"}
                and query.get("poid") == [str(identity.poid)]
                and is_self_action
            ):
                return True
        elif (
            path
            in {
                "/preview_course.php",
                "/preview_course_nopop.php",
                "/portfolio_nopop.php",
            }
            and query.get("coid") == [str(identity.coid)]
            and is_self_action
        ):
            return True
    return False


def _normalized_title(value: object) -> str:
    normalized = re.sub(r"\s+", " ", unescape(str(value or ""))).strip()
    return normalized.rstrip("*").casefold()


def normalize_catalogue_label(raw: str) -> str:
    """Return a canonical academic-year label such as ``2026-2027``."""

    match = _YEAR_RE.fullmatch(str(raw or "").strip())
    if match is None:
        raise CatalogueImportError(
            "Choose the catalogue year printed on the saved USC page."
        )
    start = int(match.group("start"))
    end = int(match.group("end"))
    if end != start + 1:
        raise CatalogueImportError("Catalogue years must span one academic year.")
    return f"{start}-{end}"


def catalogue_year_choices(storage: Storage, data_dir: Path) -> list[dict]:
    """Collect known year/ID pairs without making a network request."""

    choices: dict[int, dict] = {}

    def add(raw: dict, *, priority: int, program_count: int | None = None) -> None:
        try:
            catoid = int(raw.get("catoid"))
            label = normalize_catalogue_label(str(raw.get("label") or ""))
        except (CatalogueImportError, TypeError, ValueError):
            return
        if not 0 < catoid <= MAX_CATALOGUE_ID:
            return
        existing = choices.get(catoid)
        row = {
            "catoid": catoid,
            "label": label,
            "current": bool(raw.get("current")),
            "archived": bool(raw.get("archived")),
            "program_count": program_count,
            "priority": priority,
        }
        if existing is None or priority >= int(existing.get("priority", 0)):
            if program_count is None and existing is not None:
                row["program_count"] = existing.get("program_count")
            choices[catoid] = row
        elif program_count is not None:
            existing["program_count"] = program_count

    add(catalogue_mod.FALLBACK_CATALOGUE, priority=10)

    for directory, priority in (
        (catalogue_mod.BUNDLED_DATA_DIR, 20),
        (Path(data_dir), 30),
    ):
        try:
            paths = sorted(directory.glob("catalogue_program_index_*.json"))[:128]
        except OSError:
            paths = []
        for path in paths:
            try:
                if path.stat().st_size > MAX_PROGRAM_JSON_BYTES:
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
                programs = payload.get("programs") or []
                count = len(programs) if isinstance(programs, list) else None
                add(payload, priority=priority, program_count=count)
            except (OSError, ValueError, TypeError):
                continue

    meta = storage.get_catalogue_meta() or {}
    current_catoid = meta.get("current_catoid")
    for raw in meta.get("catalogues") or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        row["current"] = str(row.get("catoid")) == str(current_catoid)
        add(row, priority=40)

    rows = list(choices.values())
    rows.sort(
        key=lambda row: (
            int(str(row["label"]).split("-", 1)[0]),
            int(row["catoid"]),
        ),
        reverse=True,
    )
    for row in rows:
        row.pop("priority", None)
    return rows


def register_catalogue_year(
    storage: Storage, *, catoid: int, catalogue_label: str
) -> None:
    """Remember an offline-imported year.

    CoursePilot never asks catalogue.usc.edu which year is current, so the
    newest year imported becomes current; importing an older year (for a
    student on an earlier catalogue) leaves the current one alone.
    """

    label = normalize_catalogue_label(catalogue_label)
    meta = storage.get_catalogue_meta() or {}
    rows = [
        dict(row)
        for row in (meta.get("catalogues") or [])
        if isinstance(row, dict)
    ]
    replaced = False
    for row in rows:
        if str(row.get("catoid")) == str(catoid):
            row["catoid"] = catoid
            row["label"] = label
            replaced = True
            break
    if not replaced:
        rows.append(
            {
                "catoid": catoid,
                "label": label,
                "archived": False,
                "current": False,
                "offline_imported": True,
            }
        )

    current_catoid = meta.get("current_catoid")
    current_label = meta.get("current_label")
    if not current_catoid or not current_label:
        fallback = catalogue_mod.FALLBACK_CATALOGUE
        current_catoid = fallback["catoid"]
        current_label = fallback["label"]
        if not any(str(row.get("catoid")) == str(current_catoid) for row in rows):
            rows.append(dict(fallback))
    if _year_start(label) > _year_start(str(current_label)) and int(catoid) > int(
        current_catoid
    ):
        current_catoid, current_label = int(catoid), label
    for row in rows:
        row["current"] = str(row.get("catoid")) == str(current_catoid)

    storage.save_catalogue_meta(
        current_catoid=int(current_catoid),
        current_label=str(current_label),
        catalogues=rows,
        checked_at=str(meta.get("checked_at") or "1970-01-01T00:00:00+00:00"),
    )


def _year_start(label: str) -> int:
    try:
        return int(str(label).split("-", 1)[0])
    except (TypeError, ValueError):
        return 0


def save_temporary_html(stream: BinaryIO, data_dir: Path) -> Path:
    """Copy one bounded upload to a mode-0600 generated file."""

    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=".usc-catalogue-upload-", suffix=".html", dir=data_dir
    )
    path = Path(name)
    written = 0
    try:
        with os.fdopen(descriptor, "wb") as output:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_WEB_HTML_BYTES:
                    raise CatalogueImportError(
                        "This file is too large. Save it as ‘Webpage, HTML only’ "
                        "and try again."
                    )
                output.write(chunk)
        if written == 0:
            raise CatalogueImportError("The selected HTML file is empty.")
        path.chmod(0o600)
        return path
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _decode_html(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("windows-1252")
        except UnicodeDecodeError as exc:
            raise CatalogueImportError(
                "CoursePilot could not read this saved HTML file."
            ) from exc


def _require_complete_document(html: str) -> None:
    """Reject browser saves truncated before the document's closing tags."""

    if (
        re.search(r"</body\s*>", html, re.IGNORECASE) is None
        or re.search(r"</html\s*>", html, re.IGNORECASE) is None
    ):
        raise CatalogueImportError(
            "This saved page looks incomplete. Save the full USC page as "
            "‘Webpage, HTML Only’ and try again."
        )


def _program_index_outcome(
    path: Path,
    *,
    identity: SourceIdentity,
    catalogue_label: str,
    catalogue_client: CatalogueClient,
) -> ImportOutcome:
    raw = path.read_bytes()
    html = _decode_html(raw)
    parsed = [
        row
        for row in catalogue_mod.parse_program_index(html)
        if row.get("catoid") == identity.catoid
    ]
    if not _saved_page_matches_identity(html, identity):
        raise CatalogueImportError(
            "This file does not match the USC Programs A–Z URL you pasted. "
            "Save the full page from that same browser tab and try again."
        )
    if len(parsed) < MIN_PROGRAM_INDEX_ROWS:
        raise CatalogueImportError(
            "This saved Programs A–Z page looks incomplete. Save the full page "
            "as ‘Webpage, HTML Only’ and try again."
        )
    if len(parsed) > MAX_PROGRAM_INDEX_ROWS:
        raise CatalogueImportError("The saved Programs page contains too many rows.")

    existing = catalogue_client.load_program_index(identity.catoid)
    existing_programs = list((existing or {}).get("programs") or [])
    if existing_programs and len(parsed) < len(existing_programs):
        raise CatalogueImportError(
            "This file contains fewer programs than the saved list, so "
            "CoursePilot left the current list unchanged. Save the full Programs "
            "A–Z page and try again."
        )
    if (
        existing
        and existing.get("label") == catalogue_label
        and existing.get("source_navoid") == identity.navoid
        and existing.get("programs") == parsed
    ):
        count = len(parsed)
        return ImportOutcome(
            "program_index",
            "Programs list already up to date",
            f"All {count} programs are already searchable for {catalogue_label}.",
            f"USC Programs list already current for {catalogue_label} "
            f"(catoid {identity.catoid}, {count} programs).",
            changed=False,
        )

    was_loaded = existing is not None
    payload = catalogue_client.save_program_index_from_html(
        html,
        catoid=identity.catoid,
        label=catalogue_label,
        source_navoid=int(identity.navoid or 0),
    )
    count = int(payload.get("count") or 0)
    return ImportOutcome(
        "program_index",
        "Programs list updated" if was_loaded else "Programs list imported",
        f"{count} programs are now searchable for {catalogue_label}.",
        f"USC Programs list {'updated' if was_loaded else 'imported'} for "
        f"{catalogue_label} (catoid {identity.catoid}, {count} programs).",
    )


def _program_outcome(
    path: Path,
    *,
    identity: SourceIdentity,
    storage: Storage,
    catalogue_client: CatalogueClient,
) -> ImportOutcome:
    assert identity.poid is not None
    html = _decode_html(path.read_bytes())
    if not _saved_page_matches_identity(html, identity):
        raise CatalogueImportError(
            "This saved file does not match the USC program URL you pasted. "
            "Save the full page from that same browser tab and try again."
        )
    prepared = program_import.prepare_program_import(
        path,
        catoid=identity.catoid,
        poid=identity.poid,
        source_url=identity.source_url,
    )
    index = catalogue_client.load_program_index(identity.catoid)
    index_programs = list((index or {}).get("programs") or [])
    indexed = next(
        (
            row
            for row in index_programs
            if row.get("poid") == identity.poid
        ),
        None,
    )
    if indexed is None:
        raise CatalogueImportError(
            "Import this catalogue year's Programs A–Z page first, then try "
            "this program page again."
        )
    if _normalized_title(indexed.get("title")) != _normalized_title(
        prepared.title
    ):
        raise CatalogueImportError(
            "The saved program title does not match the USC program URL. "
            "Return to that exact program tab, save it again, and retry."
        )
    requirements = list(prepared.data.get("requirements") or [])
    courses = list(prepared.data.get("courses") or [])
    if len(requirements) > MAX_PROGRAM_REQUIREMENT_GROUPS:
        raise CatalogueImportError(
            "The saved program page has too many requirement groups."
        )
    if len(courses) > MAX_PROGRAM_COURSE_REFERENCES:
        raise CatalogueImportError(
            "The saved program page has too many course references."
        )
    encoded = json.dumps(
        prepared.data, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) > MAX_PROGRAM_JSON_BYTES:
        raise CatalogueImportError(
            "The parsed program page is too large to store safely."
        )

    existing = storage.get_cached_program(identity.catoid, identity.poid)
    existing_data = (existing or {}).get("data") or {}
    if (
        existing_data.get("source_sha256") == prepared.source_hash
        and existing_data.get("source_url") == identity.source_url
        and existing_data == prepared.data
    ):
        return ImportOutcome(
            "program",
            "Program requirements already up to date",
            f"{prepared.title} already matches this saved USC page.",
            f"USC program requirements already current for {prepared.title} "
            f"(catoid {identity.catoid}, poid {identity.poid}).",
            changed=False,
        )

    was_loaded = existing is not None
    program_import.import_program_catalogue(
        storage=storage,
        prepared=prepared,
        stdout=io.StringIO(),
    )
    requirement_count = len(requirements)
    course_count = len(courses)
    return ImportOutcome(
        "program",
        (
            "Program requirements updated"
            if was_loaded
            else "Program requirements imported"
        ),
        f"{prepared.title}: {requirement_count} requirement "
        f"{'group' if requirement_count == 1 else 'groups'} and "
        f"{course_count} course "
        f"{'reference' if course_count == 1 else 'references'}.",
        f"USC program requirements {'updated' if was_loaded else 'imported'} "
        f"for {prepared.title} "
        f"(catoid {identity.catoid}, poid {identity.poid}).",
    )


def _course_outcome(
    path: Path,
    *,
    identity: SourceIdentity,
    catalogue_label: str,
    storage: Storage,
) -> ImportOutcome:
    html = _decode_html(path.read_bytes())
    if not _saved_page_matches_identity(html, identity):
        raise CatalogueImportError(
            "This saved file does not match the USC course URL you pasted. "
            "Save the full page from that same browser tab and try again."
        )
    prepared = course_import.prepare_course_imports(
        [path],
        catoid=identity.catoid,
        catalogue_label=catalogue_label,
        source_url=identity.source_url,
    )
    item = prepared[0]
    course_code = str(item.record["course_code"])
    existing = storage.get_course_catalog_records(identity.catoid, [course_code])
    existing_record = existing[0] if existing else None
    comparable_fields = (
        "title",
        "units",
        "raw_prerequisite_text",
        "prerequisites",
        "verified",
        "needs_review",
        "issue",
        "terms_offered",
    )
    if (
        existing_record
        and existing_record.get("source_hash") == item.source_hash
        and existing_record.get("source_url") == identity.source_url
        and existing_record.get("catalogue_label") == catalogue_label
        and all(
            existing_record.get(field) == item.record.get(field)
            for field in comparable_fields
        )
    ):
        return ImportOutcome(
            "course",
            "Prerequisite record already up to date",
            f"{course_code} already matches this saved USC page.",
            f"USC course page already current for {course_code} "
            f"(catoid {identity.catoid}).",
            changed=False,
        )

    was_loaded = existing_record is not None
    summary = course_import.import_course_catalogue(
        storage=storage,
        prepared=prepared,
        catoid=identity.catoid,
        catalogue_label=catalogue_label,
        stdout=io.StringIO(),
    )
    if summary.needs_review:
        return ImportOutcome(
            "course",
            "Updated, review needed" if was_loaded else "Imported, review needed",
            f"{course_code} was saved, but its wording could not be turned into "
            "one safe prerequisite rule. Nothing was guessed.",
            f"USC course page {'updated' if was_loaded else 'imported'} for "
            f"{course_code} (catoid "
            f"{identity.catoid}); manual review required.",
            category="warning",
        )

    prerequisites = list(item.record.get("prerequisites") or [])
    message = (
        f"The saved page lists no prerequisites for {course_code}."
        if not prerequisites
        else f"{course_code} now has a prerequisite record from {catalogue_label}."
    )
    return ImportOutcome(
        "course",
        "Prerequisite record updated" if was_loaded else "Prerequisite record imported",
        message,
        f"USC course page {'updated' if was_loaded else 'imported'} for "
        f"{course_code} (catoid {identity.catoid}).",
    )


def import_saved_page(
    path: Path,
    *,
    expected_kind: PageKind,
    source_url: str,
    catoid: int,
    catalogue_label: str,
    storage: Storage,
    catalogue_client: CatalogueClient,
) -> ImportOutcome:
    """Validate, parse, and store one temporary saved USC page."""

    label = normalize_catalogue_label(catalogue_label)
    identity = classify_source_url(source_url)
    _require_complete_document(_decode_html(path.read_bytes()))
    if identity.kind != expected_kind:
        labels = {
            "program_index": "Programs list",
            "program": "Program requirements",
            "course": "Course prerequisites",
        }
        raise CatalogueImportError(
            f"That URL is for {labels[identity.kind].lower()}, but "
            f"{labels[expected_kind].lower()} is selected."
        )
    if identity.catoid != catoid:
        raise CatalogueImportError(
            "The USC URL belongs to a different catalogue year than the one selected."
        )

    try:
        if expected_kind == "program_index":
            return _program_index_outcome(
                path,
                identity=identity,
                catalogue_label=label,
                catalogue_client=catalogue_client,
            )
        if expected_kind == "program":
            return _program_outcome(
                path,
                identity=identity,
                storage=storage,
                catalogue_client=catalogue_client,
            )
        return _course_outcome(
            path,
            identity=identity,
            catalogue_label=label,
            storage=storage,
        )
    except CatalogueImportError:
        raise
    except (
        CatalogueError,
        program_import.ImportInputError,
        course_import.ImportInputError,
    ) as exc:
        message = str(exc).replace(str(path), "the uploaded file")
        lowered = message.lower()
        if (
            "no identifiable program" in lowered
            or "no identifiable program requirements" in lowered
        ):
            message = (
                "No program requirements were found. Save the full USC page as "
                "HTML and try again."
            )
        elif (
            "no single identifiable course" in lowered
            or "course identity was not found" in lowered
        ):
            message = (
                "This does not look like one complete USC course page. Save the "
                "full page as HTML and try again."
            )
        elif "import limit" in lowered or "larger than" in lowered:
            message = (
                "This file is too large. Save it as ‘Webpage, HTML only’ and try again."
            )
        raise CatalogueImportError(message) from exc
