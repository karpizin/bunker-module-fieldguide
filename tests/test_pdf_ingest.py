from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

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


class PDFIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.store = PackStore(self.root / "store")
        self.output = self.root / "pages.jsonl"

    def _add_pdf(self, texts: list[str], declared_pages: int | None = None, image_only_pages: set[int] | None = None, language: str = "ru") -> None:
        pdf = self.source / "content" / "synthetic.pdf"
        document = canvas.Canvas(str(pdf), invariant=1, pageCompression=0)
        for index, text in enumerate(texts, 1):
            if image_only_pages and index in image_only_pages:
                image = Image.new("RGB", (1000, 300), "white")
                ImageDraw.Draw(image).text((40, 80), text, fill="black", font=_image_font(text))
                buffer = BytesIO()
                image.save(buffer, format="PNG")
                document.drawImage(ImageReader(BytesIO(buffer.getvalue())), 72, 500, width=500, height=150)
            elif text:
                document.drawString(72, 720, text)
            document.showPage()
        document.save()
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["language"] = language
        source = dict(manifest["sources"][0])
        source.update(source_id="synthetic-pdf", title="Synthetic two-page PDF", source_uri="urn:fieldguide:test:synthetic-pdf")
        manifest["sources"].append(source)
        count = len(texts) if declared_pages is None else declared_pages
        manifest["files"].append({
            "path": "content/synthetic.pdf",
            "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            "bytes": pdf.stat().st_size,
            "media_type": "application/pdf",
            "source_id": "synthetic-pdf",
            "pages": [{"index": index, "label": f"Page {index}", "ref": f"p{index}"} for index in range(1, count + 1)],
        })
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def test_indexes_synthetic_pdf_by_page_with_citations(self) -> None:
        self._add_pdf(["First synthetic PDF page", "Second synthetic PDF page"])
        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        self.assertEqual(count, 4)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        pdf_pages = [record for record in records if record["path"] == "content/synthetic.pdf"]
        self.assertEqual([record["citation_id"] for record in pdf_pages], [
            "synthetic-pack@0.1.0:content/synthetic.pdf#p1",
            "synthetic-pack@0.1.0:content/synthetic.pdf#p2",
        ])
        self.assertEqual([record["extraction_method"] for record in pdf_pages], ["pdf_text", "pdf_text"])
        self.assertIn("First synthetic PDF page", pdf_pages[0]["text"])
        self.assertIn("Second synthetic PDF page", pdf_pages[1]["text"])
        self.assertEqual(build_index(self.store, "synthetic-pack", self.output), (count, digest))

    def test_mismatched_pdf_page_count_is_rejected(self) -> None:
        self._add_pdf(["First", "Second"], declared_pages=1)
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "page count"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())

    def test_blank_pdf_is_not_silently_indexed(self) -> None:
        self._add_pdf([""])
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "OCR returned empty"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())

    def test_english_image_only_pdf_uses_ocr(self) -> None:
        self._add_pdf(["FIELDGUIDE OCR TEST"], image_only_pages={1}, language="en")
        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        page = next(record for record in records if record["path"] == "content/synthetic.pdf")
        self.assertEqual(page["extraction_method"], "pdf_ocr")
        self.assertIn("FIELDGUIDE", page["text"])
        self.assertIn("TEST", page["text"])
        self.assertEqual(build_index(self.store, "synthetic-pack", self.output), (count, digest))

    def test_mixed_pdf_pages_keep_methods_separate(self) -> None:
        self._add_pdf(["Text layer", "FIELDGUIDE OCR TEST"], image_only_pages={2}, language="en")
        self.store.install_and_activate(self.source)
        build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        pages = [record for record in records if record["path"] == "content/synthetic.pdf"]
        self.assertEqual([page["extraction_method"] for page in pages], ["pdf_text", "pdf_ocr"])

    def test_russian_image_only_pdf_uses_russian_ocr(self) -> None:
        self._add_pdf(["ГРИБЫ КАРТА"], image_only_pages={1}, language="ru")
        self.store.install_and_activate(self.source)
        build_index(self.store, "synthetic-pack", self.output)
        records = [json.loads(line) for line in self.output.read_text(encoding="utf-8").splitlines()]
        page = next(record for record in records if record["path"] == "content/synthetic.pdf")
        self.assertEqual(page["extraction_method"], "pdf_ocr")
        self.assertIn("ГРИБЫ", page["text"])
        self.assertIn("КАРТА", page["text"])

    def test_missing_russian_data_rejects_index(self) -> None:
        self._add_pdf(["ГРИБЫ КАРТА"], image_only_pages={1}, language="ru")
        self.store.install_and_activate(self.source)
        with tempfile.TemporaryDirectory() as empty_tessdata:
            with patch.dict(os.environ, {"TESSDATA_PREFIX": empty_tessdata}):
                with self.assertRaisesRegex(IngestError, "OCR failed"):
                    build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())

    def test_blank_ocr_page_rejects_whole_index(self) -> None:
        self._add_pdf([""], image_only_pages={1}, language="en")
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "OCR returned empty"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())

    def test_malformed_pdf_is_rejected(self) -> None:
        self._add_pdf(["Original text"])
        pdf = self.source / "content" / "synthetic.pdf"
        pdf.write_bytes(b"not a PDF")
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][1]["bytes"] = pdf.stat().st_size
        manifest["files"][1]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "could not be parsed"):
            build_index(self.store, "synthetic-pack", self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
