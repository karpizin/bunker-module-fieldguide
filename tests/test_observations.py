import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from fieldguide.observations import (
    MAX_PHOTOS_PER_OBSERVATION, ObservationError, ObservationStore, PhotoQuotaExceeded, RevisionConflict,
)
from fieldguide.photos import PhotoError


class ObservationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "field#guide.sqlite"
        self.store = ObservationStore(self.database)

    def test_database_is_private_and_records_survive_reopen(self) -> None:
        record = self.store.create(owner="alice", title="Походная заметка", notes="Описание\nНа русском")
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)
        self.assertEqual(record.revision, 1)
        self.assertEqual(record.created_at, record.updated_at)
        self.assertEqual(ObservationStore(self.database).get(record.id, owner="alice"), record)
        self.database.chmod(0o644)
        with self.assertRaisesRegex(ObservationError, "private regular file"):
            ObservationStore(self.database)

    def test_wrong_owner_cannot_read_mutate_delete_or_learn_revision(self) -> None:
        alice = self.store.create(owner="alice", title="Alice's record")
        bob = self.store.create(owner="bob", title="Bob's record")
        self.assertIsNone(self.store.get(alice.id, owner="bob"))
        self.assertEqual(self.store.list(owner="bob"), (bob,))
        for revision in (alice.revision, 99):
            self.assertIsNone(self.store.update(alice.id, owner="bob", revision=revision, title="x", notes=""))
            self.assertFalse(self.store.delete(alice.id, owner="bob", revision=revision))
        self.assertEqual(self.store.get(alice.id, owner="alice"), alice)
        self.assertIsNone(self.store.get(bob.id, owner="alice"))

    def test_conditional_update_and_delete(self) -> None:
        record = self.store.create(owner="alice", title="Original")
        updated = self.store.update(record.id, owner="alice", revision=1, title="New", notes="note")
        self.assertEqual((updated.title, updated.notes, updated.revision), ("New", "note", 2))
        self.assertEqual(updated.created_at, record.created_at)
        with self.assertRaises(RevisionConflict):
            self.store.update(record.id, owner="alice", revision=1, title="stale", notes="")
        with self.assertRaises(RevisionConflict):
            self.store.delete(record.id, owner="alice", revision=1)
        self.assertTrue(self.store.delete(record.id, owner="alice", revision=2))
        self.assertFalse(self.store.delete(record.id, owner="alice", revision=2))
        self.assertIsNone(self.store.get(record.id, owner="alice"))

    def test_concurrent_writers_cannot_both_update_same_revision(self) -> None:
        record = self.store.create(owner="alice", title="Original")

        def change(title):
            try:
                return self.store.update(record.id, owner="alice", revision=1, title=title, notes="")
            except RevisionConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = tuple(workers.map(change, ("Left", "Right")))
        winner, = (result for result in results if result is not None)
        self.assertEqual(winner.revision, 2)
        self.assertEqual(self.store.get(record.id, owner="alice"), winner)

    def test_paged_list_stays_inside_owner_namespace(self) -> None:
        ids = sorted(self.store.create(owner="alice", title="item").id for _ in range(3))
        self.store.create(owner="bob", title="unrelated")
        first = self.store.list(owner="alice", limit=2)
        self.assertEqual([item.id for item in first], ids[:2])
        self.assertEqual([item.id for item in self.store.list(owner="alice", after=first[-1].id)], ids[2:])

    def test_invalid_inputs_are_rejected(self) -> None:
        record = self.store.create(owner="alice", title="Valid")
        cases = (
            lambda: self.store.list(owner=""),
            lambda: self.store.list(owner="alice", limit=101),
            lambda: self.store.list(owner="alice", after="../bad"),
            lambda: self.store.create(owner="alice", title=" "),
            lambda: self.store.create(owner="alice", title="a", notes="x" * 8_001),
            lambda: self.store.delete(record.id, owner="alice", revision=True),
        )
        for operation in cases:
            with self.assertRaises(ObservationError):
                operation()

    @staticmethod
    def photo(color="red") -> bytes:
        data = BytesIO()
        with Image.new("RGB", (24, 12), color) as image:
            image.save(data, "JPEG", comment=b"PRIVATE_COMMENT")
        return data.getvalue()

    def test_multiple_photos_persist_and_inherit_acl(self) -> None:
        alice = self.store.create(owner="alice", title="Alice")
        bob = self.store.create(owner="bob", title="Bob")
        first = self.store.add_photo(alice.id, owner="alice", revision=1, raw=self.photo())
        second = self.store.add_photo(alice.id, owner="alice", revision=2, raw=self.photo("blue"))
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.store.get(alice.id, owner="alice").revision, 3)
        reopened = ObservationStore(self.database)
        self.assertEqual(reopened.list_photos(alice.id, owner="alice"), (first, second))
        self.assertEqual(reopened.list_photos(alice.id, owner="bob"), ())
        self.assertIsNone(reopened.get_photo(alice.id, first.id, owner="bob"))
        self.assertIsNone(reopened.get_photo(bob.id, first.id, owner="bob"))
        with patch("fieldguide.observations.sanitize_photo") as sanitizer:
            self.assertIsNone(reopened.add_photo(alice.id, owner="bob", revision=3, raw=b"invalid"))
            sanitizer.assert_not_called()
        stored = reopened.get_photo(alice.id, first.id, owner="alice")
        self.assertEqual(stored.info, first)
        self.assertEqual(first.size_bytes, len(stored.jpeg))
        self.assertNotIn(b"PRIVATE_COMMENT", stored.jpeg)
        with Image.open(BytesIO(stored.jpeg)) as image:
            self.assertEqual(image.size, (24, 12))
            self.assertNotIn("comment", image.info)
        self.assertTrue(reopened.delete(alice.id, owner="alice", revision=3))
        self.assertEqual(reopened.list_photos(alice.id, owner="alice"), ())
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM observation_photos").fetchone(), (0,))

    def test_attachment_limit_and_bad_photo_do_not_consume_revisions(self) -> None:
        record = self.store.create(owner="alice", title="Photos")
        raw = self.photo()
        with self.assertRaises(PhotoError):
            self.store.add_photo(record.id, owner="alice", revision=1, raw=b"bad")
        with patch("fieldguide.observations.MAX_PHOTO_BYTES_PER_OBSERVATION", 1):
            with self.assertRaises(PhotoQuotaExceeded):
                self.store.add_photo(record.id, owner="alice", revision=1, raw=raw)
        for revision in range(1, MAX_PHOTOS_PER_OBSERVATION + 1):
            self.assertIsNotNone(self.store.add_photo(record.id, owner="alice", revision=revision, raw=raw))
        latest = MAX_PHOTOS_PER_OBSERVATION + 1
        with self.assertRaises(PhotoQuotaExceeded):
            self.store.add_photo(record.id, owner="alice", revision=latest, raw=raw)
        self.assertEqual(self.store.get(record.id, owner="alice").revision, latest)
        self.assertEqual(len(self.store.list_photos(record.id, owner="alice")), MAX_PHOTOS_PER_OBSERVATION)

    def test_concurrent_uploads_cannot_share_the_same_revision(self) -> None:
        record = self.store.create(owner="alice", title="Photos")
        raw = self.photo()

        def add():
            try:
                return self.store.add_photo(record.id, owner="alice", revision=1, raw=raw)
            except RevisionConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            submitted = (workers.submit(add), workers.submit(add))
            winner, = (photo for task in submitted if (photo := task.result()) is not None)
        self.assertEqual(self.store.list_photos(record.id, owner="alice"), (winner,))

    def test_adding_photo_table_preserves_existing_notes(self) -> None:
        record = self.store.create(owner="alice", title="Before photos")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE observation_photos")
        upgraded = ObservationStore(self.database)
        self.assertEqual(upgraded.get(record.id, owner="alice"), record)
        self.assertIsNotNone(upgraded.add_photo(record.id, owner="alice", revision=1, raw=self.photo()))
