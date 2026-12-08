import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from fieldguide.app import FieldGuideServer, Settings

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = run_path(str(ROOT / "scripts/offline-bundle.py"))
PACK = Path(os.environ.get("FIELDGUIDE_TEST_CAMP_PACK", str(ROOT / "pilot/camp-basics"))).absolute()
IMAGE_ID = "sha256:" + "a" * 64
IMAGE_INFO = {"Id": IMAGE_ID, "Os": "linux", "Architecture": "arm64"}


class OfflineBundleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "bundle"
        namespace = BUNDLE["export"].__globals__
        self.inspect = self.enterContext(patch.dict(namespace, {"image_info": self.image_info}))
        self.command = self.enterContext(patch.object(subprocess, "run", side_effect=self.run_docker))
        self.check_output = self.enterContext(patch.object(subprocess, "check_output"))
        self.check_output.side_effect = ("linux/arm64\n", "")

    @staticmethod
    def image_info(_):
        return IMAGE_INFO

    @staticmethod
    def run_docker(args, **kwargs):
        if args[:3] == ["docker", "image", "save"]:
            Path(args[4]).write_bytes(b"test image archive")
        return subprocess.CompletedProcess(args, 0)

    def test_runtime_only_bundle_remains_compatible(self):
        BUNDLE["export"]("image", self.path)
        manifest = json.loads((self.path / "manifest.json").read_bytes())
        self.assertEqual(manifest["schema"], BUNDLE["SCHEMA"])
        self.assertEqual(set(p.name for p in self.path.iterdir()), {"manifest.json", "fieldguide-image.tar"})
        BUNDLE["verify"](self.path, require_absent=True)
        self.assertEqual(self.command.call_args.args[0], ["bash", str(BUNDLE["SMOKE"]), IMAGE_ID])

    def test_paired_bundle_requires_explicit_mode_and_mounts_verified_pack(self):
        BUNDLE["export"]("image", self.path, internal_pack=PACK)
        descriptor, _ = BUNDLE["pack_descriptor"](PACK)
        manifest = json.loads((self.path / "manifest.json").read_bytes())
        self.assertEqual(manifest["schema"], BUNDLE["PILOT_SCHEMA"])
        self.assertEqual(manifest["internal_pack"], descriptor)
        self.command.reset_mock()
        with self.assertRaisesRegex(ValueError, "--internal-pilot"):
            BUNDLE["verify"](self.path, require_absent=True)
        self.command.assert_not_called()
        BUNDLE["verify"](self.path, require_absent=True, internal_pilot=True)
        self.assertEqual(self.command.call_args.args[0], [
            "bash", str(BUNDLE["SMOKE"]), IMAGE_ID, str(self.path / "internal-pack"),
        ])

    def test_bad_pack_pin_prevents_docker_load(self):
        BUNDLE["export"]("image", self.path, internal_pack=PACK)
        manifest_path = self.path / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["internal_pack"]["version"] = "9.9.9"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.command.reset_mock()
        with self.assertRaisesRegex(ValueError, "pin mismatch"):
            BUNDLE["verify"](self.path, require_absent=True, internal_pilot=True)
        self.command.assert_not_called()
        self.check_output.assert_not_called()

    def test_corrupted_image_or_corpus_prevents_import(self):
        BUNDLE["export"]("image", self.path, internal_pack=PACK)
        self.command.reset_mock()
        image = self.path / "fieldguide-image.tar"
        image.write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "image archive SHA-256 mismatch"):
            BUNDLE["verify"](self.path, require_absent=True, internal_pilot=True)
        cards = self.path / "internal-pack/content/cards.md"
        cards.write_bytes(cards.read_bytes() + b"!")
        with self.assertRaisesRegex(ValueError, "size mismatch"):
            BUNDLE["verify"](self.path, require_absent=True, internal_pilot=True)
        self.command.assert_not_called()
        self.check_output.assert_not_called()

    def test_rejects_non_pilot_before_image_save(self):
        with self.assertRaisesRegex(ValueError, "pinned internal camp-basics"):
            BUNDLE["export"]("image", self.path, internal_pack=ROOT / "fixtures/synthetic-pack")
        self.command.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_clean_import_refuses_already_present_image(self):
        BUNDLE["export"]("image", self.path, internal_pack=PACK)
        self.command.reset_mock()
        self.check_output.side_effect = ("linux/arm64\n", IMAGE_ID + "\n")
        with self.assertRaisesRegex(ValueError, "image already exists"):
            BUNDLE["verify"](self.path, require_absent=True, internal_pilot=True)
        self.command.assert_not_called()


class OfflineHTTPProbeTests(unittest.TestCase):
    def probe(self, pack):
        key = bytes(range(32))
        with FieldGuideServer(("127.0.0.1", 0), Settings("127.0.0.1", 0, key, pack)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                env = dict(os.environ,
                           BUNKER_MODULE_SIGNING_KEY=base64.urlsafe_b64encode(key).rstrip(b"=").decode(),
                           FIELDGUIDE_PILOT_REFERENCE_PACK=str(pack) if pack is not None else "",
                           FIELDGUIDE_SMOKE_PORT=str(server.server_port))
                process = subprocess.run(
                    [sys.executable, "-B", "-"], input=(ROOT / "scripts/offline-http-smoke.py").read_text(),
                    capture_output=True, text=True, env=env, cwd=ROOT, timeout=10,
                )
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(process.returncode, 0, process.stderr)
        return process.stdout

    def test_default_does_not_offer_search_or_journal(self):
        self.assertIn("pilot disabled", self.probe(None))

    def test_paired_probe_checks_eight_citations_and_two_users(self):
        output = self.probe(PACK)
        self.assertIn("camp-basics-pilot@0.3.0, 8 citations, two signed users", output)
