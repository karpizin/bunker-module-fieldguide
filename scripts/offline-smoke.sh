#!/usr/bin/env bash
set -euo pipefail

image="${1:-bunker-fieldguide:smoke}"
pack="${2:-}"
key="$(python3 -c 'import base64; print(base64.urlsafe_b64encode(bytes(range(32))).rstrip(b"=").decode())')"
args=(--rm -d --pull=never --network none -e BUNKER_MODULE_SIGNING_KEY="$key")
if [[ "$pack" == "--library" ]]; then
  database="${3:-}"
  digest="${4:-}"
  if [[ $# -ne 4 || "$database" != /* || "$database" == *,* || ! -f "$database" || ! "$digest" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Expected an absolute library file and a SHA-256" >&2
    exit 1
  fi
  args+=(--mount "type=bind,src=$database,dst=/run/fieldguide-library.sqlite3,readonly"
         -e FIELDGUIDE_LIBRARY_DB=/run/fieldguide-library.sqlite3 -e FIELDGUIDE_LIBRARY_SHA256="$digest"
         -e FIELDGUIDE_OLLAMA_URL=http://127.0.0.1:1)
elif [[ -n "$pack" ]]; then
  if [[ "$pack" != /* || "$pack" == *,* || ! -d "$pack" ]]; then
    echo "Expected an absolute pilot pack directory without commas" >&2
    exit 1
  fi
  args+=(--mount "type=bind,src=$pack,dst=/run/fieldguide-pilot,readonly"
         -e FIELDGUIDE_PILOT_REFERENCE_PACK=/run/fieldguide-pilot)
fi
container="$(docker run "${args[@]}" "$image")"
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
import hashlib
import subprocess
from pathlib import Path

for executable in ("pdftoppm", "djvused", "djvutxt", "ddjvu", "tesseract"):
    assert shutil.which(executable), f"missing document tool: {executable}"

tessdata = Path("/usr/share/tessdata")
expected = {
    "eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "rus.traineddata": "e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225",
    "LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
}
for filename, sha256 in expected.items():
    assert hashlib.sha256((tessdata / filename).read_bytes()).hexdigest() == sha256, filename
languages = subprocess.check_output(["tesseract", "--list-langs"], text=True)
assert {"eng", "rus"}.issubset(set(languages.splitlines())), languages
PY

docker exec -i "$container" python - < "$(dirname "$0")/offline-http-smoke.py"
