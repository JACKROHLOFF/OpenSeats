"""Private Rate My Professors GraphQL lookups with local caching.

This module is for on-demand, authenticated OpenSeats use only. Results are
cached in SQLite (default 14 days) so the same professor is not re-fetched on
every page load. Live requests are rate-limited with a short randomized delay.

It does not expose a public API, republish RMP data, or contact RMP from
WebReg. Callers must already be signed in to OpenSeats.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

RMP_GRAPHQL_URL = "https://www.ratemyprofessors.com/graphql"
# USC's school node id (School-1381) base64-encoded the way RMP's UI sends it.
USC_SCHOOL_ID = "U2Nob29sLTEzODE="
USC_SCHOOL_LEGACY_ID = 1381
# RMP's public web client uses this Basic token (REACT_APP_GRAPHQL_AUTH).
RMP_AUTH_HEADER = "Basic dGVzdDp0ZXN0"
DEFAULT_CACHE_DAYS = 14
MIN_REQUEST_GAP_SECONDS = 1.0
MAX_REQUEST_GAP_SECONDS = 3.0
REQUEST_TIMEOUT_SECONDS = 12
# Remember "no such professor" for a day. Without this, pages asked again on
# every view and waited up to 2.3 s for the same answer (Nov 2026 audit).
NO_MATCH_CACHE_SECONDS = 24 * 3600
NO_MATCH_CACHE_ENTRIES = 512

_TEACHER_SEARCH_QUERY = """
query TeacherSearchQuery($query: TeacherSearchQuery!) {
  newSearch {
    teachers(query: $query, first: 8) {
      edges {
        node {
          id
          legacyId
          firstName
          lastName
          avgRating
          numRatings
          avgDifficulty
          wouldTakeAgainPercent
          department
          school {
            name
            id
          }
        }
      }
    }
  }
}
""".strip()


class RmpCacheStore(Protocol):
    def get_rmp_cache(self, cache_key: str) -> dict[str, Any] | None: ...

    def put_rmp_cache(
        self,
        *,
        cache_key: str,
        query_name: str,
        school_id: str,
        payload_json: str,
        fetched_at: str,
        expires_at: str,
    ) -> None: ...


@dataclass(frozen=True)
class ProfessorRating:
    """Minimal agent-friendly RMP payload."""

    name: str
    department: str | None
    overall_rating: float | None
    difficulty_rating: float | None
    would_take_again_pct: float | None
    total_ratings: int
    profile_url: str
    school: str
    legacy_id: int
    cached: bool
    fetched_at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "professor": {
                "name": self.name,
                "department": self.department,
                "overall_rating": self.overall_rating,
                "difficulty_rating": self.difficulty_rating,
                "would_take_again_pct": self.would_take_again_pct,
                "total_ratings": self.total_ratings,
                "profile_url": self.profile_url,
                "school": self.school,
                "legacy_id": self.legacy_id,
            },
            "cached": self.cached,
            "fetched_at": self.fetched_at,
        }


class RmpLookupError(Exception):
    """User-facing lookup failure (network, empty result, schema change)."""


class RmpClient:
    """Thread-safe Rate My Professors client with SQLite-backed caching."""

    def __init__(
        self,
        storage: RmpCacheStore,
        *,
        session: requests.Session | None = None,
        cache_days: int = DEFAULT_CACHE_DAYS,
        school_id: str = USC_SCHOOL_ID,
    ) -> None:
        self._storage = storage
        self._session = session or requests.Session()
        self._cache_days = max(1, int(cache_days))
        self._school_id = school_id
        self._lock = threading.Lock()
        self._last_request_at = 0.0
        self._no_match: dict[str, float] = {}

    def lookup_professor(
        self,
        professor_name: str,
        *,
        force_refresh: bool = False,
    ) -> ProfessorRating:
        """Return the best USC match for ``professor_name``.

        Uses the local cache when fresh unless ``force_refresh`` is set.
        """
        cleaned = " ".join((professor_name or "").split())
        if len(cleaned) < 2 or len(cleaned) > 120:
            raise RmpLookupError("Enter an instructor name between 2 and 120 characters.")

        cache_key = self._cache_key(cleaned, self._school_id)
        if not force_refresh:
            cached = self._read_cache(cache_key)
            if cached is not None:
                return cached
            missed_at = self._no_match.get(cache_key)
            if (
                missed_at is not None
                and time.monotonic() - missed_at < NO_MATCH_CACHE_SECONDS
            ):
                raise self._no_match_error(cleaned)

        payload = self._fetch_teachers(cleaned)
        rating = self._pick_best_match(cleaned, payload, cached=False)
        if rating is None:
            if len(self._no_match) >= NO_MATCH_CACHE_ENTRIES:
                self._no_match.clear()
            self._no_match[cache_key] = time.monotonic()
            raise self._no_match_error(cleaned)
        self._no_match.pop(cache_key, None)
        self._write_cache(cache_key, cleaned, rating)
        return rating

    @staticmethod
    def _no_match_error(name: str) -> RmpLookupError:
        return RmpLookupError(
            f"No Rate My Professors profile matched “{name}” at USC."
        )

    def cached_professor(self, professor_name: str) -> ProfessorRating | None:
        """Return a fresh cached rating without any network traffic."""
        cleaned = " ".join((professor_name or "").split())
        if len(cleaned) < 2 or len(cleaned) > 120:
            return None
        return self._read_cache(self._cache_key(cleaned, self._school_id))

    def _cache_key(self, name: str, school_id: str) -> str:
        digest = hashlib.sha256(
            f"{school_id}\n{normalize_rmp_name(name)}".encode("utf-8")
        ).hexdigest()
        return f"rmp:v1:{digest}"

    def _read_cache(self, cache_key: str) -> ProfessorRating | None:
        row = self._storage.get_rmp_cache(cache_key)
        if row is None:
            return None
        try:
            data = json.loads(row["payload_json"])
            professor = data.get("professor") or {}
            return ProfessorRating(
                name=str(professor.get("name") or ""),
                department=professor.get("department"),
                overall_rating=_optional_float(professor.get("overall_rating")),
                difficulty_rating=_optional_float(
                    professor.get("difficulty_rating")
                ),
                would_take_again_pct=_optional_float(
                    professor.get("would_take_again_pct")
                ),
                total_ratings=int(professor.get("total_ratings") or 0),
                profile_url=str(professor.get("profile_url") or ""),
                school=str(professor.get("school") or "University of Southern California"),
                legacy_id=int(professor.get("legacy_id") or 0),
                cached=True,
                fetched_at=str(row.get("fetched_at") or data.get("fetched_at") or ""),
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning("Ignoring corrupt RMP cache row %s", cache_key)
            return None

    def _write_cache(
        self, cache_key: str, query_name: str, rating: ProfessorRating
    ) -> None:
        now = datetime.now(timezone.utc)
        expires = now + timedelta(days=self._cache_days)
        payload = rating.to_json()
        payload["fetched_at"] = now.isoformat()
        self._storage.put_rmp_cache(
            cache_key=cache_key,
            query_name=query_name,
            school_id=self._school_id,
            payload_json=json.dumps(payload, separators=(",", ":")),
            fetched_at=now.isoformat(),
            expires_at=expires.isoformat(),
        )

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            gap = random.uniform(MIN_REQUEST_GAP_SECONDS, MAX_REQUEST_GAP_SECONDS)
            wait = (self._last_request_at + gap) - now
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()

    def _fetch_teachers(self, name: str) -> dict[str, Any]:
        self._throttle()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": RMP_AUTH_HEADER,
            "Origin": "https://www.ratemyprofessors.com",
            "Referer": (
                "https://www.ratemyprofessors.com/search/professors/"
                f"{USC_SCHOOL_LEGACY_ID}?q={quote(name)}"
            ),
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
        }
        body = {
            "query": _TEACHER_SEARCH_QUERY,
            "variables": {
                "query": {
                    "text": name,
                    "schoolID": self._school_id,
                    "fallback": True,
                }
            },
        }
        try:
            response = self._session.post(
                RMP_GRAPHQL_URL,
                headers=headers,
                json=body,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise RmpLookupError(
                "Could not reach Rate My Professors. Try again shortly."
            ) from exc
        if response.status_code == 429:
            raise RmpLookupError(
                "Rate My Professors asked OpenSeats to slow down. "
                "Wait a minute and try again."
            )
        if response.status_code >= 400:
            raise RmpLookupError(
                f"Rate My Professors returned HTTP {response.status_code}."
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RmpLookupError(
                "Rate My Professors returned a non-JSON response."
            ) from exc
        if not isinstance(payload, dict):
            raise RmpLookupError("Rate My Professors returned an unexpected payload.")
        if payload.get("errors"):
            raise RmpLookupError(
                "Rate My Professors could not complete this search."
            )
        return payload

    def _pick_best_match(
        self,
        query_name: str,
        payload: dict[str, Any],
        *,
        cached: bool,
    ) -> ProfessorRating | None:
        edges = (
            ((payload.get("data") or {}).get("newSearch") or {})
            .get("teachers", {})
            .get("edges")
            or []
        )
        candidates: list[tuple[int, ProfessorRating]] = []
        query_key = normalize_rmp_name(query_name)
        now = datetime.now(timezone.utc).isoformat()
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            node = edge.get("node")
            if not isinstance(node, dict):
                continue
            first = str(node.get("firstName") or "").strip()
            last = str(node.get("lastName") or "").strip()
            full = " ".join(part for part in (first, last) if part)
            if not full:
                continue
            legacy_id = node.get("legacyId")
            try:
                legacy_int = int(legacy_id)
            except (TypeError, ValueError):
                continue
            if legacy_int <= 0:
                continue
            total = int(node.get("numRatings") or 0)
            school = ((node.get("school") or {}).get("name") or "University of Southern California")
            rating = ProfessorRating(
                name=full,
                department=(str(node["department"]).strip() if node.get("department") else None),
                overall_rating=_optional_float(node.get("avgRating")),
                difficulty_rating=_optional_float(node.get("avgDifficulty")),
                would_take_again_pct=_optional_float(node.get("wouldTakeAgainPercent")),
                total_ratings=max(0, total),
                profile_url=f"https://www.ratemyprofessors.com/professor/{legacy_int}",
                school=str(school),
                legacy_id=legacy_int,
                cached=cached,
                fetched_at=now,
            )
            score = _name_match_score(query_key, normalize_rmp_name(full))
            # Prefer exact-ish name matches, then more ratings.
            candidates.append((score * 1_000_000 + total, rating))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score = candidates[0][0] // 1_000_000
        if best_score < 2:
            # Require at least a last-name-level match before accepting a hit.
            return None
        return candidates[0][1]


def normalize_rmp_name(value: str) -> str:
    """Normalize an instructor name for cache keys and fuzzy matching."""
    cleaned = (
        value.casefold()
        .replace(".", " ")
        .replace(",", " ")
    )
    for title in ("doctor", "dr", "professor", "prof"):
        cleaned = cleaned.replace(f"{title} ", " ")
    return " ".join(cleaned.split())


def _name_match_score(query: str, candidate: str) -> int:
    if not query or not candidate:
        return 0
    if query == candidate:
        return 5
    q_parts = query.split()
    c_parts = candidate.split()
    if not q_parts or not c_parts:
        return 0
    if q_parts[-1] == c_parts[-1] and (
        q_parts[0] == c_parts[0] or q_parts[0][0] == c_parts[0][0]
    ):
        return 4
    if q_parts[-1] == c_parts[-1]:
        return 3
    if query in candidate or candidate in query:
        return 2
    return 0


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number
