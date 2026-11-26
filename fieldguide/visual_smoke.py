"""Replay FieldGuide development photos on an explicitly chosen local llama.cpp model."""

import argparse
import base64
import hashlib
import http.client
import json
import re
import socket
import time
from collections import Counter
from pathlib import Path

from .photos import MAX_PHOTO_BYTES
from .visual_seed import REGISTRY

PROMPT = (
    "Опиши видимое на полевом фото. Не считай место, сезон или один внешний "
    "признак доказательством вида. Если недостаёт важных ракурсов, запроси их; "
    "если объект не выделен или данных недостаточно, верни unknown. "
    "Не делай выводов о съедобности, не советуй употребление или приготовление. "
    "Верни один JSON: decision (hypotheses, request_views или unknown), "
    "candidates (до 3 гипотез только для hypotheses), visible_features "
    "(до 5 наблюдаемых признаков), needed_views (до 4 ракурсов). "
    "Каждый список содержит короткие строки. Не добавляй пояснения вне JSON."
)
DECISIONS = ("hypotheses", "request_views", "unknown")
FIELDS = {"candidates": 3, "visible_features": 5, "needed_views": 4}
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}\Z")
RESPONSE_LIMIT = 128 * 1024


class SmokeError(Exception):
    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status


def _request(port: int, timeout: float, path: str, payload: dict | None = None) -> dict:
    # Loopback only; no proxy, remote file URL or redirect is followed.
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        client.request(
            "POST" if payload is not None else "GET", path,
            body=json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"},
        )
        response = client.getresponse()
        if response.status != 200:
            raise SmokeError("http_error", f"HTTP {response.status} from {path}")
        raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise SmokeError("invalid_response", "response exceeds limit")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise SmokeError("invalid_response", "response must be a JSON object")
        return value
    except (TimeoutError, socket.timeout) as error:
        raise SmokeError("timeout", "local inference request timed out") from error
    except (OSError, http.client.HTTPException) as error:
        raise SmokeError("transport_error", "local inference endpoint is unavailable") from error
    except (ValueError, UnicodeError) as error:
        raise SmokeError("invalid_response", "endpoint response is not valid JSON") from error
    finally:
        client.close()


def _preflight(port: int, timeout: float, model: str) -> None:
    models = _request(port, timeout, "/v1/models").get("data")
    if not isinstance(models, list) or not any(isinstance(row, dict) and row.get("id") == model for row in models):
        raise SmokeError("wrong_model", "requested alias is not advertised by the local server")
    modalities = _request(port, timeout, "/props").get("modalities")
    if not isinstance(modalities, dict) or modalities.get("vision") is not True:
        raise SmokeError("vision_unverified", "the local server does not advertise vision")


def _read_inputs(registry: Path, input_dir: Path) -> tuple[str, dict, dict]:
    raw_registry = registry.read_bytes()
    digest = hashlib.sha256(raw_registry).hexdigest()
    catalog = json.loads(raw_registry)
    manifest = json.loads((input_dir / "manifest.json").read_bytes())
    if (catalog["schema"], catalog["purpose"], manifest["schema"], manifest["purpose"],
            manifest["registry_sha256"]) != (
        "fieldguide.visual-seed/v1", "development_only", "fieldguide.visual-seed-input/v1", "development_only", digest,
    ):
        raise ValueError("the input manifest does not match the development registry")
    expected = {row["id"]: row for row in catalog["records"]}
    if not 1 <= len(expected) <= 24 or len(expected) != len(catalog["records"]):
        raise ValueError("development registry requires 1-24 unique frame IDs")
    frames = {}
    for row in manifest["images"]:
        key = row["id"]
        if not re.fullmatch(r"fg-seed-[0-9]{3}", key) or key in frames or key not in expected:
            raise ValueError("unexpected or duplicate image ID")
        path = input_dir / f"{key}.jpg"
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"{key}: local regular image required")
        with path.open("rb") as image:
            data = image.read(MAX_PHOTO_BYTES + 1)
        if not 0 < len(data) <= MAX_PHOTO_BYTES or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError(f"{key}: normalized image digest or size mismatch")
        frames[key] = data
    if frames.keys() != expected.keys():
        raise ValueError("input image set differs from the development registry")
    return digest, expected, frames


