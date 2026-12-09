"""Index every extracted page internally without returning source text over HTTP."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from pathlib import Path


ARCHIVE_DDL = """
CREATE TABLE research_sources (name TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL, records INTEGER NOT NULL, searchable INTEGER NOT NULL);
CREATE TABLE research_locations (id INTEGER PRIMARY KEY, name TEXT REFERENCES research_sources(name),
  record_number INTEGER NOT NULL, locator TEXT NOT NULL);
CREATE VIRTUAL TABLE research_terms USING fts5(body, content='', tokenize='unicode61');
"""


def index_extracts(db: sqlite3.Connection, roots: tuple[Path, ...]) -> dict[str, str]:
    groups = [list(root.glob("*.jsonl")) for root in roots]
    if not groups or any(not group for group in groups):
        raise ValueError("each research directory must contain at least one JSONL file")
    files = sorted(path for group in groups for path in group)
    if len({p.name for p in files}) != len(files):
        raise ValueError("research extracts must have unique filenames and include at least one record file")
    db.executescript(ARCHIVE_DDL)
    inventory = []
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"invalid research extract: {path.name}")
        raw = path.read_bytes()
        total = searchable = 0
        for number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            data = json.loads(line)
            if not isinstance(data, dict) or not isinstance(data.get("text"), str) or not isinstance(data.get("ref"), str):
                raise ValueError(f"invalid research extract record: {path.name}:{number}")
            total += 1
            if not data["text"].strip():
                continue
            record = db.execute("INSERT INTO research_locations VALUES (NULL, ?, ?, ?)",
                                (path.name, number, data["ref"]))
            db.execute("INSERT INTO research_terms(rowid, body) VALUES (?, ?)", (record.lastrowid, data["text"]))
            searchable += 1
        inventory.append((path.name, hashlib.sha256(raw).hexdigest(), len(raw), total, searchable))
    inventory.sort()
    db.executemany("INSERT INTO research_sources VALUES (?, ?, ?, ?, ?)", inventory)
    return {"research_documents": str(len(inventory)), "research_records": str(sum(r[3] for r in inventory)),
            "research_searchable": str(sum(r[4] for r in inventory)),
            "research_manifest_sha256": hashlib.sha256(json.dumps(inventory, separators=(",", ":")).encode()).hexdigest()}


def locations(db: sqlite3.Connection, query: str, limit: int) -> list[dict]:
    words = list(dict.fromkeys(re.findall(r"[^\W_]+", query)))
    if not words or not 1 <= len(query) <= 256 or not 1 <= limit <= 50:
        raise ValueError("expected a research query and a limit from 1 to 50")
    rows = db.execute(
        "SELECT l.name,l.record_number,l.locator,s.sha256 FROM research_terms "
        "JOIN research_locations l ON l.id=research_terms.rowid JOIN research_sources s ON s.name=l.name "
        "WHERE research_terms MATCH ? ORDER BY bm25(research_terms), l.id LIMIT ?",
        (" AND ".join(f'"{word}"' for word in words), limit),
    )
    return [dict(zip(("file", "line", "locator", "sha256"), row)) for row in rows]


def main():
    from .inference import Ollama
    from .library import LibrarySearch

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("query")
    args = parser.parse_args()
    library = LibrarySearch.load(args.database, args.sha256, Ollama("http://127.0.0.1:1"), None, allow_internal=True)
    if library.metadata.get("distribution") != "internal" or "research_documents" not in library.metadata:
        parser.error("this generation has no internal research index")
    with library._connect() as db:
        print(json.dumps({"scope": "research", "locations": locations(db, args.query, args.limit)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
