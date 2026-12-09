import json
from contextlib import closing
from io import StringIO
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fieldguide.library import LibrarySearch, build_library, file_sha256
from fieldguide.pilot_library import ANSWERABLE, main, pilot_manifest
from test_library import MODEL_DIGEST, TestInference


PILOTS = Path(__file__).resolve().parents[1] / "pilot"


class PilotLibraryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.corpus = self.root / "pilot.json"
        self.output = self.root / "pilot.sqlite3"
        self.inference = TestInference()

    def write(self, doc):
        self.corpus.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def build(self, *, internal=False):
        return build_library(self.corpus, file_sha256(self.corpus), self.output,
                             "embed:test", MODEL_DIGEST, 2, self.inference, allow_internal=internal)

    def test_integrated_generation_preserves_ids_scope_and_text_policy(self):
        manifest = pilot_manifest(PILOTS)
        self.assertEqual(manifest, pilot_manifest(PILOTS))
        sections = [section for source in manifest["sources"] for section in source["sections"]]
        self.assertEqual(len(sections), 12)
        self.assertEqual({section["region"] for section in sections}, {"RU-MOS"})
        self.assertEqual({s["legacy_citation_id"] for s in sections if s["answer_mode"] == "answerable"}, ANSWERABLE)
        self.assertFalse(any(s["legacy_citation_id"].endswith(("#p5", "#p6")) for s in sections))
        self.write(manifest)
        with self.assertRaisesRegex(ValueError, "requires explicit opt-in"):
            self.build()
        digest = self.build(internal=True)
        with self.assertRaisesRegex(ValueError, "requires explicit opt-in"):
            LibrarySearch.load(self.output, digest, self.inference, None)
        guide = LibrarySearch.load(self.output, digest, self.inference, None, allow_internal=True)
        for query, citation in (("азбука Морзе", "camp-basics-pilot@0.3.0:content/morse.md#p1"),
                                ("земляника", "moscow-oblast-pilot@0.1.0:content/field-notes.md#p1")):
            self.assertIn(citation, {item["citation_id"] for item in guide.search(query, "RU-MOS")["items"]})
            self.assertEqual(guide.search(query, "RU-IVA")["items"], [])
        with closing(sqlite3.connect(self.output)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sections").fetchone()[0], 12)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sources WHERE rights='internal_only'").fetchone()[0], 2)

    def test_internal_sources_cannot_be_exported_as_release_by_removing_scope(self):
        doc = pilot_manifest(PILOTS)
        del doc["distribution"]
        self.write(doc)
        with self.assertRaisesRegex(ValueError, "public HTTPS"):
            self.build(internal=True)
        for source in doc["sources"]:
            source["uri"] = "https://example.test/reference"
        self.write(doc)
        with self.assertRaisesRegex(ValueError, "not approved for redistribution"):
            self.build(internal=True)
        self.assertFalse(self.output.exists())

    def test_altered_pilot_and_invalid_citation_are_rejected(self):
        staging = self.root / "pilot"
        shutil.copytree(PILOTS, staging)
        manifest = staging / "moscow-oblast/manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "differs from the pinned revision"):
            pilot_manifest(staging)
        doc = pilot_manifest(PILOTS)
        doc["sources"][0]["sections"][0]["legacy_citation_id"] = "untrusted-id"
        self.write(doc)
        with self.assertRaisesRegex(ValueError, "invalid legacy citation"):
            self.build(internal=True)
        self.assertFalse(self.output.exists())

    def test_export_reports_pins_and_refuses_to_replace_a_generation(self):
        argv = ["pilot_library", "--pilot-root", str(PILOTS), "--output", str(self.corpus)]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=StringIO) as stdout:
            main()
            with self.assertRaises(FileExistsError):
                main()
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["sha256"], file_sha256(self.corpus))
        self.assertEqual((receipt["documents"], receipt["sections"]), (2, 12))
        self.assertEqual(receipt["distribution"], "internal")
