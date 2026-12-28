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

from fieldguide.books import EPUB, FB2, book_pages
from fieldguide.ingest import build_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"
BOOKS = FIXTURE.parent / "books"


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


def make_mixed_source(root: Path) -> Path:
    source = root / "source"
    shutil.copytree(FIXTURE, source)
    pdf = source / "content" / "mixed.pdf"
    document = canvas.Canvas(str(pdf), invariant=1, pageCompression=0)
    document.drawString(72, 720, "PDF text layer")
    document.showPage()
    image_bytes = BytesIO()
    _test_image().save(image_bytes, format="PNG")
    document.drawImage(ImageReader(BytesIO(image_bytes.getvalue())), 72, 500, width=500, height=150)
    document.showPage()
    document.save()

    pages = []
    for index in (1, 2):
        ppm = root / f"page-{index}.ppm"
        _test_image().save(ppm, format="PPM")
        page = root / f"page-{index}.djvu"
        subprocess.run(["c44", str(ppm), str(page)], capture_output=True, check=True)
        if index == 1:
            layer = root / "text-layer.txt"
            layer.write_text('(page 0 0 1000 300 "DjVu text layer")\n', encoding="utf-8")
            subprocess.run(["djvused", "-s", str(page), "-e", f"select 1; set-txt {layer}"], capture_output=True, check=True)
        pages.append(page)
    djvu = source / "content" / "mixed.djvu"
    subprocess.run(["djvm", "-c", str(djvu), *(str(page) for page in pages)], capture_output=True, check=True)

    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for path, source_id, media_type in (
        (pdf, "mixed-pdf", "application/pdf"),
        (djvu, "mixed-djvu", "image/vnd.djvu"),
    ):
        source_record = dict(manifest["sources"][0])
        source_record.update(source_id=source_id, title=f"Synthetic {source_id}", source_uri=f"urn:fieldguide:test:{source_id}")
        manifest["sources"].append(source_record)
        manifest["files"].append({
            "path": f"content/{path.name}",
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "bytes": path.stat().st_size,
            "media_type": media_type,
            "source_id": source_id,
            "pages": [
                {"index": 1, "label": "Page 1", "ref": "p1", "risk": "reference"},
                {"index": 2, "label": "Page 2", "ref": "p2"},
            ],
        })
        if source_id == "mixed-pdf":
            manifest["files"][-1]["pages"][1]["risk"] = "restricted"
    for name, media_type in (("camp.fb2", FB2), ("handbook.epub", EPUB)):
        add_book(source, manifest, name, (BOOKS / name).read_bytes(), media_type)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return source


def add_book(source: Path, manifest: dict, name: str, raw: bytes, media_type: str) -> None:
    """Put a book into a test pack the way an operator does: with the pages
    that "python -m fieldguide.books" prints."""
    source_id = "book-" + name.split(".")[0]
    (source / "content" / name).write_bytes(raw)
    manifest["sources"].append({
        **manifest["sources"][0], "source_id": source_id, "title": f"Synthetic {source_id}",
        "source_uri": f"urn:fieldguide:test:{source_id}",
    })
    manifest["files"].append({
        "path": f"content/{name}", "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
        "media_type": media_type, "source_id": source_id,
        "pages": [
            {"index": index, "label": label, "ref": f"p{index}", "risk": "reference"}
            for index, (label, _) in enumerate(book_pages(raw, media_type), 1)
        ],
    })


class MultiFormatIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = make_mixed_source(self.root)
        self.store = PackStore(self.root / "store")
        self.output = self.root / "pages.jsonl"

    def test_combined_index_has_stable_citations_and_digest(self) -> None:
        self.store.install_and_activate(self.source)
        count, digest = build_index(self.store, "synthetic-pack", self.output)
        self.assertEqual(count, 15)
        original = self.output.read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        self.assertEqual([record["extraction_method"] for record in records], [
            *["fb2_text"] * 5, *["epub_text"] * 4,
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
