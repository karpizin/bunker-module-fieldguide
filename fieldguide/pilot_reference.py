"""Read-only search over a validated, explicitly enabled editorial snapshot."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path

from .ingest import extract_pages
from .packs import PILOT_SCOPE, REGION_RE, PackError, validate_pack
from .store import ActivePack

MAX_QUERY_CHARS = 256
MAX_RESULTS = 5
MAX_CARD_BYTES = 4096
MAX_SEARCH_TOPICS = 24
PILOT_PACK_IDS = frozenset(("moscow-oblast-pilot", "camp-basics-pilot"))
_WORD = re.compile(r"[^\W_]+")
_QUERY_FILLER = frozenset(("что", "такое", "где", "есть", "ли", "найти", "расскажи", "про", "об", "или"))


def _words(value: str) -> frozenset[str]:
    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return frozenset(token for token in _WORD.findall(normalized) if len(token) > 1)


@dataclass(frozen=True)
class ReferenceCard:
    citation_id: str
    page_ref: str
    title: str
    source_title: str
    source_uri: str
    edition: str
    body_markdown: str


@dataclass(frozen=True)
class PilotReference:
    pack_id: str
    pack_version: str
    regions: tuple[str, ...]
    cards: tuple[ReferenceCard, ...]

    @classmethod
    def load(cls, directory: Path) -> PilotReference:
        if not directory.is_absolute():
            raise PackError("pilot reference pack must be an absolute path")
        manifest = validate_pack(directory)
        if manifest["pack_scope"] != PILOT_SCOPE or manifest["pack_id"] not in PILOT_PACK_IDS:
            raise PackError("only a pinned editorial pilot is allowed")
        editions = {source["source_id"]: source["edition"] for source in manifest["sources"]}
        cards = []
        for page in extract_pages(ActivePack(manifest["pack_id"], manifest["version"], directory, manifest)):
            if page["risk"] != "reference":
                continue
            body = page["text"]
            if len(body.encode("utf-8")) > MAX_CARD_BYTES:
                raise PackError("pilot reference card exceeds the response limit")
            cards.append(ReferenceCard(
                citation_id=page["citation_id"], page_ref=page["page_ref"], title=page["page_label"],
                source_title=page["source_title"], source_uri=page["source_uri"],
                edition=editions[page["source_id"]], body_markdown=body,
            ))
        if not cards:
            raise PackError("pilot pack contains no reference cards")
        return cls(manifest["pack_id"], manifest["version"], tuple(manifest["regions"]), tuple(cards))

    def search(self, query: str, region: str, limit: int = MAX_RESULTS) -> dict:
        if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_CHARS:
            raise ValueError("query must contain 1 to 256 characters")
        if not isinstance(region, str) or not REGION_RE.fullmatch(region):
            raise ValueError("region must be a pack region code")
        if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
            raise ValueError("limit must be between 1 and 5")
        terms = _words(query) - _QUERY_FILLER
        if not terms:
            raise ValueError("query must contain searchable words")

        items: list[dict] = []
        status = "outside_pilot_region"
        if region in self.regions:
            candidates = [
                (-len(terms & _words(card.title)), card.citation_id, card)
                for card in self.cards if terms <= _words(card.title + " " + card.body_markdown)
            ]
            items = [asdict(row[2]) for row in sorted(candidates)[:limit]]
            status = "matches" if items else "insufficient_evidence"
        result = {
            "status": status, "region": region,
            "pack_id": self.pack_id, "pack_version": self.pack_version, "items": items,
        }
        if status == "insufficient_evidence" and len(self.cards) <= MAX_SEARCH_TOPICS:
            result["search_topics"] = list(dict.fromkeys(
                card.title for card in self.cards if 2 <= len(card.title) <= MAX_QUERY_CHARS
            ))
        return result
