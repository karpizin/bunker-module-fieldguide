"""Exercise the complete synthetic ingest in a network-isolated image."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from test_multiformat_ingest import make_mixed_source  # noqa: E402


CONTAINER_CODE = """
import json
from pathlib import Path
from fieldguide.ingest import build_index
from fieldguide.store import PackStore

store = PackStore(Path('/smoke/work/store'))
store.install_and_activate(Path('/smoke/source'))
count, digest = build_index(store, 'synthetic-pack', Path('/smoke/work/pages.jsonl'))
print(json.dumps({'count': count, 'digest': digest}))
"""


def main() -> None:
    image = sys.argv[1] if len(sys.argv) > 1 else "bunker-fieldguide:smoke"
    with tempfile.TemporaryDirectory(prefix="fieldguide-offline-ingest-") as temp:
        root = Path(temp)
        source = make_mixed_source(root)
        work = root / "work"
        work.mkdir()

        def run_ingest() -> dict:
            result = subprocess.run(
                [
                    "docker", "run", "--rm", "--network", "none",
                    "--user", f"{os.getuid()}:{os.getgid()}",
                    "--mount", f"type=bind,src={source},dst=/smoke/source,readonly",
                    "--mount", f"type=bind,src={work},dst=/smoke/work",
                    "--entrypoint", "python", image, "-c", CONTAINER_CODE,
                ],
                capture_output=True, text=True, check=True,
            )
            return json.loads(result.stdout)

        first = run_ingest()
        original = (work / "pages.jsonl").read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        assert first["count"] == len(records) == 6, first
        assert hashlib.sha256(original).hexdigest() == first["digest"]
        assert [record["extraction_method"] for record in records] == [
            "djvu_text", "djvu_ocr", "pdf_text", "pdf_ocr", "markdown", "markdown",
        ]
        assert len({record["citation_id"] for record in records}) == 6
        for record in records:
            assert record["citation_id"] == (
                f"synthetic-pack@0.1.0:{record['path']}#{record['page_ref']}"
            )
            assert record["language"] == "ru"
            assert record["source_uri"] == f"urn:fieldguide:test:{record['source_id']}"
            if record["extraction_method"] in ("djvu_ocr", "pdf_ocr"):
                assert "ГРИБЫ" in record["text"] and "КАРТА" in record["text"]
        second = run_ingest()
        assert second == first, (first, second)
        assert (work / "pages.jsonl").read_bytes() == original
        print(f"offline ingest smoke: 6 pages, 4 extraction methods, stable SHA-256 {first['digest']}")


if __name__ == "__main__":
    main()
