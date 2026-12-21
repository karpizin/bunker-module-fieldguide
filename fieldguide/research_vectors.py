"""Build and query the private semantic index over pinned research extracts."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import heapq
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .inference import Ollama
from .library import LibrarySearch, QUERY_PREFIX, _dot, _pack, file_sha256


SCHEME = "research-window-v1"
CHARS = 1800
OVERLAP = 120
DDL = """
CREATE TABLE research_vectors (fingerprint BLOB PRIMARY KEY, vector BLOB) WITHOUT ROWID;
CREATE TABLE research_vector_locations (
    location_id INTEGER NOT NULL REFERENCES research_locations(id),
    chunk INTEGER NOT NULL, fingerprint BLOB NOT NULL REFERENCES research_vectors(fingerprint),
    PRIMARY KEY (location_id, chunk)
) WITHOUT ROWID;
"""


def windows(text: str):
    text = " ".join(text.split())
    while len(text) > CHARS:
        end = text.rfind(" ", CHARS * 3 // 4, CHARS + 1)
        if end < 0:
            end = CHARS
        yield text[:end]
        text = text[end - OVERLAP:].lstrip()
    if text:
        yield text


def _inventory(db, roots):
    expected = {row[0]: row[1:] for row in db.execute(
        "SELECT name,sha256,bytes,records,searchable FROM research_sources ORDER BY name"
    )}
    if not expected or not roots or not all(root.is_dir() for root in roots):
        raise ValueError("expected a nonempty research archive and extract roots")
    candidates = {}
    for root in roots:
        for path in sorted(root.rglob("*.jsonl")):
            if path.name in expected and not path.is_symlink() and path.is_file():
                candidates.setdefault(path.name, []).append(path)

    pointers = {(name, line): (identifier, locator) for identifier, name, line, locator in db.execute(
        "SELECT id,name,record_number,locator FROM research_locations ORDER BY id"
    )}
    texts = {}
    chunks = []
    matched = set()
    for name, (digest, length, count, searchable) in expected.items():
        for path in candidates.get(name, ()):
            raw = path.read_bytes()
            if len(raw) == length and hashlib.sha256(raw).hexdigest() == digest:
                break
        else:
            raise ValueError(f"no extract matches archive pin: {name}")
        actual = found = 0
        for number, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            record = json.loads(line)
            actual += 1
            split = list(windows(record["text"]))
            if not split:
                continue
            identifier, locator = pointers.get((name, number), (None, None))
            if identifier is None or locator != record["ref"]:
                raise ValueError(f"archive location mismatch: {name}:{number}")
            found += 1
            matched.add(identifier)
            for i, body in enumerate(split, 1):
                fingerprint = hashlib.sha256(body.encode()).digest()
                texts.setdefault(fingerprint, body)
                chunks.append((identifier, i, fingerprint))
        if (actual, found) != (count, searchable):
            raise ValueError(f"archive extract counts differ: {name}")
    if len(matched) != len(pointers):
        raise ValueError("unmapped archive locations")
    return texts, sorted(chunks), len(expected), len(matched)


def _checkpoint(base, stage, marker, texts, chunks):
    with tempfile.TemporaryDirectory(prefix=".research-vectors-", dir=stage.parent) as temp:
        staged = Path(temp) / "research.sqlite3"
        with base._connect() as source, closing(sqlite3.connect(staged)) as db:
            source.backup(db)
            db.executescript(DDL)
            db.execute("INSERT INTO metadata VALUES ('research_vector_build',?)", (marker,))
            db.executemany("INSERT INTO research_vectors(fingerprint) VALUES (?)", ((key,) for key in texts))
            db.executemany("INSERT INTO research_vector_locations VALUES (?,?,?)", chunks)
            db.commit()
        os.link(staged, stage)


def build(base_path, base_sha, output, roots, inference, *, batch_size=128, progress=print):
    if output.resolve() == base_path.resolve() or not 1 <= batch_size <= 256:
        raise ValueError("expected a new destination and batch size from 1 to 256")
    stage = output.with_name(output.name + ".part")
    lock_path = output.with_name(output.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("research vector build already owns this destination") from error
        if output.exists() or output.is_symlink() or stage.is_symlink():
            raise FileExistsError(output)
        base = LibrarySearch.load(base_path, base_sha, inference, None, allow_internal=True)
        settings = base.metadata
        if settings["distribution"] != "internal" or "research_manifest_sha256" not in settings:
            raise ValueError("research vectors require an internal research library")
        model, digest, dim = settings["model"], settings["model_digest"], int(settings["dimension"])
        marker = json.dumps([base_sha, settings["research_manifest_sha256"], model, digest, dim, SCHEME])
        with base._connect() as source:
            texts, chunks, documents, records = _inventory(source, roots)
        if not chunks:
            raise ValueError("archive has no extractable text to embed")
        inference.check_model(model, digest)
        if not stage.exists():
            _checkpoint(base, stage, marker, texts, chunks)
        with closing(sqlite3.connect(stage)) as db:
            if db.execute("SELECT value FROM metadata WHERE name='research_vector_build'").fetchone() != (marker,):
                raise ValueError("checkpoint belongs to a different archive, model or split scheme")
            if db.execute("SELECT * FROM research_vector_locations ORDER BY location_id,chunk").fetchall() != chunks:
                raise ValueError("checkpoint locations do not match the verified extracts")
            cached = {key: size for key, size in db.execute("SELECT fingerprint,length(vector) FROM research_vectors")}
            if texts.keys() != cached.keys() or any(size not in (None, dim * 4) for size in cached.values()):
                raise ValueError("checkpoint vector keys or dimensions do not match")
            pending = [key for key in texts if cached[key] is None]
            done = len(texts) - len(pending)
            progress({"state": "start", "vectors": done, "total_vectors": len(texts),
                      "chunks": len(chunks), "records": records, "extracts": documents})
            for start in range(0, len(pending), batch_size):
                keys = pending[start:start + batch_size]
                inference.check_model(model, digest)
                vectors = inference.embed(model, [texts[key] for key in keys], dim, build=True)
                if len(vectors) != len(keys):
                    raise ValueError("provider returned a shortened batch")
                with db:
                    db.executemany("UPDATE research_vectors SET vector=? WHERE fingerprint=?",
                                   ((_pack(row), key) for key, row in zip(keys, vectors)))
                done += len(keys)
                if start == 0 or done == len(texts) or (start // batch_size) % 4 == 3:
                    progress({"state": "embedding", "vectors": done, "total_vectors": len(texts)})
            inference.check_model(model, digest)
            if (db.execute("SELECT count(*) FROM research_vectors WHERE length(vector)=?", (dim * 4,)).fetchone()
                    != (len(texts),) or db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError("research vector completeness or integrity check failed")
            with base._connect() as source:
                for table in ("sources", "sections", "research_sources", "research_locations"):
                    query = f"SELECT * FROM {table} ORDER BY 1"
                    if source.execute(query).fetchall() != db.execute(query).fetchall():
                        raise ValueError(f"archive or serving table changed: {table}")
            with db:
                db.executemany("INSERT OR REPLACE INTO metadata VALUES (?,?)", {
                    "research_vector_scheme": SCHEME, "research_vector_records": str(records),
                    "research_vector_chunks": str(len(chunks)), "research_vector_unique": str(len(texts)),
                }.items())
        os.link(stage, output)
        return {"state": "verified", "path": str(output), "sha256": file_sha256(output),
                "bytes": output.stat().st_size, "base_sha256": base_sha, "model": model,
                "model_digest": digest, "extracts": documents, "records": records,
                "chunks": len(chunks), "vectors": len(texts)}


def semantic(library, query, limit):
    if not 1 <= len(query.strip()) <= 256 or not 1 <= limit <= 50:
        raise ValueError("expected a research query and a limit from 1 to 50")
    settings = library.metadata
    if settings.get("distribution") != "internal" or settings.get("research_vector_scheme") != SCHEME:
        raise ValueError("a complete private research vector index is required")
    inference = library.inference
    inference.check_model(settings["model"], settings["model_digest"])
    vector, = inference.embed(settings["model"], [QUERY_PREFIX + query.strip()], int(settings["dimension"]))
    with library._connect() as db:
        scores = {key: _dot(vector, value) for key, value in db.execute("SELECT fingerprint,vector FROM research_vectors")}
        best = {}
        for identifier, chunk, key in db.execute("SELECT * FROM research_vector_locations"):
            entry = (scores[key], -chunk)
            best[identifier] = max(best.get(identifier, entry), entry)
        ranked = heapq.nlargest(limit, ((score, -identifier, chunk) for identifier, (score, chunk) in best.items()))
        results = []
        for score, neg_id, neg_chunk in ranked:
            name, line, ref, digest = db.execute(
                "SELECT l.name,l.record_number,l.locator,s.sha256 FROM research_locations l "
                "JOIN research_sources s ON s.name=l.name WHERE l.id=?", (-neg_id,)
            ).fetchone()
            results.append(dict(file=name, line=line, locator=ref, sha256=digest,
                                chunk=-neg_chunk, score=round(score, 6)))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    make = sub.add_parser("build")
    make.add_argument("--output", type=Path, required=True)
    make.add_argument("--extract-root", type=Path, action="append", required=True)
    make.add_argument("--batch-size", type=int, default=128)
    find = sub.add_parser("search")
    find.add_argument("--limit", type=int, default=10)
    find.add_argument("query")
    for command in (make, find):
        command.add_argument("--database", type=Path, required=True)
        command.add_argument("--sha256", required=True)
        command.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()
    inference = Ollama(args.ollama_url)

    def emit(event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    if args.mode == "build":
        emit(build(args.database, args.sha256, args.output, args.extract_root, inference,
                   batch_size=args.batch_size, progress=emit))
    else:
        library = LibrarySearch.load(args.database, args.sha256, inference, None, allow_internal=True)
        emit({"scope": "research", "locations": semantic(library, args.query, args.limit)})


if __name__ == "__main__":
    main()
