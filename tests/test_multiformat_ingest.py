from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from fieldguide.ingest import build_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


def _test_image() -> Image.Image:
    for path in (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(path).is_file():
            font = ImageFont.truetype(path, 48)
            break
    else:
        raise RuntimeError("Cyrillic test font is unavailable")
    image = Image.new("RGB", (1000, 300), "white")
    ImageDraw.Draw(image).text((40, 80), "ГРИБЫ КАРТА", fill="black", font=font)
    return image


class MultiFormatIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.store = PackStore(self.root / "store")
        self.output = self.root / "pages.jsonl"

    def _create_pdf(self) -> Path:
        pdf = self.source / "content" / "mixed.pdf"
        document = canvas.Canvas(str(pdf), invariant=1, pageCompression=0)
        document.drawString(72, 720, "PDF text layer")
        document.showPage()
        image_bytes = BytesIO()
        _test_image().save(image_bytes, format="PNG")
        document.drawImage(ImageReader(BytesIO(image_bytes.getvalue())), 72, 500, width=500, height=150)
        document.showPage()
        document.save()
        return pdf

    def _create_djvu(self) -> Path:
        pages = []
        for index in (1, 2):
            ppm = self.root / f"page-{index}.ppm"
            _test_image().save(ppm, format="PPM")
            page = self.root / f"page-{index}.djvu"
            subprocess.run(["c44", str(ppm), str(page)], capture_output=True, check=True)
            if index == 1:
                layer = self.root / "text-layer.txt"
                layer.write_text('(page 0 0 1000 300 "DjVu text layer")\n', encoding="utf-8")
                subprocess.run(["djvused", "-s", str(page), "-e", f"select 1; set-txt {layer}"], capture_output=True, check=True)
            pages.append(page)
        document = self.source / "content" / "mixed.djvu"
        subprocess.run(["djvm", "-c", str(document), *(str(page) for page in pages)], capture_output=True, check=True)
        return document

    def _add_file(self, manifest: dict, path: Path, source_id: str, media_type: str) -> None:
        source = dict(manifest["sources"][0])
        source.update(source_id=source_id, title=f"Synthetic {source_id}", source_uri=f"urn:fieldguide:test:{source_id}")
        manifest["sources"].append(source)
        manifest["files"].append({
            "path": f"content/{path.name}",
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
            "media_type": media_type,
            "source_id": source_id,
            "pages": [
                {"index": index, "label": f"Page {index}", "ref": f"p{index}"}
                for index in (1, 2)
            ],
        })

    def test_combined_index_has_stable_citations_and_digest(self) -> None:
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self._add_file(manifest, self._create_pdf(), "mixed-pdf", "application/pdf")
        self._add_file(manifest, self._create_djvu(), "mixed-djvu", "image/vnd.djvu")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        self.assertEqual(count, 6)
        original = self.output.read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        self.assertEqual([record["extraction_method"] for record in records], [
            "djvu_text", "djvu_ocr", "pdf_text", "pdf_ocr", "markdown", "markdown",
        ])
        self.assertEqual(len({record["citation_id"] for record in records}), count)
        for record in records:
            self.assertEqual(
                record["citation_id"],
                f"synthetic-pack@0.1.0:{record['path']}#{record['page_ref']}",
            )
            self.assertEqual(record["language"], "ru")
            self.assertEqual(record["source_uri"], f"urn:fieldguide:test:{record['source_id']}")
        for record in records:
            if record["extraction_method"] in ("djvu_ocr", "pdf_ocr"):
                self.assertIn("ГРИБЫ", record["text"])
                self.assertIn("КАРТА", record["text"])
        self.assertEqual(build_index(self.store, "synthetic-pack", self.output), (count, digest))
        self.assertEqual(self.output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
