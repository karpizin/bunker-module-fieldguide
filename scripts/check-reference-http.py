"""Verify a pinned reference library through the real loopback HTTP service."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import secrets
import sqlite3
import statistics
import threading
import time
from pathlib import Path

from fieldguide.app import FieldGuideServer, Settings
from fieldguide.field_library import CHAPTERS
from fieldguide.library import file_sha256


def token(key: bytes, user: str, scope: str = "fieldguide.read") -> str:
    def encoded(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    now = int(time.time())
    unsigned = encoded({"alg": "HS256", "typ": "JWT"}) + "." + encoded({
        "iss": "bunker-core", "aud": "fieldguide", "sub": user, "sid": user + "-session",
        "jti": user + "-token", "iat": now, "exp": now + 120, "scp": [scope],
    })
    signature = hmac.new(key, unsigned.encode("ascii"), hashlib.sha256).digest()
    return unsigned + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()


def request(port: int, path: str, arguments: dict, credential: str | None = None):
    headers = {"Content-Type": "application/json"}
    if credential:
        headers["Authorization"] = "Bearer " + credential
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("POST", path, json.dumps(arguments), headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def smoke(database: Path, sha: str, cases: list, titles: dict, *, allow_internal: bool,
          inference_url: str, expected_mode: str) -> dict:
    key = secrets.token_bytes(32)
    settings = Settings("127.0.0.1", 0, key, library_database=database, library_sha256=sha,
                        inference_url=inference_url, allow_internal_library=allow_internal)
    with FieldGuideServer(("127.0.0.1", 0), settings) as server:
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            auth = [token(key, f"fieldguide-smoke-{n}") for n in range(2)]
            probe = {"query": "вода", "region": "RU"}
            assert request(port, "/tools/search", probe)[0] == 401
            assert request(port, "/tools/search", probe, token(key, "denied", "fieldguide.edit"))[0] == 403
            assert request(port, "/v1/observations", {}, auth[0])[0] == 404
            status, capabilities = request(port, "/tools/capabilities", {}, auth[0])
            assert status == 200 and capabilities["result"]["features"] == ["library_search", "hybrid_search", "library_catalog"]
            times = []
            for index, (query, expected) in enumerate(cases):
                actual_query = titles[expected] if expected_mode == "lexical_fallback" else query
                start = time.monotonic()
                status, payload = request(port, "/tools/search", {"query": actual_query, "region": "RU"},
                                          auth[index % len(auth)])
                times.append((time.monotonic() - start) * 1000)
                assert status == 200 and payload["ok"], expected
                result = payload["result"]
                assert result["search_mode"] == expected_mode and "answer" not in result, expected
                found = [item for item in result["items"] + result.get("related_items", [])
                         if item["page_ref"] == expected]
                assert len(found) == 1 and found[0]["citation_id"] and "https://" in found[0]["body_markdown"], expected
            status, payload = request(port, "/tools/search", {
                "query": "контрольнаяполеваяпроверка00", "region": "ZZ",
            }, auth[1])
            assert status == 200 and payload["result"]["status"] == "insufficient_evidence"
            assert not payload["result"]["items"] and not payload["result"].get("related_items")
            return {"mode": expected_mode, "found": len(times), "total": len(cases),
                    "median_ms": round(statistics.median(times), 1), "max_ms": round(max(times), 1)}
        finally:
            server.shutdown()
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--allow-internal", action="store_true")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_bytes())
    assert receipt["sha256"] == args.sha256 == file_sha256(args.database)
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        titles = dict(db.execute("SELECT page_ref,title FROM sections WHERE source_id NOT IN "
                                 "('camp-basics','moscow-oblast')"))
    cases = []
    for slug, _ in CHAPTERS:
        matching = [r for r in receipt["results"] if r["rank"] == 1 and
                    r["expected"].startswith(slug + ".md#") and r["expected"] in titles]
        assert matching, slug
        cases.append((matching[0]["query"], matching[0]["expected"]))
    if args.allow_internal:
        try:
            with FieldGuideServer(("127.0.0.1", 0), Settings(
                    "127.0.0.1", 0, secrets.token_bytes(32), library_database=args.database,
                    library_sha256=args.sha256)):
                raise AssertionError("internal library unexpectedly opened without opt-in")
        except ValueError as error:
            assert "internal corpus requires explicit opt-in" in str(error)
    results = [smoke(args.database, args.sha256, cases, titles, allow_internal=args.allow_internal,
                     inference_url=url, expected_mode=mode)
               for url, mode in ((args.ollama_url, "hybrid"), ("http://127.0.0.1:1", "lexical_fallback"))]
    assert file_sha256(args.database) == args.sha256
    result = json.dumps({"sha256": args.sha256, "receipt_sha256": file_sha256(args.receipt),
                         "internal_opt_in": args.allow_internal, "scope_denials": True,
                         "results": results}, ensure_ascii=False)
    if args.output is not None:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(result + "\n")
    print(result)


if __name__ == "__main__":
    main()
