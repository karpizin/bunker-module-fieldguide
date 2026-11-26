from __future__ import annotations

import hashlib
import json
import shutil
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
        self.root = Path(temporary.name)
        self.index = self.root / "pages.jsonl"
        self.store = PackStore(self.root / "store")
        self.store.install_and_activate(FIXTURE)
        _, self.digest = build_index(self.store, "synthetic-pack", self.index)

    def search(self, query, *, region="ZZ-TEST", risk="reference", limit=5, digest=None):
        return search_index(
            self.store, "synthetic-pack", self.index, self.digest if digest is None else digest,
            query, region=region, risk=risk, limit=limit,
        )

    def write_index(self, data: bytes) -> str:
        self.index.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def test_citation_points_to_exact_page_and_verbatim_text(self) -> None:
        result = self.search("СТАБИЛЬНОСТЬ ссылок!")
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
                result = self.search(query, region=region)
                self.assertEqual(result.status, "insufficient_evidence")
                self.assertEqual(result.citations, ())

    def test_rank_and_limit_are_deterministic(self) -> None:
        result = self.search("проверки")
        self.assertEqual([citation.page_ref for citation in result.citations], ["p1"])
        pages = [json.loads(line) for line in self.index.read_text().splitlines()]
        for page in pages:
            page["text"] = "синтетика"
        self.index.write_text("\n".join(json.dumps(page) for page in reversed(pages)))
        digest = hashlib.sha256(self.index.read_bytes()).hexdigest()
        ranked = self.search("синтетика", digest=digest, limit=1)
        self.assertEqual([citation.page_ref for citation in ranked.citations], ["p1"])

    def test_corruption_is_refused_even_after_matching_page(self) -> None:
        valid = self.index.read_bytes()
        corrupted = valid + b"{bad\n"
        digest = self.write_index(corrupted)
        with self.assertRaisesRegex(SearchError, "SHA-256 mismatch"):
            self.search("стабильность")
        with self.assertRaisesRegex(SearchError, "could not read page index"):
            self.search("стабильность", digest=digest)

    def test_recomputed_digest_does_not_allow_inconsistent_citation_id(self) -> None:
        bad = self.index.read_bytes().replace(b"synthetic-card.md#p2", b"synthetic-card.md#p9")
        digest = self.write_index(bad)
        with self.assertRaisesRegex(SearchError, "invalid or duplicate citation ID"):
            self.search("стабильность", digest=digest)

    def test_incomplete_index_does_not_return_a_matching_page(self) -> None:
        digest = self.write_index(self.index.read_bytes().splitlines(keepends=True)[1])
        with self.assertRaisesRegex(SearchError, "index is incomplete"):
            self.search("стабильность", digest=digest)

    def test_manifest_metadata_cannot_be_substituted(self) -> None:
        original = self.index.read_bytes()
        for before, after in (
            (b"urn:fieldguide:test:synthetic-card", b"urn:fieldguide:test:wrong-source"),
            (b"ZZ-TEST", b"ZZ-OTHER"),
            (b"fieldguide.page-index/v3", b"fieldguide.page-index/v2"),
            (b'"risk":"reference"', b'"risk":"restricted"'),
        ):
            with self.subTest(field=before):
                digest = self.write_index(original.replace(before, after, 1))
                with self.assertRaisesRegex(SearchError, "metadata does not match"):
                    self.search("стабильность", digest=digest)

    def test_rejects_previous_index_until_its_pack_version_is_reactivated(self) -> None:
        second_pack = self.root / "second-pack"
        shutil.copytree(FIXTURE, second_pack)
        manifest_path = second_pack / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["version"] = "0.2.0"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.store.install_and_activate(second_pack)
        with self.assertRaisesRegex(SearchError, "citation ID"):
            self.search("стабильность")
        self.store.activate_installed("synthetic-pack", "0.1.0")
        self.assertEqual(self.search("стабильность").status, "matches")

    def test_inactive_pack_is_refused(self) -> None:
        with self.assertRaisesRegex(SearchError, "pack is not active"):
            search_index(self.store, "other-pack", self.index, self.digest, "стабильность", region="ZZ-TEST")

    def test_omitted_risk_policy_does_not_return_reference_page(self) -> None:
        result = search_index(
            self.store, "synthetic-pack", self.index, self.digest, "стабильность", region="ZZ-TEST",
        )
        self.assertEqual(result.status, "insufficient_evidence")
        self.assertEqual(result.citations, ())

    def test_restricted_and_unclassified_pages_remain_hidden(self) -> None:
        for index, label in enumerate(("restricted", None, "unclassified"), 1):
            with self.subTest(label=label):
                source = self.root / f"risk-pack-{index}"
                shutil.copytree(FIXTURE, source)
                path = source / "manifest.json"
                manifest = json.loads(path.read_text(encoding="utf-8"))
                manifest["version"] = f"0.2.{index}"
                restricted_page = manifest["files"][0]["pages"][1]
                restricted_page.pop("risk")
                if label is not None:
                    restricted_page["risk"] = label
                path.write_text(json.dumps(manifest), encoding="utf-8")
                self.store.install_and_activate(source)
                _, digest = build_index(self.store, "synthetic-pack", self.index)
                for policy in ("reference", "restricted", "unclassified"):
                    result = self.search("стабильность", risk=policy, digest=digest)
                    self.assertEqual(result.status, "insufficient_evidence")
                    self.assertEqual(result.citations, ())
                self.assertEqual(self.search("проверки", digest=digest).status, "matches")

    def test_unknown_requested_risk_is_refused(self) -> None:
        with self.assertRaisesRegex(SearchError, "invalid requested risk"):
            self.search("стабильность", risk="all")

    def test_invalid_query_options_fail(self) -> None:
        for query, region, limit in (("!!!", "ZZ-TEST", 5), ("материал", "ZZ", 5), ("материал", "ZZ-TEST", 11)):
            with self.subTest(query=query, region=region, limit=limit), self.assertRaises(SearchError):
                self.search(query, region=region, limit=limit)
