"""Export the two pinned internal pilots to the single library schema."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from .library import SCHEMA
from .pilot_reference import PilotReference


PINS = (
    ("camp-basics", "56dacd61b23965ca4a9afcec03d15f163b76088b4386e27f4a9c770fe835e84d"),
    ("moscow-oblast", "6c825796084ea7cf68bdf6c0fa1bd9695c19f6b8db6c1b43e2b52e5ed2561618"),
)
# The old reference flag allows reading, not automatic extraction into answers.
ANSWERABLE = frozenset({
    "camp-basics-pilot@0.3.0:content/morse.md#p1",
    "camp-basics-pilot@0.3.0:content/morse.md#p2",
})


def pilot_manifest(root: Path) -> dict:
    sources = []
    for name, digest in PINS:
        directory = root.resolve() / name
        manifest = directory / "manifest.json"
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != digest:
            raise ValueError(f"{name} pilot manifest differs from the pinned revision")
        pilot = PilotReference.load(directory)
        if len(pilot.regions) != 1 or not pilot.cards:
            raise ValueError("internal pilot export requires exactly one pinned region")
        first = pilot.cards[0]
        if any((card.source_title, card.source_uri, card.edition) != (first.source_title, first.source_uri, first.edition)
               for card in pilot.cards):
            raise ValueError("internal pilot export expected a single pinned source per pack")
        sections = [{
            "id": card.citation_id.rsplit(":", 1)[-1].replace("content/", "").replace("#", "-"),
            "legacy_citation_id": card.citation_id, "page_ref": card.page_ref, "region": pilot.regions[0],
            "title": card.title, "text": card.body_markdown,
            "answer_mode": "answerable" if card.citation_id in ANSWERABLE else "reference_only",
        } for card in pilot.cards]
        sources.append({"id": name, "title": first.source_title, "uri": first.source_uri,
                        "edition": first.edition, "rights": "internal_only", "sections": sections})
    return {"schema": SCHEMA, "library_id": "fieldguide-internal-pilots", "version": "0.1.0",
            "distribution": "internal", "sources": sources}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    doc = pilot_manifest(args.pilot_root)
    raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    with args.output.open("xb") as stream:
        stream.write(raw)
    print(json.dumps({"path": str(args.output), "sha256": hashlib.sha256(raw).hexdigest(),
                      "distribution": "internal", "documents": len(doc["sources"]),
                      "sections": sum(len(source["sections"]) for source in doc["sources"]),
                      "pilot_manifest_pins": dict(PINS)}))


if __name__ == "__main__":
    main()
