from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from reportlab.pdfgen import canvas

from fieldguide.ingest import IngestError, build_index
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class PDFIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.store = PackStore(self.root / "store")
        self.output = self.root / "pages.jsonl"

    def _add_pdf(self, texts: list[str], declared_pages: int | None = None) -> None:
        pdf = self.source / "content" / "synthetic.pdf"
        document = canvas.Canvas(str(pdf), invariant=1, pageCompression=0)
        for text in texts:
            if text:
                document.drawString(72, 720, text)
            document.showPage()
        document.save()
        manifest_path = self.source / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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

    def test_image_only_pdf_is_not_silently_indexed(self) -> None:
        self._add_pdf([""])
        self.store.install_and_activate(self.source)
        with self.assertRaisesRegex(IngestError, "no text layer"):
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
