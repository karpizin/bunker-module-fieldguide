"""HTTP service for the FieldGuide module."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import ExitStack
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

from .observations import ExportLimitExceeded, ObservationError, ObservationStore
from .pilot_reference import MAX_RESULTS as PILOT_MAX_RESULTS, PilotReference

MODULE_ID = "fieldguide"
MAX_BODY_BYTES = 8192
EXPORT_PATH = "/v1/observations/export"
EXPORT_SCOPE = "fieldguide.export"
SEARCH_PATH = "/tools/search"
READ_SCOPE = "fieldguide.read"


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode_base64url(value: str) -> bytes:
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("invalid token encoding") from exc


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    signing_key: bytes
    observation_db: Path | None = None
    pilot_reference_pack: Path | None = None

    @classmethod
    def from_env(cls) -> Settings:
        encoded_key = os.environ.get("BUNKER_MODULE_SIGNING_KEY", "")
        key = _decode_base64url(encoded_key)
        if len(key) < 32:
            raise ValueError("BUNKER_MODULE_SIGNING_KEY must contain at least 32 bytes")
        host = os.environ.get("FIELDGUIDE_LISTEN_HOST", "127.0.0.1")
        port = int(os.environ.get("FIELDGUIDE_LISTEN_PORT", "8099"))
        if not 0 < port < 65536:
            raise ValueError("FIELDGUIDE_LISTEN_PORT must be between 1 and 65535")
        configured_db = os.environ.get("FIELDGUIDE_OBSERVATION_DB")
        observation_db = Path(configured_db) if configured_db else None
        if observation_db is not None and not observation_db.is_absolute():
            raise ValueError("FIELDGUIDE_OBSERVATION_DB must be an absolute path")
        configured_pack = os.environ.get("FIELDGUIDE_PILOT_REFERENCE_PACK")
        pilot_reference_pack = Path(configured_pack) if configured_pack else None
        if pilot_reference_pack is not None and not pilot_reference_pack.is_absolute():
            raise ValueError("FIELDGUIDE_PILOT_REFERENCE_PACK must be an absolute path")
        return cls(host=host, port=port, signing_key=key, observation_db=observation_db,
                   pilot_reference_pack=pilot_reference_pack)


def verify_token(token: str, signing_key: bytes, required_scope: str) -> dict[str, Any]:
    if not token.isascii():
        raise ValueError("invalid token encoding")
    parts = token.split(".")
    if len(parts) != 3 or any(not part for part in parts):
        raise ValueError("invalid token format")
    header_part, claims_part, signature_part = parts
    try:
        header = json.loads(_decode_base64url(header_part))
        claims = json.loads(_decode_base64url(claims_part))
        signature = _decode_base64url(signature_part)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid token payload") from exc
    if header != {"alg": "HS256", "typ": "JWT"} or not isinstance(claims, dict):
        raise ValueError("unsupported token")
    expected = hmac.new(signing_key, f"{header_part}.{claims_part}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("invalid token signature")
    now = int(time.time())
    if claims.get("iss") != "bunker-core" or claims.get("aud") != MODULE_ID:
        raise ValueError("invalid token issuer or audience")
    if type(claims.get("iat")) is not int or claims["iat"] > now + 30:
        raise ValueError("invalid token issue time")
    if type(claims.get("exp")) is not int or claims["exp"] <= now:
        raise ValueError("token expired")
    if any(not isinstance(claims.get(name), str) or not claims[name] for name in ("sub", "sid", "jti")):
        raise ValueError("token identity is incomplete")
    scopes = claims.get("scp")
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ValueError("invalid token scopes")
    if required_scope not in scopes:
        raise PermissionError("required scope is missing")
    return claims


class FieldGuideServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], settings: Settings):
        self.settings = settings
        self.reference = PilotReference.load(settings.pilot_reference_pack) if settings.pilot_reference_pack else None
        self.journal = ObservationStore(settings.observation_db) if settings.observation_db else None
        self.export_slot = BoundedSemaphore(1)
        super().__init__(address, FieldGuideHandler)


class FieldGuideHandler(BaseHTTPRequestHandler):
    server: FieldGuideServer

    def _respond(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health/ready":
            self._respond(HTTPStatus.OK, {"status": "ready", "module": MODULE_ID})
        elif self.path.partition("?")[0] == EXPORT_PATH and self.server.journal is not None:
            self._export_journal(self.server.journal)
        else:
            self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": "Route not found", "retryable": False}})

    def _authenticate(self, scope: str) -> dict[str, Any] | None:
        values = self.headers.get_all("Authorization", [])
        authorization = values[0] if len(values) == 1 else ""
        if not authorization.lower().startswith("bearer "):
            self._respond(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": {"code": "unauthorized", "message": "Module token required", "retryable": False}})
            return None
        try:
            return verify_token(authorization[7:].strip(), self.server.settings.signing_key, scope)
        except PermissionError:
            self._respond(HTTPStatus.FORBIDDEN, {"ok": False, "error": {"code": "forbidden", "message": "Required scope missing", "retryable": False}})
        except ValueError:
            self._respond(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": {"code": "unauthorized", "message": "Invalid module token", "retryable": False}})
        return None

    def _export_error(self, status: HTTPStatus, code: str, message: str) -> None:
        self._respond(status, {"ok": False, "error": {
            "code": code, "message": message, "retryable": status == HTTPStatus.SERVICE_UNAVAILABLE,
        }})

    def _export_journal(self, journal: ObservationStore) -> None:
        claims = self._authenticate(EXPORT_SCOPE)
        if claims is None:
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.path != EXPORT_PATH or self.headers.get_all("Transfer-Encoding") or lengths not in ([], ["0"]):
            self._export_error(HTTPStatus.BAD_REQUEST, "invalid_arguments", "Export accepts no URL or body arguments")
            return
        if not self.server.export_slot.acquire(blocking=False):
            self._export_error(HTTPStatus.SERVICE_UNAVAILABLE, "export_busy", "Another export is in progress")
            return
        with ExitStack() as stack:
            stack.callback(self.server.export_slot.release)
            try:
                archive = stack.enter_context(journal.export_journal(owner=claims["sub"]))
                length = archive.seek(0, os.SEEK_END)
                archive.seek(0)
            except ExportLimitExceeded:
                self._export_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "export_limit", "Journal exceeds export limits")
                return
            except ObservationError:
                self._export_error(HTTPStatus.BAD_REQUEST, "invalid_export", "Journal cannot be exported")
                return
            except (OSError, sqlite3.Error):
                self._export_error(HTTPStatus.SERVICE_UNAVAILABLE, "export_unavailable", "Journal export is unavailable")
                return
            try:
                self.connection.settimeout(15)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="fieldguide-journal.zip"')
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                shutil.copyfileobj(archive, self.wfile, length=64 * 1024)
            except OSError:
                self.close_connection = True

    def _read_arguments(self) -> dict[str, Any] | None:
        content_types = self.headers.get_all("Content-Type", [])
        if (self.headers.get_all("Transfer-Encoding") or len(content_types) != 1
                or content_types[0].split(";")[0].strip().lower() != "application/json"):
            self._respond(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": {"code": "invalid_body", "message": "JSON body required", "retryable": False}})
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_body", "message": "One valid Content-Length is required", "retryable": False}})
            return None
        size = int(lengths[0])
        if size > MAX_BODY_BYTES:
            self._respond(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": {"code": "invalid_body", "message": "Invalid body size", "retryable": False}})
            return None
        try:
            self.connection.settimeout(10)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("incomplete HTTP body")
            arguments = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_pairs)
            if not isinstance(arguments, dict):
                raise ValueError("expected an object")
            return arguments
        except (ValueError, RecursionError):
            self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_arguments", "message": "Expected a JSON object without duplicate keys", "retryable": False}})
        except OSError:
            self.close_connection = True
        return None

    def do_POST(self) -> None:
        reference = self.server.reference
        if self.path != "/tools/capabilities" and not (self.path == SEARCH_PATH and reference is not None):
            self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": "Route not found", "retryable": False}})
            return
        if self._authenticate(READ_SCOPE) is None:
            return
        arguments = self._read_arguments()
        if arguments is None:
            return
        if self.path == SEARCH_PATH and reference is not None:
            try:
                if not {"query", "region"} <= arguments.keys() <= {"query", "region", "limit"}:
                    raise ValueError
                result = reference.search(arguments["query"], arguments["region"],
                                          arguments.get("limit", PILOT_MAX_RESULTS))
            except ValueError:
                self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_arguments", "message": "Expected query, region and optional limit (1-5)", "retryable": False}})
                return
        else:
            if arguments:
                self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_arguments", "message": "Expected an empty JSON object", "retryable": False}})
                return
            features = ["pilot_reference_search"] if reference is not None else []
            result = {"module": MODULE_ID, "status": "ready" if features else "degraded", "features": features}
        self._respond(HTTPStatus.OK, {"ok": True, "result": result})


def main() -> None:
    settings = Settings.from_env()
    with FieldGuideServer((settings.host, settings.port), settings) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
