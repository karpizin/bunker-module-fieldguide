import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from fieldguide.ingest import build_index
from fieldguide.packs import PackError
from fieldguide.pilot_reference import PilotReference
from fieldguide.store import PackStore

PILOT = Path(__file__).resolve().parents[1] / "pilot" / "camp-basics"
PACK_ID = "camp-basics-pilot"
CASES = (
    ("питьевая вода", "p1", "cdc.gov"),
    ("палатка", "p2", "rei.com"),
    ("поплавочная снасть", "p3", "mass.gov"),
    ("язычок молнии", "p4", "ifixit.com"),
)


class CampBasicsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = PackStore(self.root / "store")
        self.source = Path(os.environ.get("FIELDGUIDE_TEST_CAMP_PACK", str(PILOT))).resolve()

    def test_clean_install_has_stable_index_and_one_citation_per_topic(self) -> None:
        active = self.store.install_and_activate(self.source)
        self.assertEqual((active.pack_id, active.version), (PACK_ID, "0.1.0"))
        self.assertEqual(active.manifest["pack_scope"], "internal_pilot")
        first, second = self.root / "first.jsonl", self.root / "second.jsonl"
        count, digest = build_index(self.store, PACK_ID, first)
        self.assertEqual(count, 4)
        self.assertEqual(build_index(self.store, PACK_ID, second), (count, digest))
        self.assertEqual(first.read_bytes(), second.read_bytes())
        reference = PilotReference.load(active.directory.resolve())
        for query, page, issuer in CASES:
            with self.subTest(query=query):
                result = reference.search(query, "RU-MOS")
                self.assertEqual(result["status"], "matches")
                row, = result["items"]
                self.assertEqual(row["citation_id"], f"{PACK_ID}@0.1.0:content/cards.md#{page}")
                self.assertIn(issuer, row["body_markdown"])
        self.assertEqual(reference.search("дозировка хлора", "RU-MOS")["status"], "insufficient_evidence")
        self.assertEqual(reference.search("палатка", "RU-KLU")["status"], "outside_pilot_region")

    def test_rejected_replacement_does_not_change_active_pack(self) -> None:
        active = self.store.install_and_activate(self.source)
        staged = self.root / "staged"
        shutil.copytree(self.source, staged)
        content = staged / "content" / "cards.md"
        changed = content.read_bytes() + b"Changed."
        content.write_bytes(changed)
        with self.assertRaisesRegex(PackError, "file size mismatch"):
            self.store.install_and_activate(staged)

        manifest_path = staged / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["files"][0].update(bytes=len(changed), sha256=hashlib.sha256(changed).hexdigest())
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(PackError, "pinned edition"):
            self.store.install_and_activate(staged)
        self.assertEqual(self.store.get_active(PACK_ID), active)
