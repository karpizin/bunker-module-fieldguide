import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fieldguide.research import index_extracts, locations


class ResearchTests(unittest.TestCase):
    def test_raw_text_index_does_not_return_original_body(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        extra = root / "new"
        extra.mkdir()
        old = root / "book.jsonl"
        ready = '{"ref":"p3","text":"Лесной ручей по весне"}\n{"ref":"p4","text":""}\n'
        old.write_text(ready, encoding="utf-8")
        (extra / "new.jsonl").write_text('{"ref":"p7","text":"Сухой резерв"}\n', encoding="utf-8")
        with closing(sqlite3.connect(":memory:")) as db:
            metadata = index_extracts(db, (root, extra))
            self.assertEqual(metadata["research_documents"], "2")
            self.assertEqual(metadata["research_records"], "3")
            self.assertEqual(metadata["research_searchable"], "2")
            location, = locations(db, "лесной ручей", 4)
            self.assertEqual(location, {"file": "book.jsonl", "line": 1, "locator": "p3",
                                        "sha256": hashlib.sha256(ready.encode()).hexdigest()})
            self.assertEqual(db.execute("SELECT body FROM research_terms ORDER BY rowid").fetchall(), [(None,), (None,)])
            self.assertEqual(locations(db, 'несовпадение " OR +', 4), [])
            self.assertNotIn("по весне", json.dumps(location, ensure_ascii=False))
            with self.assertRaisesRegex(ValueError, "expected a research query"):
                locations(db, '"', 2)

    def test_bad_formats_and_duplicate_names_fail_closed(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "book.jsonl"
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaisesRegex(ValueError, "directory must contain"):
                index_extracts(db, (root,))
            path.write_text('{"ref":"p1","text":17}\n')
            with self.assertRaisesRegex(ValueError, "unique filenames"):
                index_extracts(db, (root, root))
            with self.assertRaisesRegex(ValueError, "invalid research extract record"):
                index_extracts(db, (root,))
