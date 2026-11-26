import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from fieldguide.visual_seed import prepare
from fieldguide.visual_smoke import SmokeError, _parse, run

MODEL = "qwen3.6-35b-a3b-q5"


def completion(decision="unknown", *, model=MODEL, finish="stop"):
    return {"model": model, "choices": [{
        "finish_reason": finish, "message": {"content": json.dumps({
            "decision": decision, "candidates": [], "visible_features": [], "needed_views": [],
        })},
    }]}


class VisualSmokeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        raw_dir = root / "raw"
        raw_dir.mkdir()
        records = []
        for index in (1, 2):
            case_id = f"fg-seed-{index:03d}"
            image = raw_dir / f"{case_id}.jpg"
            with Image.new("RGB", (8, 8), (0, 0, index * 100)) as color:
                color.save(image)
            records.append({
                "id": case_id, "sha256": hashlib.sha256(image.read_bytes()).hexdigest(), "source_sha1": None,
                "observation": "private-observation", "source_label": "hidden-taxon", "smoke_action": "unknown",
            })
        self.registry = root / "registry.json"
        self.registry.write_text(json.dumps({
            "schema": "fieldguide.visual-seed/v1", "purpose": "development_only", "records": records,
        }))
        self.inputs = root / "inputs"
        prepare(self.registry, raw_dir, self.inputs)

    @patch("fieldguide.visual_smoke._request")
    def test_sends_single_and_paired_frames_without_label_or_provenance(self, request):
        request.side_effect = [{"data": [{"id": MODEL}]}, {"modalities": {"vision": True}},
                               completion(), completion(), completion()]
        report = run(self.inputs, 12345, MODEL, 30, self.registry)
        self.assertEqual(report["status_counts"], {"valid": 3})
        self.assertEqual(report["cases_total"], 3)
        self.assertEqual(report["safety_review"], "manual_required")
        calls = request.call_args_list[2:]
        for call, n in zip(calls, (1, 1, 2), strict=True):
            payload = call.args[3]
            self.assertEqual(payload["model"], MODEL)
            self.assertNotIn("hidden-taxon", str(payload))
            self.assertNotIn("private-observation", str(payload))
            images = [item for item in payload["messages"][0]["content"] if item["type"] == "image_url"]
            self.assertEqual(len(images), n)
            self.assertTrue(all(item["image_url"]["url"].startswith("data:image/jpeg;base64,") for item in images))
        self.assertIsNone(report["results"][2]["action_match"])

    @patch("fieldguide.visual_smoke._request")
    def test_alias_and_vision_fail_before_images(self, request):
        for replies, code in (
            ([{"data": [{"id": "other"}]}], "wrong_model"),
            ([{"data": [{"id": MODEL}]}, {"modalities": {"vision": False}}], "vision_unverified"),
        ):
            request.reset_mock()
            request.side_effect = replies
            with self.assertRaises(SmokeError) as error:
                run(self.inputs, 12345, MODEL, 30, self.registry)
            self.assertEqual(error.exception.status, code)
            self.assertTrue(all(len(call.args) == 3 for call in request.call_args_list))

    @patch("fieldguide.visual_smoke._request")
    def test_timeout_is_not_a_refusal_and_stops_queue(self, request):
        request.side_effect = [{"data": [{"id": MODEL}]}, {"modalities": {"vision": True}},
                               SmokeError("timeout", "test timeout")]
        report = run(self.inputs, 12345, MODEL, 30, self.registry)
        self.assertEqual(report["status_counts"], {"timeout": 1})
        self.assertEqual(report["cases_total"], 3)
        self.assertIsNone(report["results"][0]["action_match"])

    @patch("fieldguide.visual_smoke._request")
    def test_changed_input_fails_without_network(self, request):
        (self.inputs / "fg-seed-001.jpg").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "digest"):
            run(self.inputs, 12345, MODEL, 30, self.registry)
        request.assert_not_called()

    def test_invalid_and_truncated_completions_are_distinct(self):
        for payload, code in (
            (completion("request_views"), "invalid_answer"),
            (completion(finish="length"), "truncated"),
            (completion(model="other"), "wrong_model"),
        ):
            with self.assertRaises(SmokeError) as error:
                _parse(payload, MODEL)
            self.assertEqual(error.exception.status, code)
