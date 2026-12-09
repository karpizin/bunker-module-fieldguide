from __future__ import annotations

import pathlib
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]


class ManifestContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = yaml.safe_load((ROOT / "module.yaml").read_text(encoding="utf-8"))

    def test_dedicated_dev_manifest_is_enabled_and_offline(self) -> None:
        manifest = self.manifest
        self.assertEqual(manifest["schema_version"], "bunker.module/v1")
        self.assertEqual(manifest["id"], "fieldguide")
        self.assertEqual(manifest["version"], (ROOT / "VERSION").read_text().strip())
        self.assertIs(manifest["enabled"], True)
        self.assertEqual(manifest["network"]["mode"], "offline")

    def test_runtime_routes_match_service(self) -> None:
        manifest = self.manifest
        self.assertEqual(manifest["runtime"]["adapter"], "http-json-v1")
        self.assertEqual(manifest["runtime"]["endpoint_env"], "BUNKER_FIELDGUIDE_URL")
        self.assertEqual(manifest["health"]["ready"], "/health/ready")
        self.assertEqual(manifest["data_plane"], {
            "protocol": "bunker.module.jobs/v1",
            "base_path": "/tools",
            "views": [{"method": "POST", "path": "/search", "required_scopes": ["fieldguide.read"]}],
        })
        self.assertEqual(len(manifest["tools"]), 1)
        tool = manifest["tools"][0]
        self.assertEqual(tool["name"], "fieldguide.capabilities")
        self.assertEqual(tool["invocation"], {"method": "POST", "path": "/tools/capabilities"})
        self.assertEqual(tool["required_scopes"], ["fieldguide.read"])
        self.assertEqual(tool["input_schema"], {"type": "object", "additionalProperties": False})


if __name__ == "__main__":
    unittest.main()
