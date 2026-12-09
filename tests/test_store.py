from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fieldguide.packs import PackError
from fieldguide.store import PackStore

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic-pack"


class PackStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        shutil.copytree(FIXTURE, self.source)
        self.store = PackStore(self.root / "store")

    def _manifest(self, source: Path) -> dict:
        return json.loads((source / "manifest.json").read_text(encoding="utf-8"))

    def _write_manifest(self, source: Path, manifest: dict) -> None:
        (source / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def _second_version(self) -> Path:
        second = self.root / "source-2"
        shutil.copytree(FIXTURE, second)
        manifest = self._manifest(second)
        manifest["version"] = "0.2.0"
        self._write_manifest(second, manifest)
        return second

    def test_installs_and_activates_verified_copy(self) -> None:
        self.assertIsNone(self.store.get_active("synthetic-pack"))
        result = self.store.install_and_activate(self.source)
        self.assertEqual(result.version, "0.1.0")
        self.assertEqual(result.directory, self.root / "store" / "packs" / "synthetic-pack" / "0.1.0")
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_reinstall_is_idempotent(self) -> None:
        self.store.install_and_activate(self.source)
        self.store.install_and_activate(self.source)
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_bad_source_never_creates_store(self) -> None:
        (self.source / "content" / "synthetic-card.md").write_text("tampered", encoding="utf-8")
        with self.assertRaises(PackError):
            self.store.install_and_activate(self.source)
        self.assertFalse((self.root / "store").exists())

    def test_failed_new_version_preserves_old_pointer(self) -> None:
        self.store.install_and_activate(self.source)
        second = self._second_version()
        (second / "content" / "synthetic-card.md").write_text("tampered", encoding="utf-8")
        with self.assertRaises(PackError):
            self.store.install_and_activate(second)
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_corrupted_copy_cannot_activate(self) -> None:
        self.store.install_and_activate(self.source)
        second = self._second_version()
        original_copytree = shutil.copytree

        def corrupt_after_copy(source, target, *args, **kwargs):
            result = original_copytree(source, target, *args, **kwargs)
            if Path(target).name.startswith(".incoming-"):
                (Path(target) / "content" / "synthetic-card.md").write_text("corrupt", encoding="utf-8")
            return result

        with patch("fieldguide.store.shutil.copytree", side_effect=corrupt_after_copy):
            with self.assertRaises(PackError):
                self.store.install_and_activate(second)
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_failed_pointer_swap_preserves_old_version(self) -> None:
        self.store.install_and_activate(self.source)
        second = self._second_version()
        with patch("fieldguide.store.os.replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                self.store.install_and_activate(second)
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_can_reactivate_verified_older_version(self) -> None:
        self.store.install_and_activate(self.source)
        self.store.install_and_activate(self._second_version())
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.2.0")
        self.store.activate_installed("synthetic-pack", "0.1.0")
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_tampered_installed_content_is_not_active(self) -> None:
        active = self.store.install_and_activate(self.source)
        (active.directory / "content" / "synthetic-card.md").write_text("tampered", encoding="utf-8")
        with self.assertRaises(PackError):
            self.store.get_active("synthetic-pack")
        with self.assertRaises(PackError):
            self.store.activate_installed("synthetic-pack", "0.1.0")

    def test_conflicting_same_version_is_rejected(self) -> None:
        self.store.install_and_activate(self.source)
        changed = self.root / "changed"
        shutil.copytree(FIXTURE, changed)
        content = changed / "content" / "synthetic-card.md"
        content.write_text("a different synthetic fixture", encoding="utf-8")
        manifest = self._manifest(changed)
        manifest["files"][0]["bytes"] = content.stat().st_size
        manifest["files"][0]["sha256"] = hashlib.sha256(content.read_bytes()).hexdigest()
        self._write_manifest(changed, manifest)
        with self.assertRaisesRegex(PackError, "already exists"):
            self.store.install_and_activate(changed)
        self.assertEqual(self.store.get_active("synthetic-pack").version, "0.1.0")

    def test_malformed_pointer_does_not_escape_store(self) -> None:
        self.store.install_and_activate(self.source)
        pointer = self.root / "store" / "active" / "synthetic-pack.json"
        data = json.loads(pointer.read_text(encoding="utf-8"))
        data["version"] = "../../outside"
        pointer.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(PackError):
            self.store.get_active("synthetic-pack")

    def test_active_pointer_rejects_corruption_and_manifest_reformatting(self) -> None:
        active = self.store.install_and_activate(self.source)
        pointer = self.root / "store" / "active" / "synthetic-pack.json"
        original = json.loads(pointer.read_text(encoding="utf-8"))
        for payload, error in ((b"\xff", "pointer is invalid"), (b"{" * 4097, "pointer is too large"),
                               (b"{}", "invalid fields"),
                               (json.dumps({**original, "pack_id": "other-pack"}).encode(), "identity mismatch")):
            with self.subTest(error=error):
                pointer.write_bytes(payload)
                with self.assertRaisesRegex(PackError, error):
                    self.store.get_active("synthetic-pack")
        pointer.write_text(json.dumps(original), encoding="utf-8")
        manifest = active.directory / "manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        with self.assertRaisesRegex(PackError, "manifest was modified"):
            self.store.get_active("synthetic-pack")

    def test_active_pointer_cannot_be_replaced_with_symlink(self) -> None:
        self.store.install_and_activate(self.source)
        pointer = self.root / "store" / "active" / "synthetic-pack.json"
        saved = self.root / "saved-pointer.json"
        pointer.rename(saved)
        pointer.symlink_to(saved)
        with self.assertRaisesRegex(PackError, "pointer is a symlink"):
            self.store.get_active("synthetic-pack")

    def test_store_cannot_be_nested_in_source(self) -> None:
        nested = PackStore(self.source / "data")
        with self.assertRaisesRegex(PackError, "overlap"):
            nested.install_and_activate(self.source)

    def test_cli_installs_and_reports_active_pack(self) -> None:
        store = self.root / "cli-store"
        install = subprocess.run(
            [sys.executable, "-m", "fieldguide.store", "--store", str(store), "install", str(self.source)],
            capture_output=True, text=True, check=True,
        )
        status = subprocess.run(
            [sys.executable, "-m", "fieldguide.store", "--store", str(store), "status", "synthetic-pack"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("synthetic-pack 0.1.0", install.stdout)
        self.assertEqual(status.stdout, install.stdout)


if __name__ == "__main__":
    unittest.main()
