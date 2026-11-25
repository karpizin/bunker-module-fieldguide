from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from fieldguide.ingest import IngestError, build_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


def _image_font(text: str) -> ImageFont.FreeTypeFont:
    if any(ord(character) > 127 for character in text):
        for path in (
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ):
            if Path(path).is_file():
                return ImageFont.truetype(path, 48)
        raise RuntimeError("Cyrillic test font is unavailable")
    return ImageFont.load_default(size=36)


class DjVuIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.store = PackStore(self.root / "store")
        self.output = self.root / "pages.jsonl"

    def _add_djvu(self, texts: list[str], with_text_layer: bool | list[bool] = True, declared_pages: int | None = None, language: str = "ru") -> None:
        page_files = []
        for index, text in enumerate(texts, 1):
            image = Image.new("RGB", (1000, 300), "white")
            ImageDraw.Draw(image).text((40, 80), text, fill="black", font=_image_font(text))
            ppm = self.root / f"page-{index}.ppm"
            image.save(ppm, format="PPM")
            page = self.root / f"page-{index}.djvu"
            subprocess.run(["c44", str(ppm), str(page)], capture_output=True, check=True)
            has_text_layer = with_text_layer[index - 1] if isinstance(with_text_layer, list) else with_text_layer
            if has_text_layer:
                layer = self.root / f"page-{index}.txt"
                layer.write_text(f'(page 0 0 1000 300 "{text}")\n', encoding="utf-8")
                subprocess.run(["djvused", "-s", str(page), "-e", f"select 1; set-txt {layer}"], capture_output=True, check=True)
            page_files.append(page)
        document = self.source / "content" / "synthetic.djvu"
        subprocess.run(["djvm", "-c", str(document), *(str(page) for page in page_files)], capture_output=True, check=True)
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["language"] = language
        source = dict(manifest["sources"][0])
        source.update(source_id="synthetic-djvu", title="Synthetic two-page DjVu", source_uri="urn:fieldguide:test:synthetic-djvu")
        manifest["sources"].append(source)
        count = len(texts) if declared_pages is None else declared_pages
        manifest["files"].append({
            "path": "content/synthetic.djvu",
            "sha256": hashlib.sha256(document.read_bytes()).hexdigest(),
            "bytes": document.stat().st_size,
            "media_type": "image/vnd.djvu",
            "source_id": "synthetic-djvu",
            "pages": [{"index": index, "label": f"Page {index}", "ref": f"p{index}"} for index in range(1, count + 1)],
        })
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def test_indexes_two_synthetic_pages_with_citations(self) -> None:
        self._add_djvu(["First synthetic DjVu page", "Second synthetic DjVu page"])
        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        self.assertEqual(count, 4)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        pages = [record for record in records if record["path"] == "content/synthetic.djvu"]
        self.assertEqual([record["citation_id"] for record in pages], [
            "synthetic-pack@0.1.0:content/synthetic.djvu#p1",
            "synthetic-pack@0.1.0:content/synthetic.djvu#p2",
        ])
        self.assertEqual([record["extraction_method"] for record in pages], ["djvu_text", "djvu_text"])
        self.assertIn("First synthetic DjVu page", pages[0]["text"])
        self.assertIn("Second synthetic DjVu page", pages[1]["text"])
        self.assertEqual(build_index(self.store, "synthetic-pack", self.output), (count, digest))

    def test_missing_text_layer_is_not_silently_indexed(self) -> None:
        self._add_djvu([""], with_text_layer=False)
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "OCR returned empty"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())

    def test_russian_image_only_page_uses_russian_ocr(self) -> None:
        self._add_djvu(["ГРИБЫ КАРТА"], with_text_layer=False, language="ru")
        self.store.install_and_activate(self.source)
        build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        page = next(record for record in records if record["path"] == "content/synthetic.djvu")
        self.assertEqual(page["extraction_method"], "djvu_ocr")
        self.assertIn("ГРИБЫ", page["text"])
        self.assertIn("КАРТА", page["text"])

    def test_english_image_only_page_uses_ocr(self) -> None:
        self._add_djvu(["FIELDGUIDE OCR TEST"], with_text_layer=False, language="en")
        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        page = next(record for record in records if record["path"] == "content/synthetic.djvu")
        self.assertEqual(page["extraction_method"], "djvu_ocr")
        self.assertIn("FIELDGUIDE", page["text"])
        self.assertIn("TEST", page["text"])
        self.assertEqual(build_index(self.store, "synthetic-pack", self.output), (count, digest))

    def test_mixed_text_and_ocr_pages_keep_methods_separate(self) -> None:
        self._add_djvu(["Text layer", "FIELDGUIDE OCR TEST"], with_text_layer=[True, False], language="en")
        self.store.install_and_activate(self.source)
        build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        pages = [record for record in records if record["path"] == "content/synthetic.djvu"]
        self.assertEqual([page["extraction_method"] for page in pages], ["djvu_text", "djvu_ocr"])

    def test_page_count_mismatch_is_rejected(self) -> None:
        self._add_djvu(["First", "Second"], declared_pages=1)
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "page count"):
            build_index(self.store, "synthetic-pack", self.output)

    def test_missing_djvu_tool_is_reported(self) -> None:
        self._add_djvu(["Text"])
        self.store.install_and_activate(self.source)
        with patch("fieldguide.ingest.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(IngestError, "unavailable"):
                build_index(self.store, "synthetic-pack", self.output)

    def test_corrupt_djvu_is_rejected(self) -> None:
        self._add_djvu(["Original text"])
        document = self.source / "content" / "synthetic.djvu"
        document.write_bytes(b"not a DjVu file")
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][1]["bytes"] = document.stat().st_size
        manifest["files"][1]["sha256"] = hashlib.sha256(document.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "could not be parsed"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
