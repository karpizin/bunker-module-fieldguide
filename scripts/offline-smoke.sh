#!/usr/bin/env bash
set -euo pipefail

image="${1:-bunker-fieldguide:smoke}"
key="$(python3 -c 'import base64; print(base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode())')"
container="$(docker run --rm -d --network none -e BUNKER_MODULE_SIGNING_KEY="$key" "$image")"
trap 'docker stop "$container" >/dev/null 2>&1 || true' EXIT

ready=0
for _ in {1..30}; do
  if docker exec "$container" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8099/health/ready", timeout=1)' >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != 1 ]]; then
  docker logs "$container" >&2
  echo "FieldGuide did not become ready offline" >&2
  exit 1
fi

docker exec "$container" python -c 'import pypdf; assert pypdf.__version__ == "7.1.1"'
docker exec -i "$container" python - <<'PY'
import shutil

for executable in ("pdftoppm", "djvused", "djvutxt", "ddjvu", "tesseract"):
    assert shutil.which(executable), f"missing document tool: {executable}"
PY

docker exec -i "$container" python - <<'PY'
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
claims = {"iss": "bunker-core", "aud": "fieldguide", "sub": "smoke-user", "sid": "smoke-session", "scp": ["fieldguide.read"], "iat": now, "exp": now + 60, "jti": "smoke-token"}
payload = encoded(json.dumps(claims).encode())
unsigned = header + "." + payload
signature = encoded(hmac.new(key, unsigned.encode(), hashlib.sha256).digest())
token = unsigned + "." + signature


def request(auth=None):
    connection = http.client.HTTPConnection("127.0.0.1", 8099, timeout=2)
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + auth
    try:
        connection.request("POST", "/tools/capabilities", body="{}", headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


assert request()[0] == 401
status, body = request(token)
assert status == 200, (status, body)
assert body == {"ok": True, "result": {"module": "fieldguide", "status": "degraded", "features": []}}, body
print("offline container smoke: ready, caller auth, capabilities OK")
PY
