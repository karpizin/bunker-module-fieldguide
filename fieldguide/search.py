"""Internal lexical retrieval over a digest-pinned test page index."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .ingest import page_metadata
from .packs import PAGE_RISKS, PackError, REGION_RE
from .store import PackStore

MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_QUERY_CHARS = 256
MAX_RESULTS = 10
WORD = re.compile(r"[^\W_]+")


class SearchError(ValueError):
    """The query or page index cannot be searched safely."""


@dataclass(frozen=True)
class Citation:
    citation_id: str
    source_title: str
    source_uri: str
    path: str
    page_ref: str
    page_label: str
    text: str


@dataclass(frozen=True)
class SearchResult:
    status: Literal["matches", "insufficient_evidence"]
    citations: tuple[Citation, ...] = ()


def _tokens(text: str) -> list[str]:
    return WORD.findall(unicodedata.normalize("NFKC", text).casefold())


def _pages(
    index: Path, expected_sha256: str, expected: dict[str, dict[str, Any]],
) -> Iterator[tuple[list[str], str, Citation]]:
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise SearchError("expected index SHA-256 must be a lowercase hex digest")
    try:
        with index.open("rb") as handle:
            data = handle.read(MAX_INDEX_BYTES + 1)
        if not 0 < len(data) <= MAX_INDEX_BYTES:
            raise SearchError("page index is empty or too large")
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise SearchError("page index SHA-256 mismatch")
        lines = data.decode("utf-8").split("\n")
        if lines[-1] == "":
            lines.pop()
        for line in lines:
            page = json.loads(line)
            if not isinstance(page, dict):
                raise SearchError("invalid page index record")
            identifier = page.get("citation_id")
            metadata = expected.pop(identifier, None) if isinstance(identifier, str) else None
            if metadata is None:
                raise SearchError("invalid or duplicate citation ID")
            if any(page.get(key) != value for key, value in metadata.items()):
                raise SearchError("index citation metadata does not match active pack")
            if not isinstance(page.get("text"), str) or not page["text"].strip():
                raise SearchError("invalid page index text")
            yield metadata["regions"], metadata["risk"], Citation(
                **{key: page[key] for key in Citation.__dataclass_fields__}
            )
        if expected:
            raise SearchError("page index is incomplete for active pack")
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SearchError("could not read page index") from exc


def search_index(
    store: PackStore, pack_id: str, index: Path, expected_sha256: str, query: str,
    *, region: str, risk: str | None = None, limit: int = 5,
) -> SearchResult:
    """Return page evidence, never a generated answer; the caller supplies the trusted digest."""
    if not isinstance(query, str) or not 0 < len(query) <= MAX_QUERY_CHARS:
        raise SearchError("query must contain 1 to 256 characters")
    if not isinstance(region, str) or not REGION_RE.fullmatch(region):
        raise SearchError("region must be a pack region code")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise SearchError("limit must be between 1 and 10")
    if risk is not None and risk not in PAGE_RISKS:
        raise SearchError("invalid requested risk class")
    terms = {word for word in _tokens(query) if len(word) >= 2}
    if not terms:
        raise SearchError("query must contain a searchable term")

    try:
        active = store.get_active(pack_id)
    except (PackError, OSError) as exc:
        raise SearchError("active pack could not be verified") from exc
    if active is None:
        raise SearchError("pack is not active")
    expected = {page["citation_id"]: page for page in page_metadata(active)}

    matches = []
    for regions, page_risk, citation in _pages(index, expected_sha256, expected):
        if risk != "reference" or page_risk != risk or region not in regions:
            continue
        words = _tokens(citation.text)
        if terms.issubset(words):
            # Prefer pages with a higher density of query terms; break ties by stable ID.
            score = sum(word in terms for word in words) / len(words)
            matches.append((-score, citation.citation_id, citation))
    if not matches:
        return SearchResult("insufficient_evidence")
    return SearchResult("matches", tuple(row[2] for row in sorted(matches)[:limit]))
