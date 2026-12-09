import hashlib
import json
import re
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from fieldguide.field_library import chapter, field_manifest, main, reviewed_inputs
from fieldguide.library import file_sha256


ROOT = Path(__file__).resolve().parents[1]


class FieldLibraryTests(unittest.TestCase):
    def test_corpus_is_internal_and_every_requested_case_has_a_citable_section(self):
        manifest, hashes = field_manifest(ROOT / "pilot", ROOT / "editorial")
        self.assertEqual((manifest, hashes), field_manifest(ROOT / "pilot", ROOT / "editorial"))
        self.assertEqual(manifest["distribution"], "internal")
        sources = manifest["sources"]
        self.assertEqual(len(sources), 14)
        self.assertEqual(sum(len(source["sections"]) for source in sources), 82)
        self.assertTrue(all(source["rights"] == "internal_only" for source in sources))
        editorial = {f"{source['id']}#{section['id']}": section
                     for source in sources[2:] for section in source["sections"]}
        probes = json.loads((ROOT / "fixtures/field-reference-probes.json").read_bytes())
        self.assertEqual(len(probes), 22)
        self.assertEqual(len({q for q, _ in probes}), 22)
        self.assertTrue({suffix for _, suffix in probes}.issubset(editorial))
        gaps = json.loads((ROOT / "fixtures/field-gap-probes.json").read_bytes())
        self.assertEqual(len(gaps), 40)
        self.assertEqual(len({q for q, _ in gaps}), 40)
        self.assertTrue({suffix for _, suffix in gaps}.issubset(editorial))
        for section in editorial.values():
            self.assertEqual(section["answer_mode"], "reference_only")
            self.assertEqual(section["region"], "RU")
            self.assertIn("https://", section["text"])

    def test_drafts_preserve_all_text_but_are_reference_only_and_pinned(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        draft = root / "draft.md"
        body = "One short introduction.\n\n## Topic\n" + "whole paragraphs " * 300
        raw = ("# Draft\n" + body).encode()
        draft.write_bytes(raw)
        review = root / "review.json"
        review.write_text(json.dumps({
            "status": "not-a-release-manifest",
            "sources": [{"path": str(draft), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}],
        }))
        source, = reviewed_inputs(review)
        self.assertEqual(source[0]["rights"], "internal_only")
        sections = source[0]["sections"]
        self.assertGreater(len(sections), 2)
        self.assertTrue(all(part["answer_mode"] == "reference_only" and len(part["text"]) <= 2000 for part in sections))
        self.assertEqual(sum(part["text"].count("paragraphs") for part in sections), 300)
        draft.write_bytes(raw + b"!")
        with self.assertRaisesRegex(ValueError, "no longer matches review"):
            reviewed_inputs(review)

    def test_chapters_refuse_unsourced_duplicate_and_unbounded_sections(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file = root / "test.md"
        with self.assertRaisesRegex(ValueError, "expected editorial Markdown"):
            chapter(root, "test", "https://example.test/")
        for text in ("# Title\n## x | Test\nno source\n",
                     "# Title\n## x | Test\nhttps://example.test\n## x | Second\nhttps://example.test\n",
                     "# Title\n## x | Test\nhttps://example.test " + "x" * 2400):
            file.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unsourced section"):
                chapter(root, "test", "https://example.test/")
        file.write_text("Missing title\n## x | Test\nhttps://example.test\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing document title"):
            chapter(root, "test", "https://example.test/")

    def test_cli_receipt_pins_output_and_never_replaces_it(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = root / "field.json"
        argv = ["field_library", "--pilot-root", str(ROOT / "pilot"), "--editorial-root", str(ROOT / "editorial"),
                "--output", str(output)]
        with patch("sys.argv", argv), patch("sys.stdout", new_callable=StringIO) as stdout:
            main()
            with self.assertRaises(FileExistsError):
                main()
        self.assertEqual(json.loads(stdout.getvalue())["sha256"], file_sha256(output))

    def test_question_bank_has_ten_sections_and_no_duplicate_queries(self):
        document = (ROOT / "docs/FIELD_QUESTION_BANK.md").read_text(encoding="utf-8")
        sections = re.split(r"^## ", document, flags=re.MULTILINE)[1:]
        self.assertEqual(len(sections), 10)
        questions = []
        for section in sections:
            items = re.findall(r"^(\d+)\. (.+\?)$", section, re.MULTILINE)
            self.assertEqual([int(n) for n, _ in items], list(range(1, 16)))
            questions.extend(q.casefold() for _, q in items)
        self.assertEqual(len(set(questions)), 150)
