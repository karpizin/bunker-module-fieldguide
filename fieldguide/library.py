"""Compile and query a pinned, read-only FieldGuide library generation."""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import os
import re
import sqlite3
import sys
import tempfile
from array import array
from contextlib import closing
from dataclasses import dataclass
from operator import mul
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .inference import MODEL, SHA256, InferenceError, Ollama
from .research import index_extracts

SCHEMA = "fieldguide.library/v1"
MAX_RESULTS = 5
CATALOG_PAGE_SIZE = 30
MIN_EVIDENCE_COSINE = 0.50
MIN_REFERENCE_COSINE = 0.55
ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")
REGION = re.compile(r"(?:GLOBAL|[A-Z]{2}(?:-[A-Z0-9]{1,8})?)")
WORDS = re.compile(r"[^\W_]+", re.UNICODE)
STOP_WORDS = set("а без в во для до и из к как ли мне на над о об от по под при с со у что это я a an do for how i in is of on the to what with".split())
QUERY_PREFIX = "Instruct: Retrieve field reference passages that directly answer the question.\nQuery: "
INTERNAL_URI = re.compile(r"urn:fieldguide:pilot:[a-z0-9:-]+")
LEGACY_CITATION = re.compile(r"[a-z0-9-]+@[0-9]+\.[0-9]+\.[0-9]+:content/[a-z0-9_.-]+\.md#p[1-9][0-9]*")
# Concrete uses must be evidenced in the returned material, not just semantically near "water".
REFERENCE_CUES = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"посуд|тарелк|разделочн\w*\s+доск|кухонн\w*\s+утвар",
    r"унитаз|сливн\w*\s+бач|санузел|смыв\w*\s+туалет",
    r"осушител|увлажнител|конденсат",
    r"криптоспорид|cryptosporidium",
    r"sawyer|намокш\w*\s+картридж",
    r"сер[аоуюе][яйею]\s+вод|душев\w*\s+сток",
    r"обратн\w+\s+(?:переток|поток)|backflow",
))

DDL = """
CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sources (id TEXT PRIMARY KEY, title TEXT, uri TEXT, edition TEXT, rights TEXT);
CREATE TABLE sections (id INTEGER PRIMARY KEY, citation_id TEXT UNIQUE, source_id TEXT REFERENCES sources(id),
  page_ref TEXT, region TEXT, title TEXT, body TEXT, answer_mode TEXT, vector BLOB);
CREATE INDEX sections_region ON sections(region);
CREATE VIRTUAL TABLE terms USING fts5(title, body, tokenize='unicode61');
"""

WIKI_ARCHIVE = re.compile(r"wikipedia_[a-z0-9_-]{1,150}")


def _index_wikipedia_links(connection: sqlite3.Connection, links: object) -> None:
    _require(isinstance(links, list) and bool(links), "expected a nonempty local Wikipedia link list")
    connection.execute("""
        CREATE TABLE wikipedia_links (
            section_id INTEGER NOT NULL REFERENCES sections(id),
            source_path TEXT NOT NULL,
            title TEXT NOT NULL,
            language TEXT NOT NULL,
            PRIMARY KEY (section_id, source_path)
        )
    """)
    seen = set()
    for link in links:
        _fields(link, "page_ref source_path title language")
        ref = _text(link["page_ref"], 200)
        path = _text(link["source_path"], 500)
        parts = path.split("/")
        _require(len(path.encode("utf-8")) <= 500 and len(parts) >= 4 and parts[:2] == ["", "content"]
                 and bool(WIKI_ARCHIVE.fullmatch(parts[2]))
                 and all(part and part == part.strip() and part != "." for part in parts[3:])
                 and ".." not in path and not any(c in path for c in "\\%?#")
                 and not any(ord(c) < 32 or ord(c) == 127 for c in path), "invalid local Wikipedia article path")
        language = _text(link["language"], 12)
        _require(bool(re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z]{2,8})?", language)), "invalid article language")
        title = _text(link["title"], 200)
        _require("\n" not in title and "\t" not in title, "invalid article title")
        rows = connection.execute("SELECT id FROM sections WHERE page_ref=? LIMIT 2", (ref,)).fetchall()
        _require(len(rows) == 1, f"missing or ambiguous Wikipedia link target: {ref}")
        key = (rows[0][0], path)
        _require(key not in seen, f"duplicate local Wikipedia link: {ref}")
        seen.add(key)
        connection.execute("INSERT INTO wikipedia_links VALUES (?, ?, ?, ?)", (*key, title, language))
    connection.execute("INSERT INTO metadata VALUES ('wikipedia_links', ?)", (str(len(seen)),))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_identity(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _fields(obj: object, names: str) -> None:
    _require(isinstance(obj, dict) and set(obj) == set(names.split()), f"expected {names}")


def _text(value: object, limit: int) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= limit or value.strip() != value
            or any(ord(c) < 32 and c not in "\n\t" for c in value)):
        raise ValueError("invalid text field")
    return value


