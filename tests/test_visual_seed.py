import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from fieldguide.visual_seed import prepare


class VisualSeedTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.source = self.raw / "fg-seed-001.jpg"
        with Image.new("RGB", (40, 60), (1, 2, 3)) as image:
            metadata = Image.Exif()
            metadata[270] = "private-source-taxonomy"
            image.save(self.source, exif=metadata)
        raw = self.source.read_bytes()
        self.record = {
            "id": "fg-seed-001",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "source_sha1": hashlib.sha1(raw).hexdigest(),
            "source_label": "private-source-taxonomy",
        }
        self.registry = self.root / "registry.json"
        self.output = self.root / "input"

    def write_registry(self, records, purpose="development_only"):
        self.registry.write_text(json.dumps({
            "schema": "fieldguide.visual-seed/v1", "purpose": purpose, "records": records,
        }), encoding="utf-8")

    def test_normalizes_images_and_keeps_labels_out_of_inputs(self) -> None:
        self.write_registry([self.record])
        result = prepare(self.registry, self.raw, self.output)
        second = self.root / "second"
        self.assertEqual(result, prepare(self.registry, self.raw, second))
        copied = self.output / self.source.name
        self.assertEqual(copied.read_bytes(), (second / copied.name).read_bytes())
        self.assertNotIn(b"private-source-taxonomy", (self.output / "manifest.json").read_bytes())
        with Image.open(copied) as image:
            self.assertEqual(image.size, (40, 60))
            self.assertFalse(image.getexif())
        with self.assertRaises(FileExistsError):
            prepare(self.registry, self.raw, self.output)

    def test_rejects_changed_hash_duplicate_id_traversal_and_non_dev_inputs(self) -> None:
        corrupted = dict(self.record, sha256="0" * 64)
        wrong_original = dict(self.record, source_sha1="0" * 40)
        traversal = dict(self.record, id="../x")
        for group, purpose in (
            ([corrupted], "development_only"), ([wrong_original], "development_only"),
            ([self.record, self.record], "development_only"), ([traversal], "development_only"),
            ([self.record], "holdout"),
        ):
            with self.subTest(group=group, purpose=purpose):
                self.write_registry(group, purpose)
                with self.assertRaises(ValueError):
                    prepare(self.registry, self.raw, self.output)
                self.assertFalse(self.output.exists())
