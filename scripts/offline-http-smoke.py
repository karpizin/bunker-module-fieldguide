"""Check the offline service over loopback using a dedicated smoke credential."""

import base64
import hashlib
import hmac
import http.client
import json
import os
import time


def encoded(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


key = base64.urlsafe_b64decode(os.environ["BUNKER_MODULE_SIGNING_KEY"] + "==")
header = encoded(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
now = int(time.time())
port = int(os.environ.get("FIELDGUIDE_SMOKE_PORT", "8099"))


def token(user, scope="fieldguide.read"):
    claims = {"iss": "bunker-core", "aud": "fieldguide", "sub": user,
              "sid": user + "-session", "scp": [scope], "iat": now, "exp": now + 60, "jti": user + "-token"}
    payload = encoded(json.dumps(claims).encode())
    unsigned = header + "." + payload
    signature = encoded(hmac.new(key, unsigned.encode(), hashlib.sha256).digest())
    return unsigned + "." + signature


def request(auth=None, path="/tools/capabilities", arguments=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + auth
    try:
        connection.request("POST", path, body=json.dumps(arguments or {}), headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


assert request()[0] == 401
bearer = token("smoke-user-a")
status, body = request(bearer)
assert status == 200, (status, body)
assert request(bearer, "/v1/observations")[0] == 404
pack = os.environ.get("FIELDGUIDE_PILOT_REFERENCE_PACK")
library = os.environ.get("FIELDGUIDE_LIBRARY_DB")
if library:
    assert body["result"]["features"] == ["library_search", "hybrid_search", "library_catalog"], body
    probe = {"query": "контрольнаяполеваяпроверка00", "region": "GLOBAL"}
    assert request(None, "/tools/search", probe)[0] == 401
    assert request(token("smoke-user-b", "fieldguide.edit"), "/tools/search", probe)[0] == 403
    code, response = request(bearer, "/tools/search", probe)
    assert code == 200 and response["ok"] is True, response
    assert response["result"]["search_mode"] == "lexical_fallback" and "answer" not in response["result"], response
    print("offline library smoke: pinned generation, authenticated search, fallback without models")
elif not pack:
    assert body == {"ok": True, "result": {"module": "fieldguide", "status": "degraded", "features": []}}, body
    assert request(bearer, "/tools/search", {"query": "палатка", "region": "RU-MOS"})[0] == 404
    print("offline container smoke: ready, caller auth, capabilities OK; pilot disabled")
else:
    from pathlib import Path
    from fieldguide.packs import validate_pack

    manifest = validate_pack(Path(pack))
    version = manifest["version"]
    assert manifest["pack_id"] == "camp-basics-pilot"
    assert body == {"ok": True, "result": {
        "module": "fieldguide", "status": "ready", "features": ["pilot_reference_search"],
    }}, body
    queries = [
        ("питьевая вода", "cards.md", "p1", "cdc.gov"),
        ("палатка", "cards.md", "p2", "rei.com"),
        ("поплавочная снасть", "cards.md", "p3", "mass.gov"),
        ("язычок молнии", "cards.md", "p4", "ifixit.com"),
    ]
    manifest_paths = {file["path"] for file in manifest["files"]}
    if "content/morse.md" in manifest_paths:
        queries.extend([
            ("азбука Морзе", "morse.md", "p1", "ITU-R M.1677-1"),
            ("метод Коха", "morse.md", "p2", "LCWO"),
        ])
    if "content/herbal.md" in manifest_paths:
        queries.extend([
            ("народная медицина", "herbal.md", "p1", "ema.europa.eu"),
            ("лекарственные травы", "herbal.md", "p2", "nccih.nih.gov"),
        ])
    search = "/tools/search"
    query = {"query": "палатка", "region": "RU-MOS"}
    assert request(None, search, query)[0] == 401
    assert request(token("smoke-user-b", "fieldguide.edit"), search, query)[0] == 403
    for auth in (bearer, token("smoke-user-b")):
        for question, file, page, source in queries:
            code, payload = request(auth, search, {"query": question, "region": "RU-MOS"})
            assert code == 200 and payload["ok"], (code, payload)
            result = payload["result"]
            assert result["status"] == "matches" and result["pack_version"] == version, result
            card, = result["items"]
            assert card["citation_id"] == f"camp-basics-pilot@{version}:content/{file}#{page}", card
            assert source in card["body_markdown"], card
    for query, expected in (
        ({"query": "палатка", "region": "RU-KLU"}, "outside_pilot_region"),
        ({"query": "дозировка зверобоя", "region": "RU-MOS"}, "insufficient_evidence"),
    ):
        status, payload = request(bearer, search, query)
        assert status == 200 and payload["result"]["status"] == expected, payload
        assert payload["result"]["items"] == [], payload
    print(f"offline internal pilot smoke: camp-basics-pilot@{version}, {len(queries)} citations, "
          "two signed users, negative tests OK")
