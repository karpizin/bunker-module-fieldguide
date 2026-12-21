"""Compile linked editorial chapters and pinned pilots into one internal corpus."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from .pilot_library import pilot_manifest


CHAPTERS = (
    ("campfire", "https://extension.usu.edu/forestry/resources/forest-products/wood-heating"),
    ("shelter", "https://filestore.scouting.org/filestore/Merit_Badge_ReqandRes/Pamphlets/Wilderness%20Survival.pdf"),
    ("rafts", "https://www.scouts.org.uk/volunteers/running-your-section/programme-guidance/information-for-volunteers/general-activity-guidance-a-z/rafting-traditional/"),
    ("water", "https://www.cdc.gov/drinking-water/prevention/water-treatment-hiking-camping-traveling.html"),
    ("navigation", "https://www.nps.gov/subjects/healthandsafety/trip-planning-guide.htm"),
    ("camp-operations", "https://www.weather.gov/media/rnk/outdoors/Camping%20Safety%20Tips.pdf"),
    ("camp-food", "https://ask.fsis.usda.gov/article/How-can-I-keep-food-safe-while-engaging-in-outdoor-activites"),
    ("remote-systems", "https://www.energy.gov/cmei/systems/solar-integration-solar-energy-and-storage-basics"),
    ("cabins", "https://publications.gc.ca/site/eng/9.700100/publication.html"),
    ("remote-field-maintenance", "https://www.energy.gov/cmei/systems/solar-integration-solar-energy-and-storage-basics"),
    ("wilderness-response", "https://mchs.gov.ru/deyatelnost/bezopasnost-grazhdan/kak-pravilno-vyzvat-skoruyu_5"),
    ("field-observations", "https://www.weather.gov/rnk/outdoorsflooding"),
    ("field-communications", "https://www.itu.int/en/ITU-R/study-groups/rsg3/rwp3m/Pages/recp1144tables.aspx"),
)
HEADING = re.compile(r"^## ([a-z0-9-]+) \| ([^\n]+)\n", re.MULTILINE)
DRAFT_HEADING = re.compile(r"^## ([^\n]+)\n", re.MULTILINE)


def chapter(root: Path, slug: str, uri: str) -> tuple[dict, str]:
    path = root / f"{slug}.md"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected editorial Markdown: {slug}")
    raw = path.read_bytes()
    doc = raw.decode("utf-8")
    headings = list(HEADING.finditer(doc))
    preface = doc[:headings[0].start()].strip() if headings else ""
    if not re.fullmatch(r"# [^\n]+", preface):
        raise ValueError(f"missing document title or section delimiters: {slug}")
    used = set()
    sections = []
    for index, match in enumerate(headings):
        section, title = match.groups()
        end = headings[index + 1].start() if index + 1 < len(headings) else len(doc)
        body = doc[match.end():end].strip()
        if section in used or not 1 <= len(body) <= 2400 or not body.count("https://"):
            raise ValueError(f"invalid, oversized or unsourced section: {slug}#{section}")
        used.add(section)
        sections.append({"id": section, "title": title, "page_ref": f"{slug}.md#{section}",
                         "text": body, "region": "RU", "answer_mode": "reference_only"})
    return {"id": slug, "title": preface[2:], "uri": uri, "edition": "Внутренняя редакция 1",
            "rights": "internal_only", "sections": sections}, hashlib.sha256(raw).hexdigest()


def _parts(text: str):
    while len(text) > 2000:
        end = text.rfind("\n", 0, 2000)
        if end < 400:
            end = text.rfind(" ", 0, 2000)
        if end < 400:
            end = 2000
        yield text[:end].strip()
        text = text[end:].lstrip()
    if text.strip():
        yield text.strip()


def reviewed_inputs(review: Path) -> list[tuple[dict, str]]:
    """Searchable editorial drafts are still not admitted for redistribution."""
    inventory = json.loads(review.read_bytes())
    if inventory.get("status") != "not-a-release-manifest" or not isinstance(inventory.get("sources"), list):
        raise ValueError("expected an internal draft review inventory")
    result = []
    for source in inventory["sources"]:
        path = Path(source["path"])
        if path.is_symlink() or path.suffix != ".md" or not path.is_file():
            raise ValueError(f"invalid editorial draft: {path.name}")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source["sha256"] or len(raw) != source["bytes"]:
            raise ValueError(f"editorial source no longer matches review: {path.name}")
        doc = raw.decode("utf-8")
        if not doc.startswith("# "):
            raise ValueError(f"draft needs a document title: {path.name}")
        slug = path.stem.lower().replace("_", "-")
        if not re.fullmatch(r"[a-z0-9-]+", slug):
            raise ValueError("unsafe editorial document name")
        title, body = doc[2:].split("\n", 1)
        headings = list(DRAFT_HEADING.finditer(body))
        groups = [(title, 0, headings[0].start() if headings else len(body))]
        groups.extend((match.group(1), match.end(), headings[i + 1].start() if i + 1 < len(headings) else len(body))
                      for i, match in enumerate(headings))
        sections = []
        for group, (label, start, end) in enumerate(groups):
            for fragment, text in enumerate(_parts(body[start:end]), 1):
                sections.append({"id": f"s{group}-{fragment}", "title": label[:200], "text": text, "region": "RU",
                                 "page_ref": f"{path.name} §{group}.{fragment}", "answer_mode": "reference_only"})
        result.append(({"id": f"draft-{slug}", "title": title[:200], "uri": f"urn:fieldguide:pilot:editorial:{slug}",
                        "edition": f"Авторский материал, SHA-256 {digest[:12]}", "rights": "internal_only",
                        "sections": sections}, digest))
    return result


def field_manifest(pilots: Path, editorial: Path, draft_review: Path | None = None,
                   *, wiki_links: Path | None = None) -> tuple[dict, dict]:
    doc = pilot_manifest(pilots)
    doc.update(library_id="fieldguide-field-reference", version="0.3.0")
    pins = {}
    for slug, uri in CHAPTERS:
        source, digest = chapter(editorial, slug, uri)
        pins[f"{slug}.md"] = digest
        doc["sources"].append(source)
    if draft_review is not None:
        doc["version"] = "0.4.1"
        for source, digest in reviewed_inputs(draft_review):
            pins[source["id"]] = digest
            doc["sources"].append(source)
    if wiki_links is not None:
        raw = wiki_links.read_bytes()
        doc["local_wikipedia"] = json.loads(raw)
        pins["local_wikipedia"] = hashlib.sha256(raw).hexdigest()
    return doc, pins


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot-root", required=True, type=Path)
    parser.add_argument("--editorial-root", required=True, type=Path)
    parser.add_argument("--draft-review", type=Path, help="add all pinned local author drafts from a review inventory")
    parser.add_argument("--wiki-links", type=Path, help="add curated cross-references to installed Wikipedia articles")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    doc, pins = field_manifest(args.pilot_root, args.editorial_root, args.draft_review, wiki_links=args.wiki_links)
    raw = (json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    with args.output.open("xb") as stream:
        stream.write(raw)
    print(json.dumps({"path": str(args.output), "sha256": hashlib.sha256(raw).hexdigest(),
                      "distribution": doc["distribution"], "sources": len(doc["sources"]),
                      "sections": sum(len(source["sections"]) for source in doc["sources"]), "editorial_sha256": pins}))


if __name__ == "__main__":
    main()
