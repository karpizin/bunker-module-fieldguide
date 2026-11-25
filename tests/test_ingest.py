from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fieldguide.ingest import IngestError, _markdown_pages, build_index, extract_pages
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class MarkdownIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = PackStore(self.root / "store")
        self.index_path = self.root / "index" / "pages.jsonl"

    def _install(self, source: Path = FIXTURE) -> None:
        self.store.install_and_activate(source)

    def test_extracts_stable_source_bound_citations(self) -> None:
        self._install()
        active = self.store.get_active("synthetic-pack")
        pages = extract_pages(active)
        self.assertEqual([page["page_ref"] for page in pages], ["p1", "p2"])
        self.assertEqual(
            [page["citation_id"] for page in pages],
            [
                "synthetic-pack@0.1.0:content/synthetic-card.md#p1",
                "synthetic-pack@0.1.0:content/synthetic-card.md#p2",
            ],
        )
        self.assertEqual({page["source_id"] for page in pages}, {"synthetic-card"})
        self.assertNotEqual(pages[0]["text"], pages[1]["text"])

    def test_rebuild_is_byte_identical(self) -> None:
        self._install()
        count, first_digest = build_index(self.store, "synthetic-pack", self.index_path)
        first_bytes = self.index_path.read_bytes()
        second_count, second_digest = build_index(self.store, "synthetic-pack", self.index_path)
        self.assertEqual((count, second_count), (2, 2))
        self.assertEqual(first_digest, second_digest)
        self.assertEqual(first_bytes, self.index_path.read_bytes())
        self.assertEqual(len(first_bytes.splitlines()), 2)

    def test_rebuild_matches_another_store(self) -> None:
        self._install()
        _, first_digest = build_index(self.store, "synthetic-pack", self.index_path)
        second_store = PackStore(self.root / "second-store")
        second_store.install_and_activate(FIXTURE)
        _, second_digest = build_index(second_store, "synthetic-pack", self.root / "second-pages.jsonl")
        self.assertEqual(first_digest, second_digest)

    def test_malformed_marker_rejected(self) -> None:
        with self.assertRaisesRegex(IngestError, "malformed"):
            _markdown_pages("<!-- fieldguide-page: x1 -->\nHello", ["p1"])

    def test_mismatched_markers_do_not_produce_index(self) -> None:
        altered = self.root / "altered"
        shutil.copytree(FIXTURE, altered)
        content = altered / "content" / "synthetic-card.md"
        content.write_text(content.read_text(encoding="utf-8").replace("page: p2", "page: p3"), encoding="utf-8")
        manifest_path = altered / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["bytes"] = content.stat().st_size
        manifest["files"][0]["sha256"] = hashlib.sha256(content.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self._install(altered)
        with self.assertRaisesRegex(IngestError, "do not match"):
            build_index(self.store, "synthetic-pack", self.index_path)
        self.assertFalse(self.index_path.exists())

    def test_tampered_active_pack_cannot_be_indexed(self) -> None:
        self._install()
        installed = self.root / "store" / "packs" / "synthetic-pack" / "0.1.0" / "content" / "synthetic-card.md"
        installed.write_text("tampered", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_index(self.store, "synthetic-pack", self.index_path)
        self.assertFalse(self.index_path.exists())

    def test_non_utf8_markdown_rejected(self) -> None:
        altered = self.root / "non-utf8"
        shutil.copytree(FIXTURE, altered)
        content = altered / "content" / "synthetic-card.md"
        content.write_bytes(b"\xff")
        manifest_path = altered / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["bytes"] = 1
        manifest["files"][0]["sha256"] = hashlib.sha256(b"\xff").hexdigest()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self._install(altered)
        with self.assertRaisesRegex(IngestError, "UTF-8"):
            build_index(self.store, "synthetic-pack", self.index_path)

    def test_index_cannot_be_written_into_active_pack(self) -> None:
        self._install()
        active = self.store.get_active("synthetic-pack")
        with self.assertRaisesRegex(IngestError, "inside"):
            build_index(self.store, "synthetic-pack", active.directory / "content" / "pages.jsonl")

    def test_failed_atomic_rebuild_preserves_prior_index(self) -> None:
        self._install()
        build_index(self.store, "synthetic-pack", self.index_path)
        original = self.index_path.read_bytes()
        with patch("fieldguide.ingest.os.replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                build_index(self.store, "synthetic-pack", self.index_path)
        self.assertEqual(self.index_path.read_bytes(), original)

    def test_inactive_pack_rejected(self) -> None:
        with self.assertRaisesRegex(IngestError, "not active"):
            build_index(self.store, "synthetic-pack", self.index_path)

    def test_cli_builds_index(self) -> None:
        self._install()
        result = subprocess.run(
            [sys.executable, "-m", "fieldguide.ingest", "--store", str(self.root / "store"),
             "--pack", "synthetic-pack", "--output", str(self.index_path)],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("indexed 2 pages", result.stdout)
        self.assertEqual(len(self.index_path.read_text(encoding="utf-8").splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
