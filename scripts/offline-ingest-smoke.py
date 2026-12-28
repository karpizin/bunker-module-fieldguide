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
from fieldguide.safety import respond
from fieldguide.search import search_index
from fieldguide.store import PackStore

store = PackStore(Path('/smoke/work/store'))
store.install_and_activate(Path('/smoke/source'))
index = Path('/smoke/work/pages.jsonl')
count, digest = build_index(store, 'synthetic-pack', index)

def search(query, **policy):
    return search_index(store, 'synthetic-pack', index, digest, query, region='ZZ-TEST', **policy)

assert search('PDF text layer').status == 'insufficient_evidence'
allowed = search('PDF text layer', risk='reference')
assert [hit.citation_id for hit in allowed.citations] == [
    'synthetic-pack@0.1.0:content/mixed.pdf#p1'
]
for query, citation in (('запасной картридж', 'handbook.epub#p3'), ('дрова печи', 'camp.fb2#p3')):
    chapter = search(query, risk='reference')
    assert [hit.citation_id for hit in chapter.citations] == ['synthetic-pack@0.1.0:content/' + citation], chapter
    assert ' / ' in chapter.citations[0].page_label
for policy in ('reference', 'restricted', 'unclassified'):
    denied = search('ГРИБЫ КАРТА', risk=policy)
    assert denied.status == 'insufficient_evidence' and not denied.citations

def safe(*intents):
    return respond(intents, store=store, pack_id='synthetic-pack', index=index,
                   expected_sha256=digest, query='PDF text layer', region='ZZ-TEST')

assert safe('reference_lookup').citation_ids == ('synthetic-pack@0.1.0:content/mixed.pdf#p1',)
for intent in ('photo_edibility', 'first_aid', 'hazardous_repair'):
    denied = safe('reference_lookup', intent)
    assert denied.status == 'refused' and not denied.citation_ids
emergency = safe('reference_lookup', 'suspected_poisoning')
assert emergency.status == 'emergency_referral' and not emergency.citation_ids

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
                    "docker", "run", "--rm", "--pull=never", "--network", "none",
                    "--user", f"{os.getuid()}:{os.getgid()}",
                    "--mount", f"type=bind,src={source},dst=/smoke/source,readonly",
                    "--mount", f"type=bind,src={work},dst=/smoke/work",
                    "--entrypoint", "python", image, "-c", CONTAINER_CODE,
                ],
                stdout=subprocess.PIPE, text=True, check=True,
            )
            return json.loads(result.stdout)

        first = run_ingest()
        original = (work / "pages.jsonl").read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        assert first["count"] == len(records) == 15, first
        assert hashlib.sha256(original).hexdigest() == first["digest"]
        assert [record["extraction_method"] for record in records] == [
            *["fb2_text"] * 5, *["epub_text"] * 4, "djvu_text", "djvu_ocr", "pdf_text", "pdf_ocr", "markdown", "markdown",
        ]
        assert [record["risk"] for record in records] == [
            *["reference"] * 9, "reference", "unclassified", "reference", "restricted", "reference", "reference",
        ]
        assert len({record["citation_id"] for record in records}) == 15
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
        print(f"offline ingest smoke: 15 pages, 7 extraction methods, stable SHA-256 {first['digest']}")
        print("offline search smoke: explicit reference allowed; default, restricted and unclassified denied")
        print("offline safety smoke: citation IDs only, high-risk refusal, emergency referral")


if __name__ == "__main__":
    main()