def _pack(vector: array) -> bytes:
    if sys.byteorder != "little":
        vector.byteswap()
    return vector.tobytes()


def _dot(query: array, blob: bytes) -> float:
    vector = array("f")
    vector.frombytes(blob)
    if sys.byteorder != "little":
        vector.byteswap()
    return sum(map(mul, query, vector))


def _source_rows(sources: list, *, internal: bool):
    for source in sources:
        _fields(source, "id title uri edition rights sections")
        uri = urlsplit(_text(source["uri"], 1500))
        web_reference = uri.scheme == "https" and bool(uri.hostname) and uri.username is None and uri.password is None
        _require(web_reference or (internal and bool(INTERNAL_URI.fullmatch(source["uri"]))),
                 "source must have a public HTTPS reference")
        _require(bool(ID.fullmatch(_text(source["id"], 80))), "invalid source ID")
        _require(source["rights"] in ("original", "open_license", "public_domain", "permission")
                 or (internal and source["rights"] == "internal_only"),
                 "source is not approved for redistribution")
        _require(isinstance(source["sections"], list) and bool(source["sections"]), "source has no sections")
        yield (source["id"], _text(source["title"], 200), source["uri"], _text(source["edition"], 160),
               source["rights"]), source["sections"]


def build_library(manifest: Path, manifest_sha256: str, output: Path, model: str, digest: str,
                  dimension: int, inference: Ollama, *, allow_internal: bool = False,
                  research_dirs: tuple[Path, ...] = ()) -> str:
    """Build from an editorially admitted export. Never replace an existing generation."""
    raw = manifest.read_bytes()
    _require(hashlib.sha256(raw).hexdigest() == manifest_sha256, "corpus manifest digest mismatch")
    document = json.loads(raw)
    internal = isinstance(document, dict) and document.get("distribution") == "internal"
    if internal:
        _require(allow_internal, "internal corpus requires explicit opt-in")
        del document["distribution"]
    _require(not research_dirs or internal, "research extracts require an explicitly internal corpus")
    has_wiki = isinstance(document, dict) and "local_wikipedia" in document
    _require(not has_wiki or internal, "local Wikipedia links require an explicitly internal corpus")
    _fields(document, "schema library_id version sources" + (" local_wikipedia" if has_wiki else ""))
    _require(document["schema"] == SCHEMA and bool(ID.fullmatch(_text(document["library_id"], 80)))
             and bool(ID.fullmatch(_text(document["version"], 80))), "invalid library ID or schema")
    _require(isinstance(document["sources"], list) and bool(document["sources"]), "library is empty")
    _require(bool(MODEL.fullmatch(model)) and bool(SHA256.fullmatch(digest)) and 1 <= dimension <= 4096,
             "invalid embedding configuration")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)

    inference.check_model(model, digest)
    with tempfile.TemporaryDirectory(prefix=".fieldguide-build-", dir=output.parent) as working:
        staged = Path(working) / "library.sqlite3"
        connection = sqlite3.connect(staged)
        try:
            connection.executescript(DDL)
            connection.executemany("INSERT INTO metadata VALUES (?, ?)", {
                "schema": SCHEMA, "library_id": document["library_id"], "version": document["version"],
                "manifest_sha256": manifest_sha256, "model": model, "model_digest": digest,
                "dimension": str(dimension), "distribution": "internal" if internal else "release",
            }.items())
            batch = []

            def flush():
                if not batch:
                    return
                vectors = inference.embed(model, [f"{row[4]}\n{row[5]}" for row in batch], dimension, build=True)
                for row, vector in zip(batch, vectors):
                    cursor = connection.execute("INSERT INTO sections VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                                                (*row, _pack(vector)))
                    connection.execute("INSERT INTO terms(rowid, title, body) VALUES (?, ?, ?)",
                                       (cursor.lastrowid, row[4], row[5]))
                batch.clear()

            for source, sections in _source_rows(document["sources"], internal=internal):
                connection.execute("INSERT INTO sources VALUES (?, ?, ?, ?, ?)", source)
                for section in sections:
                    legacy = isinstance(section, dict) and "legacy_citation_id" in section
                    fields = "id page_ref region title text answer_mode"
                    _fields(section, fields + (" legacy_citation_id" if internal and legacy else ""))
                    _require(bool(ID.fullmatch(_text(section["id"], 80)))
                             and bool(REGION.fullmatch(_text(section["region"], 12)))
                             and section["answer_mode"] in ("answerable", "reference_only"), "invalid section metadata")
                    citation = f"{document['library_id']}:{source[0]}#{section['id']}"
                    if legacy:
                        citation = _text(section["legacy_citation_id"], 240)
                        _require(bool(LEGACY_CITATION.fullmatch(citation)), "invalid legacy citation ID")
                    batch.append((citation, source[0],
                                  _text(section["page_ref"], 200), section["region"], _text(section["title"], 200),
                                  _text(section["text"], 2400), section["answer_mode"]))
                    if len(batch) == 32:
                        flush()
            flush()
            if has_wiki:
                _index_wikipedia_links(connection, document["local_wikipedia"])
            if research_dirs:
                connection.executemany("INSERT INTO metadata VALUES (?, ?)", index_extracts(connection, research_dirs).items())
            inference.check_model(model, digest)
            connection.commit()
            _require(connection.execute("PRAGMA integrity_check").fetchone() == ("ok",), "invalid SQLite artifact")
        finally:
            connection.close()
        artifact_sha = file_sha256(staged)
        os.link(staged, output)
    return artifact_sha


@dataclass(frozen=True)
class LibrarySearch:
    database: Path
    metadata: dict[str, str]
    inference: Ollama
    chat_model: str | None
    identity: tuple[int, ...]
    digest: str

    @classmethod
    def load(cls, database: Path, digest: str, inference: Ollama, chat_model: str | None,
             *, allow_internal: bool = False) -> LibrarySearch:
        database = database.resolve()
        identity = _file_identity(database)
        _require(bool(SHA256.fullmatch(digest)) and file_sha256(database) == digest
                 and _file_identity(database) == identity, "library artifact digest mismatch")
        _require(chat_model is None or bool(MODEL.fullmatch(chat_model)), "invalid chat model")
        library = cls(database, {}, inference, chat_model, identity, digest)
        with library._connect() as connection:
            library.metadata.update(connection.execute("SELECT name, value FROM metadata"))
        _require(library.metadata.get("schema") == SCHEMA, "unsupported library schema")
        distribution = library.metadata.get("distribution", "release")
        _require(distribution == "release" or (allow_internal and distribution == "internal"),
                 "internal corpus requires explicit opt-in")
        return library

    def _connect(self):
        if _file_identity(self.database) != self.identity:
            raise OSError("library generation changed after startup")
        return closing(sqlite3.connect(self.database.as_uri() + "?mode=ro&immutable=1", uri=True))

    def catalog(self, region: str, topic: str | None = None, offset: int = 0) -> dict:
        _require(isinstance(region, str) and bool(REGION.fullmatch(region))
                 and (topic is None or isinstance(topic, str) and bool(ID.fullmatch(topic)))
                 and type(offset) is int and 0 <= offset <= 2**31 - 1, "invalid catalog arguments")
        scopes = ("GLOBAL", region.split("-")[0], region)
        with self._connect() as db:
            topics = [dict(id=key, title=title, count=count) for key, title, count in db.execute(
                "SELECT a.id,a.title,COUNT(*) FROM sources a JOIN sections s ON s.source_id=a.id "
                "WHERE s.region IN (?,?,?) GROUP BY a.id,a.title ORDER BY a.title,a.id", scopes)]
            total = sum(entry["count"] for entry in topics if topic is None or entry["id"] == topic)
            rows = db.execute(
                "SELECT s.citation_id,s.page_ref,s.title,a.title,s.region "
                "FROM sections s JOIN sources a ON a.id=s.source_id WHERE s.region IN (?,?,?) "
                "AND (? IS NULL OR a.id=?) ORDER BY a.title,a.id,s.id LIMIT ? OFFSET ?",
                (*scopes, topic, topic, CATALOG_PAGE_SIZE, offset))
            keys = ("citation_id", "page_ref", "title", "source_title", "region")
            items = [dict(zip(keys, row)) for row in rows]
        end = offset + len(items)
        return {"pack_id": self.metadata["library_id"], "pack_version": self.metadata["version"],
                "generation_sha256": self.digest, "region": region, "topics": topics, "items": items,
                "total": total, "previous_offset": max(0, min(offset, total) - CATALOG_PAGE_SIZE) if offset else None,
                "next_offset": end if end < total else None}

    def _public_card(self, db, entry):
        card = {k: v for k, v in entry.items() if k != "answer_mode"}
        if self.metadata.get("wikipedia_links"):
            rows = db.execute(
                "SELECT w.title,w.language,w.source_path FROM wikipedia_links w "
                "JOIN sections s ON s.id=w.section_id WHERE s.citation_id=? ORDER BY w.source_path",
                (entry["citation_id"],))
            links = [dict(title=title, language=language, source_path=source_path,
                          viewer_url="/wiki/article?" + urlencode({"path": source_path}))
                     for title, language, source_path in rows]
            if links:
                card["related_wikipedia"] = links
        return card

    def card(self, citation: str, generation_sha256: str) -> dict | None:
        _require(isinstance(citation, str) and 1 <= len(citation) <= 242
                 and isinstance(generation_sha256, str) and bool(SHA256.fullmatch(generation_sha256)),
                 "invalid card locator")
        if generation_sha256 != self.digest:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT s.citation_id,s.page_ref,s.title,a.title,a.uri,a.edition,s.body,s.region "
                "FROM sections s JOIN sources a ON a.id=s.source_id WHERE s.citation_id=?", (citation,)).fetchone()
            keys = ("citation_id", "page_ref", "title", "source_title", "source_uri", "edition", "body_markdown", "region")
            return self._public_card(db, dict(zip(keys, row))) if row else None

    def search(self, query: str, region: str, limit: int = MAX_RESULTS,
               *, candidate_trace: list[str] | None = None, include_answer: bool = True) -> dict:
        _require(isinstance(query, str) and 1 <= len(query.strip()) <= 256 and bool(WORDS.search(query))
                 and isinstance(region, str) and bool(REGION.fullmatch(region))
                 and type(limit) is int and 1 <= limit <= MAX_RESULTS
                 and type(include_answer) is bool, "invalid search arguments")
        query = query.strip()
        words = list(dict.fromkeys(word for word in WORDS.findall(query.casefold()) if word not in STOP_WORDS))
        cues = tuple(cue for cue in REFERENCE_CUES if cue.search(query))
        scopes = ("GLOBAL", region.split("-")[0], region)
        metadata = self.metadata
        result = {"pack_id": metadata["library_id"], "pack_version": metadata["version"], "region": region,
                  "generation_sha256": self.digest, "status": "insufficient_evidence", "items": [],
                  "search_mode": "lexical", "answer_status": "disabled", "answer_available": False}

        with self._connect() as db:
            lexical = [row[0] for row in db.execute(
                "SELECT terms.rowid FROM terms JOIN sections s ON s.id=terms.rowid WHERE terms MATCH ? "
                "AND s.region IN (?,?,?) ORDER BY bm25(terms, 3.0, 1.0), terms.rowid LIMIT ?",
                (" AND ".join(f'"{word}"' for word in words), *scopes, max(20, limit * 4) if cues else limit),
            )] if words else []

            def item(identifier):
                row = db.execute(
                    "SELECT s.citation_id,s.page_ref,s.title,a.title,a.uri,a.edition,s.body,s.answer_mode "
                    "FROM sections s JOIN sources a ON a.id=s.source_id WHERE s.id=?", (identifier,),
                ).fetchone()
                return dict(zip(("citation_id", "page_ref", "title", "source_title", "source_uri", "edition",
                                 "body_markdown", "answer_mode"), row))

            def supports_use(identifier):
                if not cues:
                    return True
                entry = item(identifier)
                material = entry["title"] + "\n" + entry["body_markdown"]
                return all(cue.search(material) for cue in cues)

            lexical = [identifier for identifier in lexical if supports_use(identifier)]
            candidates = lexical
            semantic_scores = {}
            if words:
                try:
                    with self.inference.slot():
                        self.inference.check_model(metadata["model"], metadata["model_digest"])
                        vector = self.inference.embed(metadata["model"], [QUERY_PREFIX + query],
                                                      int(metadata["dimension"]))[0]
                    neighbors = heapq.nlargest(max(20, limit * 4) if cues else limit,
                                               ((_dot(vector, blob), -identifier) for identifier, blob in db.execute(
                        "SELECT id,vector FROM sections WHERE region IN (?,?,?)", scopes,
                    )))
                    semantic_scores = {-identifier: score for score, identifier in neighbors}
                    semantic = [-identifier for score, identifier in neighbors if score > 0 and supports_use(-identifier)]
                    # Keep the best lexical hit, with space reserved for semantic paraphrases.
                    candidates = list(dict.fromkeys(lexical[:1] + semantic + lexical))[:limit]
                    result["search_mode"] = "hybrid"
                except InferenceError:
                    result["search_mode"] = "lexical_fallback"

            found = {identifier: item(identifier) for identifier in candidates}
            if candidate_trace is not None:
                candidate_trace[:] = [entry["citation_id"] for entry in found.values()]
            evidence = [{"citation_id": entry["citation_id"], "text": paragraph.strip()}
                        for identifier, entry in found.items() if entry["answer_mode"] == "answerable"
                        and (identifier in lexical or semantic_scores.get(identifier, 0) >= MIN_EVIDENCE_COSINE)
                        for paragraph in re.split(r"\n\s*\n", entry["body_markdown"]) if paragraph.strip()]
            result["answer_available"] = bool(self.chat_model and evidence)
            if self.chat_model and include_answer:
                result["answer_status"] = "insufficient_evidence"
                if evidence:
                    try:
                        with self.inference.slot():
                            choices = self.inference.select_evidence(self.chat_model, query, [
                                passage["text"] for passage in evidence
                            ])
                        answer = _resolve_evidence(choices, evidence)
                        if answer:
                            result["answer"] = {"kind": "extractive", "passages": answer}
                            result["answer_status"] = "grounded"
                    except InferenceError:
                        result["answer_status"] = "model_unavailable"

            cited = {passage["citation_id"] for passage in result.get("answer", {}).get("passages", [])}
            selected = [entry for entry in found.values() if entry["citation_id"] in cited]
            selected.extend(found.get(identifier) or item(identifier) for identifier in lexical
                            if identifier not in found or found[identifier]["citation_id"] not in cited)

            def public(entry):
                return self._public_card(db, entry)

            if selected:
                result["status"] = "matches"
                result["items"] = [public(entry) for entry in selected[:limit]]
            related = [public(entry) for identifier, entry in found.items() if identifier not in lexical
                       and ((entry["answer_mode"] == "reference_only"
                             and semantic_scores.get(identifier, 0) >= MIN_REFERENCE_COSINE)
                            or (result["answer_status"] in ("disabled", "model_unavailable")
                                and entry["answer_mode"] == "answerable"
                                and semantic_scores.get(identifier, 0) >= MIN_EVIDENCE_COSINE))]
            if related:
                result["related_items"] = related
        return result


def _resolve_evidence(choices: list, evidence: list[dict]) -> list[dict]:
    if any(type(index) is not int or not 1 <= index <= len(evidence) for index in choices):
        raise InferenceError("invalid evidence ID")
    return [evidence[index - 1] for index in dict.fromkeys(choices)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--embedding-model", required=True)
    parser.add_argument("--embedding-digest", required=True)
    parser.add_argument("--dimensions", required=True, type=int)
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--allow-internal", action="store_true", help="allow an explicitly internal development corpus")
    parser.add_argument("--research-extracts", action="append", type=Path, default=[],
                        help="add a local JSONL extraction directory to the private research index; repeatable")
    args = parser.parse_args()
    digest = build_library(args.manifest, args.manifest_sha256, args.output, args.embedding_model,
                           args.embedding_digest, args.dimensions, Ollama(args.ollama_url),
                           allow_internal=args.allow_internal, research_dirs=tuple(args.research_extracts))
    print(json.dumps({"path": str(args.output), "sha256": digest, "bytes": args.output.stat().st_size,
                      "manifest_sha256": args.manifest_sha256, "embedding_digest": args.embedding_digest}))


if __name__ == "__main__":
    main()
