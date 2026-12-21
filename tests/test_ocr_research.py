import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fieldguide.library import file_sha256


SPEC = importlib.util.spec_from_file_location("ocr_research", Path(__file__).resolve().parents[1] / "scripts/ocr-research.py")
ocr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ocr)


class ResearchOcrTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = self.root / "source.djvu"
        original.write_bytes(b"first pinned input")
        self.source = {"id": "book-1", "kind": "djvu", "path": str(original), "bytes": original.stat().st_size,
                       "sha256": file_sha256(original), "segments": 2, "missing_native_refs": ["p1", "p2"]}
        self.output = self.root / "output"
        self.output.mkdir()
        self.previous = self.root / "earlier"
        self.previous.mkdir()

    def test_retry_skips_pinned_pages_including_blank_and_retries_failed_page(self):
        def first_attempt(command, **kwargs):
            if "-page=2" in command:
                raise subprocess.TimeoutExpired(command, 1)
            return subprocess.CompletedProcess(command, 0, stdout=b"" if "tesseract" in command else b"test image")

        old = {"id": "book-1", "ref": "p1", "text": "Unpinned notes"}
        (self.previous / "book-1-p1.json").write_text(json.dumps(old))
        with patch.object(ocr.subprocess, "run", side_effect=first_attempt):
            report = ocr.recognize(self.source, self.previous, self.output)
        self.assertEqual(report["status"], "ocr_incomplete")
        self.assertEqual(report["new_pages"], 1)
        self.assertEqual(report["failed_pages"][0]["ref"], "p2")
        blank = json.loads((self.output / "book-1-p1.json").read_text())
        self.assertEqual(blank["status"], "no_ocr_text")
        self.assertEqual(blank["source_sha256"], self.source["sha256"])

        with patch.object(ocr.subprocess, "run", side_effect=lambda args, **kwargs:
                          subprocess.CompletedProcess(args, 0, stdout=b"recovered")) as renderer:
            report = ocr.recognize(self.source, self.previous, self.output)
        self.assertIn("-page=2", renderer.call_args_list[0].args[0])
        self.assertEqual(renderer.call_count, 2)
        self.assertEqual((report["new_pages"], report["reused_pages"], report["pages_with_text"]), (1, 1, 1))

    def test_rejects_changed_original_or_conflicting_checkpoint(self):
        path = self.output / "book-1-p1.json"
        path.write_text(json.dumps({"id": "book-1", "ref": "p1", "source_sha256": "b" * 64, "text": "old"}))
        with patch.object(ocr.subprocess, "run") as renderer:
            with self.assertRaisesRegex(ValueError, "existing page does not match"):
                ocr.recognize(self.source, None, self.output)
            Path(self.source["path"]).write_bytes(b"different content")
            with self.assertRaisesRegex(ValueError, "original does not match"):
                ocr.recognize(self.source, None, self.output)
        renderer.assert_not_called()
        self.assertEqual(json.loads(path.read_text())["source_sha256"], "b" * 64)

    def test_pdf_and_djvu_factory_use_bounded_single_page_commands(self):
        original = Path(self.source["path"])
        self.assertIn("-page=2", ocr.page_command(self.source, original, "2"))
        self.assertEqual(ocr.page_command({"kind": "pdf"}, original, "2")[:5], ["pdftoppm", "-f", "2", "-l", "2"])
        with self.assertRaisesRegex(ValueError, "only PDF and DjVu"):
            ocr.page_command({"kind": "docx"}, original, "2")
