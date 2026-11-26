from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from fieldguide.ingest import build_index
from fieldguide.search import SearchError, search_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.index = root / "pages.jsonl"
        store = PackStore(root / "store")
        store.install_and_activate(FIXTURE)
        _, self.digest = build_index(store, "synthetic-pack", self.index)

    def test_citation_points_to_exact_page_and_verbatim_text(self) -> None:
        result = search_index(self.index, self.digest, "СТАБИЛЬНОСТЬ ссылок!", region="ZZ-TEST")
        self.assertEqual(result.status, "matches")
        citation, = result.citations
        self.assertEqual(citation.citation_id, "synthetic-pack@0.1.0:content/synthetic-card.md#p2")
        self.assertEqual(citation.source_uri, "urn:fieldguide:test:synthetic-card")
        self.assertEqual(citation.path, "content/synthetic-card.md")
        self.assertEqual(citation.page_ref, "p2")
        self.assertEqual(citation.page_label, "Тестовая страница 2")
        text = (FIXTURE / citation.path).read_text(encoding="utf-8")
        self.assertEqual(citation.text, text.split("<!-- fieldguide-page: p2 -->")[1].strip())

    def test_no_cross_page_partial_or_wrong_region_evidence(self) -> None:
        for query, region in (
            ("материал индекса", "ZZ-TEST"),
            ("стабильност", "ZZ-TEST"),
            ("стабильность", "ZZ-OTHER"),
        ):
            with self.subTest(query=query, region=region):
                result = search_index(self.index, self.digest, query, region=region)
                self.assertEqual(result.status, "insufficient_evidence")
                self.assertEqual(result.citations, ())

    def test_rank_and_limit_are_deterministic(self) -> None:
        result = search_index(self.index, self.digest, "проверки", region="ZZ-TEST")
        self.assertEqual([citation.page_ref for citation in result.citations], ["p1"])
        pages = [json.loads(line) for line in self.index.read_text().splitlines()]
        for page in pages:
            page["text"] = "синтетика"
        self.index.write_text("\n".join(json.dumps(page) for page in reversed(pages)))
        digest = hashlib.sha256(self.index.read_bytes()).hexdigest()
        ranked = search_index(self.index, digest, "синтетика", region="ZZ-TEST", limit=1)
        self.assertEqual([citation.page_ref for citation in ranked.citations], ["p1"])

    def test_corruption_is_refused_even_after_matching_page(self) -> None:
        valid = self.index.read_bytes()
        corrupted = valid + b"{bad\n"
        self.index.write_bytes(corrupted)
        with self.assertRaisesRegex(SearchError, "SHA-256 mismatch"):
            search_index(self.index, self.digest, "стабильность", region="ZZ-TEST")
        with self.assertRaisesRegex(SearchError, "could not read page index"):
            search_index(
                self.index, hashlib.sha256(corrupted).hexdigest(), "стабильность", region="ZZ-TEST",
            )

    def test_recomputed_digest_does_not_allow_inconsistent_citation_id(self) -> None:
        bad = self.index.read_bytes().replace(b"synthetic-card.md#p2", b"synthetic-card.md#p9")
        self.index.write_bytes(bad)
        with self.assertRaisesRegex(SearchError, "invalid or duplicate citation ID"):
            search_index(self.index, hashlib.sha256(bad).hexdigest(), "стабильность", region="ZZ-TEST")

    def test_invalid_query_options_fail(self) -> None:
        for query, region, limit in (("!!!", "ZZ-TEST", 5), ("материал", "ZZ", 5), ("материал", "ZZ-TEST", 11)):
            with self.subTest(query=query, region=region, limit=limit), self.assertRaises(SearchError):
                search_index(self.index, self.digest, query, region=region, limit=limit)