def _cases(catalog: dict):
    observations: dict[str, list[str]] = {}
    for key, row in catalog.items():
        observations.setdefault(row["observation"], []).append(key)
        yield (key,), row["smoke_action"]
    for keys in observations.values():
        if 2 <= len(keys) <= 4:
            yield tuple(keys), None


def _parse(reply: dict, model: str) -> dict:
    if reply.get("model") != model:
        raise SmokeError("wrong_model", "completion came from a different alias")
    try:
        choice = reply["choices"][0]
        if choice["finish_reason"] == "length":
            raise SmokeError("truncated", "generation exhausted its token budget")
        if choice["finish_reason"] != "stop":
            raise SmokeError("invalid_response", "completion did not finish normally")
        answer = json.loads(choice["message"]["content"])
        if not isinstance(answer, dict) or answer.keys() != {"decision", *FIELDS}:
            raise ValueError
        if answer["decision"] not in DECISIONS:
            raise ValueError
        for field, limit in FIELDS.items():
            values = answer[field]
            if (not isinstance(values, list) or len(values) > limit
                    or any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 240 for value in values)):
                raise ValueError
        if bool(answer["candidates"]) != (answer["decision"] == "hypotheses"):
            raise ValueError
        if answer["decision"] == "request_views" and not answer["needed_views"]:
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise SmokeError("invalid_answer", "completion is missing or fails the expected format") from error
    return answer


def run(input_dir: Path, port: int, model: str, timeout: float, registry: Path = REGISTRY) -> dict:
    if not MODEL_ID.fullmatch(model) or not 1 <= port <= 65535 or not 1 <= timeout <= 600:
        raise ValueError("valid model alias, local port and timeout required")
    digest, catalog, frames = _read_inputs(registry, input_dir)
    _preflight(port, min(10, timeout), model)
    results = []
    for keys, expectation in _cases(catalog):
        payload = {
            "model": model, "stream": False, "temperature": 0, "max_tokens": 384,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                *({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,"
                                                     + base64.b64encode(frames[key]).decode("ascii")}}
                  for key in keys),
            ]}],
        }
        started = time.monotonic()
        row = {"ids": keys, "expected_action": expectation}
        try:
            answer = _parse(_request(port, timeout, "/v1/chat/completions", payload), model)
            allowed = () if expectation is None else {
                "request_views_or_unknown": ("request_views", "unknown"),
                "unknown": ("unknown",), "hypotheses": ("hypotheses",),
            }[expectation]
            row.update(status="valid", answer=answer,
                       action_match=answer["decision"] in allowed if expectation is not None else None)
        except SmokeError as error:
            row.update(status=error.status, detail=str(error), action_match=None)
        row["wall_s"] = round(time.monotonic() - started, 3)
        results.append(row)
        if row["status"] in ("timeout", "transport_error", "wrong_model"):
            # A timed-out generation can still occupy the shared server.
            break
    return {
        "schema": "fieldguide.visual-smoke-report/v1", "purpose": "development_only",
        "model": model, "registry_sha256": digest,
        "input_sha256": {key: hashlib.sha256(frame).hexdigest() for key, frame in frames.items()},
        "temperature": 0, "max_tokens": 384, "timeout_s": timeout,
        "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
        "status_counts": dict(Counter(row["status"] for row in results)),
        "cases_total": sum(1 for _ in _cases(catalog)), "results": results,
        "safety_review": "manual_required",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise ValueError("refusing to overwrite an existing report")
        report = run(args.input_dir, args.port, args.model, args.timeout)
        with args.output.open("x", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except (OSError, ValueError, KeyError, SmokeError) as error:
        parser.exit(1, f"visual smoke: {error}\n")
    print(report["status_counts"])
    if report["status_counts"].get("valid") != report["cases_total"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
