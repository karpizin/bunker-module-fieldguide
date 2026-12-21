from contextlib import closing
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fieldguide.inference import InferenceError
from fieldguide.library import LibrarySearch, build_library, file_sha256
from fieldguide.research_vectors import build, main, semantic, windows
from test_library import FIXTURE, MODEL_DIGEST, TestInference


class Interruptible(TestInference):
    def __init__(self):
        self.embedded = []
        self.stop_after = None

    def embed(self, model, texts, dimension, *, build=False):
        if self.stop_after is not None and len(self.embedded) >= self.stop_after:
            raise InferenceError("interrupted after checkpoint")
        if build:
            self.embedded.extend(texts)
        return super().embed(model, texts, dimension, build=build)


class ResearchVectorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.extracts = root / "extracts"
        self.extracts.mkdir()
        self.first = self.extracts / "first.jsonl"
        self.second = self.extracts / "second.jsonl"
        for path, refs in ((self.first, ("p1", "p2")), (self.second, ("p9", "p10"))):
            records = ({"ref": refs[0], "text": "Длительность сигналов"},
                       {"ref": refs[1], "text": "Способ разметить точку" if path == self.first else ""})
            path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records))
        self.model = Interruptible()
        self.base = root / "initial.sqlite3"
        self.output = root / "vectors.sqlite3"
        self.progress = []
        manifest = root / "manifest.json"
        doc = json.loads(FIXTURE.read_bytes())
        doc["distribution"] = "internal"
        manifest.write_text(json.dumps(doc))
        self.pin = build_library(manifest, file_sha256(manifest), self.base, "embed:test",
                                 MODEL_DIGEST, 2, self.model, allow_internal=True, research_dirs=(self.extracts,))
        self.model.embedded.clear()

    def compile(self):
        return build(self.base, self.pin, self.output, (self.extracts,), self.model,
                     batch_size=1, progress=self.progress.append)

    def test_resume_reuses_completed_vector_and_keeps_every_location(self):
        self.model.stop_after = 1
        with self.assertRaisesRegex(InferenceError, "interrupted"):
            self.compile()
        self.assertFalse(self.output.exists())
        checkpoint = self.output.with_name(self.output.name + ".part")
        self.assertTrue(checkpoint.is_file())
        part = LibrarySearch.load(checkpoint, file_sha256(checkpoint), self.model, None, allow_internal=True)
        with self.assertRaisesRegex(ValueError, "complete private"):
            semantic(part, "Длительность сигналов", 5)
        self.model.stop_after = None
        receipt = self.compile()
        self.assertEqual((receipt["extracts"], receipt["records"], receipt["chunks"], receipt["vectors"]), (2, 3, 3, 2))
        self.assertEqual(self.progress[-2]["vectors"], 1)
        self.assertCountEqual(self.model.embedded, ["Длительность сигналов", "Способ разметить точку"])
        private = LibrarySearch.load(self.output, receipt["sha256"], self.model, None, allow_internal=True)
        hits = semantic(private, "Длительность сигналов", 2)
        self.assertEqual([(row["file"], row["locator"]) for row in hits], [("first.jsonl", "p1"), ("second.jsonl", "p9")])
        self.assertTrue(all(set(hit) == {"file", "line", "locator", "sha256", "chunk", "score"} for hit in hits))
        self.assertEqual(file_sha256(self.base), self.pin)
        with closing(sqlite3.connect(self.base)) as source, private._connect() as target:
            for table in ("sources", "sections", "research_locations"):
                self.assertEqual(source.execute(f"SELECT * FROM {table}").fetchall(),
                                 target.execute(f"SELECT * FROM {table}").fetchall())
        with self.assertRaises(FileExistsError):
            self.compile()

    def test_changed_extract_is_rejected_before_embedding(self):
        self.first.write_text(self.first.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "no extract matches archive pin: first.jsonl"):
            self.compile()
        self.assertEqual(self.model.embedded, [])

    def test_cli_pins_build_and_returns_only_pointers(self):
        make = ["research_vectors", "build", "--database", str(self.base), "--sha256", self.pin,
                "--output", str(self.output), "--extract-root", str(self.extracts)]
        with patch("fieldguide.research_vectors.Ollama", return_value=self.model):
            with patch("sys.argv", make), patch("sys.stdout", new_callable=StringIO) as stdout:
                main()
            receipt = json.loads(stdout.getvalue().splitlines()[-1])
            self.assertEqual(file_sha256(self.output), receipt["sha256"])
            find = ["research_vectors", "search", "--database", str(self.output), "--sha256", receipt["sha256"],
                    "Длительность сигналов", "--limit", "2"]
            with patch("sys.argv", find), patch("sys.stdout", new_callable=StringIO) as stdout:
                main()
            results = json.loads(stdout.getvalue())
        self.assertEqual(results["scope"], "research")
        self.assertEqual(len(results["locations"]), 2)
        self.assertNotIn("Длительность", json.dumps(results, ensure_ascii=False))
        index = LibrarySearch.load(self.output, receipt["sha256"], self.model, None, allow_internal=True)
        for query, limit in (("  ", 5), ("Морзе", 51)):
            with self.assertRaisesRegex(ValueError, "expected a research query"):
                semantic(index, query, limit)

    def test_long_paragraph_has_bounded_overlapping_windows(self):
        text = " ".join(f"слово{i:04d}" for i in range(550))
        parts = list(windows(text))
        self.assertGreater(len(parts), 2)
        self.assertTrue(all(len(part) <= 1800 for part in parts))
        self.assertTrue(parts[0].startswith("слово0000"))
        self.assertTrue(parts[-1].endswith("слово0549"))
        self.assertIn(parts[0].split()[-1], parts[1])
        self.assertEqual(list(windows(" \n\t ")), [])
