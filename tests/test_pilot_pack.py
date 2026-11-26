import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fieldguide.ingest import build_index
from fieldguide.packs import PackError, validate_pack
from fieldguide.safety import respond
from fieldguide.search import search_index
from fieldguide.store import PackStore

PILOT = Path(__file__).resolve().parents[1] / "pilot" / "moscow-oblast"
PACK_ID = "moscow-oblast-pilot"


class PilotPackTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = PackStore(self.root / "store")

    def test_install_and_index_with_stable_region_bound_citation(self) -> None:
        self.store.install_and_activate(PILOT)
        first = self.root / "first.jsonl"
        second = self.root / "second.jsonl"
        count, digest = build_index(self.store, PACK_ID, first)
        self.assertEqual(count, 6)
        self.assertEqual(build_index(self.store, PACK_ID, second), (count, digest))
        self.assertEqual(first.read_bytes(), second.read_bytes())
        answer = respond(
            ("reference_lookup",), store=self.store, pack_id=PACK_ID, index=first,
            expected_sha256=digest, region="RU-MOS", query="земляника зелёная",
        )
        self.assertEqual(answer.citation_ids, (f"{PACK_ID}@0.1.0:content/field-notes.md#p1",))
        outside = search_index(
            self.store, PACK_ID, first, digest, "голубика", region="RU-KLU", risk="reference",
        )
        self.assertEqual(outside.status, "insufficient_evidence")
        for query in ("крекеры", "бегунке"):
            with self.subTest(query=query):
                guarded = search_index(
                    self.store, PACK_ID, first, digest, query, region="RU-MOS", risk="reference",
                )
                self.assertEqual(guarded.status, "insufficient_evidence")

    def test_rejects_changes_even_if_new_file_digest_is_declared(self) -> None:
        staged = self.root / "staged"
        shutil.copytree(PILOT, staged)
        manifest_path = staged / "manifest.json"
        content = staged / "content" / "field-notes.md"
        replacement = content.read_bytes() + b"Unreviewed text"
        content.write_bytes(replacement)
        with self.assertRaisesRegex(PackError, "file size mismatch"):
            validate_pack(staged)
        manifest = json.loads(manifest_path.read_bytes())
        manifest["files"][0].update(bytes=len(replacement), sha256=hashlib.sha256(replacement).hexdigest())
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(PackError, "pinned edition"):
            self.store.install_and_activate(staged)
        self.assertIsNone(self.store.get_active(PACK_ID))

    def test_rejects_promoting_restricted_card_or_claiming_distribution(self) -> None:
        staged = self.root / "staged"
        shutil.copytree(PILOT, staged)
        manifest_path = staged / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["files"][0]["pages"][4]["risk"] = "reference"
        manifest["sources"][0]["allowed_uses"].append("distribution")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(PackError, "pinned edition"):
            self.store.install_and_activate(staged)
