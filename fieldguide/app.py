"""HTTP service for the FieldGuide module."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .inference import Ollama
from .library import LibrarySearch
from .pilot_reference import PilotReference

MODULE_ID = "fieldguide"
MAX_BODY_BYTES = 8192
SEARCH_PATH = "/tools/search"
CATALOG_PATH = "/tools/catalog"
CARD_PATH = "/tools/card"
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
    pilot_reference_pack: Path | None = None
    library_database: Path | None = None
    library_sha256: str = ""
    inference_url: str = "http://127.0.0.1:11434"
    chat_model: str | None = None
    chat_url: str | None = None
    allow_internal_library: bool = False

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
        configured_pack = os.environ.get("FIELDGUIDE_PILOT_REFERENCE_PACK")
        pilot_reference_pack = Path(configured_pack) if configured_pack else None
        if pilot_reference_pack is not None and not pilot_reference_pack.is_absolute():
            raise ValueError("FIELDGUIDE_PILOT_REFERENCE_PACK must be an absolute path")
        database = os.environ.get("FIELDGUIDE_LIBRARY_DB")
        digest = os.environ.get("FIELDGUIDE_LIBRARY_SHA256", "")
        if bool(database) != bool(digest) or (database and (not Path(database).is_absolute() or pilot_reference_pack)):
            raise ValueError("configure an absolute library DB and its SHA-256 instead of a pilot pack")
        return cls(host=host, port=port, signing_key=key,
                   pilot_reference_pack=pilot_reference_pack, library_database=Path(database) if database else None,
                   library_sha256=digest, inference_url=os.environ.get("FIELDGUIDE_OLLAMA_URL", cls.inference_url),
                   chat_model=os.environ.get("FIELDGUIDE_CHAT_MODEL") or None,
                   chat_url=os.environ.get("FIELDGUIDE_CHAT_URL") or None,
                   allow_internal_library=os.environ.get("FIELDGUIDE_ALLOW_INTERNAL_LIBRARY") == "1")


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
        self.library = settings.library_database is not None
        if self.library:
            self.reference = LibrarySearch.load(settings.library_database, settings.library_sha256,
                                                Ollama(settings.inference_url, settings.chat_url), settings.chat_model,
                                                allow_internal=settings.allow_internal_library)
        else:
            self.reference = PilotReference.load(settings.pilot_reference_pack) if settings.pilot_reference_pack else None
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
        if self.path != "/tools/capabilities" and not (
            (self.path == SEARCH_PATH and reference is not None) or
            (self.path in (CATALOG_PATH, CARD_PATH) and isinstance(reference, LibrarySearch))
        ):
            self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": "Route not found", "retryable": False}})
            return
        if self._authenticate(READ_SCOPE) is None:
            return
        arguments = self._read_arguments()
        if arguments is None:
            return
        if self.path in (SEARCH_PATH, CATALOG_PATH, CARD_PATH) and reference is not None:
            try:
                if self.path == CATALOG_PATH:
                    if not {"region"} <= arguments.keys() <= {"region", "topic", "offset"}:
                        raise ValueError
                    result = reference.catalog(**arguments)
                elif self.path == CARD_PATH:
                    if arguments.keys() != {"citation", "generation_sha256"}:
                        raise ValueError
                    result = reference.card(**arguments)
                    if result is None:
                        self._respond(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "card_not_found", "message": "Card or cited generation not found", "retryable": False}})
                        return
                else:
                    allowed = {"query", "region", "limit"}
                    if isinstance(reference, LibrarySearch):
                        allowed.add("include_answer")
                    if not {"query", "region"} <= arguments.keys() <= allowed:
                        raise ValueError
                    result = reference.search(**arguments)
            except ValueError:
                message = {CATALOG_PATH: "Expected region and optional topic and offset",
                           CARD_PATH: "Expected citation and generation_sha256"}.get(
                               self.path, "Expected query, region and optional limit (1-5)")
                self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_arguments", "message": message, "retryable": False}})
                return
            except (OSError, sqlite3.Error):
                self._respond(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": {"code": "library_unavailable", "message": "Library generation is unavailable", "retryable": False}})
                return
        else:
            if arguments:
                self._respond(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_arguments", "message": "Expected an empty JSON object", "retryable": False}})
                return
            features = []
            if self.server.library:
                features = ["library_search", "hybrid_search", "library_catalog"]
                if self.server.settings.chat_model:
                    features.append("grounded_answers")
            elif reference is not None:
                features = ["pilot_reference_search"]
            result = {"module": MODULE_ID, "status": "ready" if features else "degraded", "features": features}
        self._respond(HTTPStatus.OK, {"ok": True, "result": result})


def main() -> None:
    settings = Settings.from_env()
    with FieldGuideServer((settings.host, settings.port), settings) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
