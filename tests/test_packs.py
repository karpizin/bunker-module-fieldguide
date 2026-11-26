from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fieldguide.packs import PackError, validate_pack

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class PackValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.pack = Path(self.temp.name) / "pack"
        shutil.copytree(FIXTURE, self.pack)

    def _edit_manifest(self, edit) -> None:
        path = self.pack / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        edit(manifest)
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def test_accepts_original_synthetic_fixture(self) -> None:
        manifest = validate_pack(self.pack)
        self.assertEqual(manifest["pack_id"], "synthetic-pack")
        self.assertEqual(manifest["files"][0]["pages"][0]["ref"], "p1")

    def test_rejects_tampered_content(self) -> None:
        (self.pack / "content" / "synthetic-card.md").write_text("changed", encoding="utf-8")
        with self.assertRaises(PackError):
            validate_pack(self.pack)

    def test_rejects_unlisted_content(self) -> None:
        (self.pack / "content" / "extra.md").write_text("unlisted", encoding="utf-8")
        with self.assertRaisesRegex(PackError, "unlisted"):
            validate_pack(self.pack)

    def test_rejects_path_escape(self) -> None:
        self._edit_manifest(lambda manifest: manifest["files"][0].update(path="content/../../other.md"))
        with self.assertRaisesRegex(PackError, "path"):
            validate_pack(self.pack)

    def test_rejects_symlink(self) -> None:
        source = self.pack / "content" / "synthetic-card.md"
        source.unlink()
        source.symlink_to(FIXTURE / "content" / "synthetic-card.md")
        with self.assertRaisesRegex(PackError, "symlink"):
            validate_pack(self.pack)

    def test_rejects_distribution_claim(self) -> None:
        self._edit_manifest(lambda manifest: manifest["sources"][0].update(allowed_uses=["test", "distribution"]))
        with self.assertRaisesRegex(PackError, "distribution"):
            validate_pack(self.pack)

    def test_rejects_external_source_without_rights_gate(self) -> None:
        self._edit_manifest(lambda manifest: manifest["sources"][0].update(source_uri="https://example.org/book.pdf"))
        with self.assertRaisesRegex(PackError, "provenance"):
            validate_pack(self.pack)

    def test_rejects_page_ref_mismatch(self) -> None:
        self._edit_manifest(lambda manifest: manifest["files"][0]["pages"][0].update(ref="unknown"))
        with self.assertRaisesRegex(PackError, "page ref"):
            validate_pack(self.pack)

    def test_rejects_invalid_page_risk(self) -> None:
        for risk in (None, "all", ["reference"]):
            with self.subTest(risk=risk):
                self._edit_manifest(lambda manifest: manifest["files"][0]["pages"][0].update(risk=risk))
                with self.assertRaisesRegex(PackError, "invalid page risk"):
                    validate_pack(self.pack)

    def test_rejects_invalid_review_date(self) -> None:
        self._edit_manifest(lambda manifest: manifest["sources"][0].update(reviewed_at="2026-02-30"))
        with self.assertRaisesRegex(PackError, "valid date"):
            validate_pack(self.pack)

    def test_rejects_duplicate_json_keys(self) -> None:
        path = self.pack / "manifest.json"
        raw = path.read_text(encoding="utf-8")
        path.write_text(raw.replace('"schema_version": "fieldguide.pack/v1",', '"schema_version": "fieldguide.pack/v1", "schema_version": "fieldguide.pack/v1",'), encoding="utf-8")
        with self.assertRaisesRegex(PackError, "duplicate manifest key"):
            validate_pack(self.pack)


if __name__ == "__main__":
    unittest.main()
