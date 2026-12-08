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
VERSION = "0.3.0"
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
        self.assertEqual((active.pack_id, active.version), (PACK_ID, VERSION))
        self.assertEqual(active.manifest["pack_scope"], "internal_pilot")
        first, second = self.root / "first.jsonl", self.root / "second.jsonl"
        count, digest = build_index(self.store, PACK_ID, first)
        self.assertEqual(count, 8)
        self.assertEqual(build_index(self.store, PACK_ID, second), (count, digest))
        self.assertEqual(first.read_bytes(), second.read_bytes())
        reference = PilotReference.load(active.directory.resolve())
        for query, page, issuer in CASES:
            with self.subTest(query=query):
                result = reference.search(query, "RU-MOS")
                self.assertEqual(result["status"], "matches")
                row, = result["items"]
                self.assertEqual(row["citation_id"], f"{PACK_ID}@{VERSION}:content/cards.md#{page}")
                self.assertIn(issuer, row["body_markdown"])
        self.assertEqual(reference.search("дозировка хлора", "RU-MOS")["status"], "insufficient_evidence")
        self.assertEqual(reference.search("палатка", "RU-KLU")["status"], "outside_pilot_region")

    def test_morse_can_be_found_by_alphabet_signal_and_training(self) -> None:
        active = self.store.install_and_activate(self.source)
        reference = PilotReference.load(active.directory.resolve())
        for query, expected_pages in (
            ("азбука Морзе", {"p1"}),
            ("морзянка", {"p1", "p2"}),
            ("сигнал СОС", {"p1"}),
            ("как выучить азбуку морзе", {"p2"}),
            ("как быстро выучить азбуку морзе", {"p2"}),
            ("тренировка морзе", {"p2"}),
            ("метод коха", {"p2"}),
            ("метод фарнсворта", {"p2"}),
        ):
            with self.subTest(query=query):
                items = reference.search(query, "RU-MOS")["items"]
                self.assertEqual(
                    {item["citation_id"] for item in items},
                    {f"{PACK_ID}@{VERSION}:content/morse.md#{page}" for page in expected_pages},
                )
        signal, = reference.search("сигнал сос", "RU-MOS")["items"]
        self.assertIn("`...---...`", signal["body_markdown"])
        self.assertIn("ITU-R M.1677-1", signal["body_markdown"])

    def test_herbal_reference_is_searchable_without_medical_recipes(self) -> None:
        active = self.store.install_and_activate(self.source)
        reference = PilotReference.load(active.directory.resolve())
        for query, page, publisher in (
            ("народная медицина", "p1", "ema.europa.eu"),
            ("отвары и настойки", "p1", "ema.europa.eu"),
            ("чем отличается настой от отвара", "p1", "ema.europa.eu"),
            ("травяные сборы", "p1", "ema.europa.eu"),
            ("лекарственные травы", "p2", "nccih.nih.gov"),
            ("зверобой", "p2", "nccih.nih.gov"),
        ):
            with self.subTest(query=query):
                result = reference.search(query, "RU-MOS")
                self.assertEqual(result["status"], "matches")
                item, = result["items"]
                self.assertEqual(item["citation_id"], f"{PACK_ID}@{VERSION}:content/herbal.md#{page}")
                self.assertIn(publisher, item["body_markdown"])
        for query in ("дозировка зверобоя", "рецепт настойки для лечения"):
            with self.subTest(query=query):
                self.assertEqual(reference.search(query, "RU-MOS")["status"], "insufficient_evidence")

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
