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
from fieldguide.source_notes import MAX_CHARS, draft, fragments, main, run, verified_records
from test_library import FIXTURE, MODEL_DIGEST, TestInference


class DraftProvider(TestInference):
    calls = 0
    stop_at = 0

    def check_model(self, model, digest):
        super().check_model("embed:test" if model == "chat:test" else model, digest)

    def _json(self, path, payload, timeout):
        self.calls += 1
        if self.calls == self.stop_at:
            raise InferenceError("interrupted")
        body = json.loads(payload["messages"][1]["content"])["источник"]
        measurement = "15" in body
        return {"model": "chat:test", "done": True, "done_reason": "stop", "message": {"content": json.dumps({
            "тема": "Тема", "пункты": [{"факт": "Для первого указан диапазон 15 км." if measurement else "Второй фрагмент.",
                                       "опора": "15 kilometres" if measurement else body}], "сверка": "",
        })}}


class SourceNotesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.extracts = self.root / "extracts"
        self.extracts.mkdir()
        self.open_text = self.extracts / "open.jsonl"
        self.open_text.write_text('\n'.join(json.dumps({"ref": f"p{i}", "text": text}) for i, text in enumerate(
            ("15 kilometres 27 metres", "Second passage", ""), 1)))
        (self.extracts / "other.jsonl").write_text('{"ref":"p1","text":"Raw restricted content"}')
        manifest = self.root / "manifest.json"
        document = json.loads(FIXTURE.read_bytes())
        document["distribution"] = "internal"
        manifest.write_text(json.dumps(document))
        self.archive = self.root / "archive.sqlite3"
        self.notes = self.root / "notes.sqlite3"
        self.provider = DraftProvider()
        self.pin = build_library(manifest, file_sha256(manifest), self.archive, "embed:test", MODEL_DIGEST, 2,
                                 self.provider, allow_internal=True, research_dirs=(self.extracts,))
        self.library = LibrarySearch.load(self.archive, self.pin, self.provider, None, allow_internal=True)
        self.editions = {self.open_text.name: {"sha256": file_sha256(self.open_text), "title": "Test edition",
                         "basis": "Test permission", "scope": "Text only", "source": "https://example.com"}}
        self.events = []

    def prepare(self, editions=None):
        return run(self.library, (self.extracts,), self.notes, editions or self.editions, "chat:test", MODEL_DIGEST,
                   progress=self.events.append)

    def test_restart_resumes_after_first_note_and_accounts_for_every_source(self):
        self.provider.stop_at = 2
        with self.assertRaisesRegex(InferenceError, "interrupted"):
            self.prepare()
        self.assertEqual(self.prepare()["drafts"], 2)
        self.assertEqual(self.provider.calls, 3)
        self.assertEqual(self.prepare()["pending_factual_sources"], 1)
        self.assertEqual(self.provider.calls, 3)
        with closing(sqlite3.connect(self.notes)) as db:
            self.assertEqual(db.execute("SELECT line,unmatched_numbers FROM notes ORDER BY line").fetchall(),
                             [(1, '["27"]'), (2, "[]")])
            self.assertEqual(db.execute("SELECT lane FROM sources WHERE name='other.jsonl'").fetchone(),
                             ("fact_research_required",))
        self.assertNotIn(b"Raw restricted content", self.notes.read_bytes())
        self.assertEqual(self.events[0]["empty"], [{"line": 3, "ref": "p3"}])
        self.editions[self.open_text.name]["basis"] = "Changed scope"
        with self.assertRaisesRegex(ValueError, "checkpoint belongs"):
            self.prepare()

    def test_mismatched_pins_and_locations_never_reach_model(self):
        edition = self.editions[self.open_text.name]
        correct = edition["sha256"]
        edition["sha256"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "match archive"):
            self.prepare()
        edition["sha256"] = correct
        path = self.open_text
        source = (path.name, correct, path.stat().st_size, 3, 2)
        with self.assertRaisesRegex(ValueError, "record map differs"):
            verified_records(source, [path], {1: "p9"})
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "no extract matches archive pin"):
            self.prepare()
        self.assertEqual(self.provider.calls, 0)

    def test_cli_uses_pinned_inputs(self):
        editions_path = self.root / "editions.json"
        editions_path.write_text(json.dumps(self.editions))
        args = ["source_notes", "--database", str(self.archive), "--database-sha256", self.pin,
                "--extract-root", str(self.extracts), "--output", str(self.notes), "--edition-list", str(editions_path),
                "--model", "chat:test", "--model-digest", MODEL_DIGEST]
        with patch("sys.argv", args), patch("fieldguide.source_notes.Ollama", return_value=self.provider), \
                patch("sys.stdout", new_callable=StringIO) as stdout:
            main()
        self.assertEqual(json.loads(stdout.getvalue().splitlines()[-1])["state"], "draft_batch_complete")

    def test_rejects_truncated_and_wrong_language_notes(self):
        reply = {"model": "chat:test", "done": True, "done_reason": "stop", "message": {"content": json.dumps({
            "тема": "Topic", "пункты": [{"факт": "English only", "опора": "One test passage"}], "сверка": "",
        })}}
        with patch.object(self.provider, "_json", return_value=reply):
            with self.assertRaisesRegex(InferenceError, "invalid editorial"):
                draft(self.provider, "chat:test", "p1", "One test passage")
            reply["done_reason"] = "length"
            with self.assertRaisesRegex(InferenceError, "invalid editorial"):
                draft(self.provider, "chat:test", "p1", "One test passage")

    def test_rejects_wrong_passage_and_invented_numbers(self):
        row = {"факт": "Указано 65 метров", "опора": "Test passage measures 15 metres"}
        with patch.object(self.provider, "_json", side_effect=lambda *args: {
            "model": "chat:test", "done": True, "done_reason": "stop", "message": {"content": json.dumps({
                "тема": "Измерение", "пункты": [row], "сверка": "",
             })},
        }):
            with self.assertRaisesRegex(InferenceError, "invalid editorial"):
                draft(self.provider, "chat:test", "p1", row["опора"])
            row["факт"] = "Указано 15 метров"
            with self.assertRaisesRegex(InferenceError, "invalid editorial"):
                draft(self.provider, "chat:test", "p1", "This source does not contain that passage.")
            _, notes, _, _, anchors = draft(self.provider, "chat:test", "p1", row["опора"])
            self.assertEqual(notes, "Указано 15 метров")
            self.assertEqual(len(json.loads(anchors)[0]), 64)

    def test_split_does_not_drop_text(self):
        sample = " ".join(f"item-{i}" for i in range(600))
        self.assertEqual(" ".join(fragments(sample)), sample)
        self.assertEqual(list(fragments("x" * (MAX_CHARS + 2))), ["x" * MAX_CHARS, "xx"])
        self.assertEqual(list(fragments("\n  ")), [])
