"""Validation of offline FieldGuide test packs and pinned internal editions."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from .books import MEDIA_TYPES as BOOK_TYPES

MAX_MANIFEST_BYTES = 64 * 1024
MAX_TEST_FILE_BYTES = 16 * 1024 * 1024
PACK_ID_RE = re.compile(r"[a-z][a-z0-9-]{2,63}\Z")
VERSION_RE = re.compile(r"0|[1-9][0-9]*")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
REGION_RE = re.compile(r"[A-Z]{2}-[A-Z0-9]{2,8}\Z")
PAGE_RISKS = ("reference", "restricted", "unclassified")
PILOT_SCOPE = "internal_pilot"
# Never grant pilot admission solely from self-declared manifest metadata.
_PILOT_MANIFESTS = frozenset({
    "6c825796084ea7cf68bdf6c0fa1bd9695c19f6b8db6c1b43e2b52e5ed2561618",
    "88700d71a439c76584b6fc667c33f57bde61a9b0db771d358803a5ad100ce623",
    "82e8a18c2dddf44773d3779af7c3ecdf7198c462fea1d1490527523e715386ae",
    "56dacd61b23965ca4a9afcec03d15f163b76088b4386e27f4a9c770fe835e84d",
})


class PackError(ValueError):
    """The pack cannot be trusted or used."""


def _object(value: Any, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise PackError(f"{name} must contain exactly: {', '.join(sorted(fields))}")
    return value


def _text(value: Any, name: str, max_length: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise PackError(f"{name} must be nonempty text of at most {max_length} characters")
    return value


def _string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > 100:
        raise PackError(f"{name} must be a nonempty list")
    result = [_text(item, name, 128) for item in value]
    if len(set(result)) != len(result):
        raise PackError(f"{name} contains duplicates")
    return result


def _relative_path(value: Any) -> PurePosixPath:
    path = PurePosixPath(_text(value, "file path", 240))
    if path.is_absolute() or "\\" in str(path) or any(part in ("", ".", "..") for part in str(value).split("/")):
        raise PackError("file path must be a normalized relative POSIX path")
    if not str(path).startswith("content/") or len(path.parts) < 2:
        raise PackError("file path must be inside content/")
    return path


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PackError(f"duplicate manifest key: {key}")
        result[key] = value
    return result


def validate_pack(directory: Path) -> dict[str, Any]:
    """Check scope, provenance and content before installation or activation."""
    root = Path(directory)
    if root.is_symlink() or not root.is_dir():
        raise PackError("pack directory is missing or is a symlink")
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise PackError("manifest.json is missing or is a symlink")
    if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
        raise PackError("manifest.json is too large")
    try:
        with manifest_path.open("rb") as handle:
            raw_manifest = handle.read(MAX_MANIFEST_BYTES + 1)
        if len(raw_manifest) > MAX_MANIFEST_BYTES:
            raise PackError("manifest.json is too large")
        manifest = json.loads(raw_manifest.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise PackError("manifest.json is invalid JSON") from exc

    _object(manifest, {"schema_version", "pack_id", "version", "language", "regions", "pack_scope", "sources", "files"}, "manifest")
    if manifest["schema_version"] != "fieldguide.pack/v1":
        raise PackError("unsupported pack schema")
    pack_id = _text(manifest["pack_id"], "pack_id", 64)
    if not PACK_ID_RE.fullmatch(pack_id):
        raise PackError("invalid pack_id")
    version = _text(manifest["version"], "version", 32)
    if len(version.split(".")) != 3 or not all(VERSION_RE.fullmatch(part) for part in version.split(".")):
        raise PackError("version must be numeric semver")
    if manifest["language"] not in ("ru", "en"):
        raise PackError("unsupported language")
    if not all(REGION_RE.fullmatch(item) for item in _string_list(manifest["regions"], "regions")):
        raise PackError("invalid region code")
    pilot = manifest["pack_scope"] == PILOT_SCOPE
    if pilot:
        if hashlib.sha256(raw_manifest).hexdigest() not in _PILOT_MANIFESTS:
            raise PackError("internal pilot manifest must match a pinned edition")
    elif manifest["pack_scope"] != "test_only":
        raise PackError("unsupported pack scope")

    sources = manifest["sources"]
    if not isinstance(sources, list) or not sources or len(sources) > 100:
        raise PackError("sources must be a nonempty list")
    source_ids: set[str] = set()
    for source in sources:
        _object(source, {"source_id", "title", "author", "edition", "source_uri", "rights_holder", "license_id", "attribution", "allowed_uses", "rights_basis", "rights_evidence", "reviewed_at"}, "source")
        source_id = _text(source["source_id"], "source_id", 64)
        if not PACK_ID_RE.fullmatch(source_id) or source_id in source_ids:
            raise PackError("invalid or duplicate source_id")
        source_ids.add(source_id)
        for name in ("title", "author", "edition", "rights_holder", "attribution", "rights_evidence"):
            _text(source[name], name)
        uri = _text(source["source_uri"], "source_uri")
        allowed_uses = _string_list(source["allowed_uses"], "allowed_uses")
        if pilot:
            if (not uri.startswith("urn:fieldguide:pilot:")
                    or source["rights_basis"] != "original_editorial"
                    or source["license_id"] != "internal-pilot-only"
                    or allowed_uses != [PILOT_SCOPE]):
                raise PackError("internal pilot requires original pilot-only editorial rights")
        else:
            if not uri.startswith("urn:fieldguide:test:"):
                raise PackError("test fixture must use a local test provenance URI")
            if source["rights_basis"] != "original_test_fixture" or source["license_id"] != "internal-test-only":
                raise PackError("test fixture must declare original internal-test-only rights")
            if allowed_uses != ["test"]:
                raise PackError("test fixture cannot authorize distribution")
        reviewed_at = _text(source["reviewed_at"], "reviewed_at", 10)
        try:
            date.fromisoformat(reviewed_at)
        except ValueError as exc:
            raise PackError("reviewed_at is not a valid date") from exc
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", reviewed_at):
            raise PackError("reviewed_at must be YYYY-MM-DD")

    files = manifest["files"]
    if not isinstance(files, list) or not files or len(files) > 1000:
        raise PackError("files must be a nonempty list")
    listed_paths: set[str] = set()
    referenced_sources: set[str] = set()
    for entry in files:
        _object(entry, {"path", "sha256", "bytes", "media_type", "source_id", "pages"}, "file")
        path = _relative_path(entry["path"])
        if str(path) in listed_paths:
            raise PackError("duplicate file path")
        listed_paths.add(str(path))
        if _text(entry["source_id"], "source_id", 64) not in source_ids:
            raise PackError("file references an unknown source")
        referenced_sources.add(entry["source_id"])
        formats = ("text/markdown",) if pilot else ("text/markdown", "application/pdf", "image/vnd.djvu", *BOOK_TYPES)
        if entry["media_type"] not in formats:
            raise PackError("unsupported pack media type")
        if type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= MAX_TEST_FILE_BYTES:
            raise PackError("invalid file size")
        if not isinstance(entry["sha256"], str) or not SHA256_RE.fullmatch(entry["sha256"]):
            raise PackError("invalid SHA-256")
        pages = entry["pages"]
        if not isinstance(pages, list) or not pages or len(pages) > 1000:
            raise PackError("pages must be a nonempty list")
        for index, page in enumerate(pages, 1):
            fields = {"index", "label", "ref"}
            if isinstance(page, dict) and "risk" in page:
                fields.add("risk")
            _object(page, fields, "page")
            if page.get("risk", "unclassified") not in PAGE_RISKS:
                raise PackError("invalid page risk")
            if type(page["index"]) is not int or page["index"] != index:
                raise PackError("page indexes must be contiguous from 1")
            _text(page["label"], "page label", 80)
            if page["ref"] != f"p{index}":
                raise PackError("page ref must be stable pN")
        file_path = root.joinpath(*path.parts)
        if any(part.is_symlink() for part in (file_path, *file_path.parents) if part != root and root in part.parents):
            raise PackError("file path contains a symlink")
        if not file_path.is_file():
            raise PackError("listed file is missing")
        if file_path.stat().st_size != entry["bytes"]:
            raise PackError("file size mismatch")
        digest = hashlib.sha256()
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != entry["sha256"]:
            raise PackError("file SHA-256 mismatch")
    if source_ids != referenced_sources:
        raise PackError("every declared source must have a file")
    actual_paths = {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() or path.is_symlink()}
    if actual_paths != listed_paths | {"manifest.json"}:
        raise PackError("pack contains unlisted or symlinked files")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate an offline FieldGuide knowledge pack")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        manifest = validate_pack(args.directory)
    except PackError as exc:
        print(f"invalid pack: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"valid pack ({manifest['pack_scope']}): {manifest['pack_id']} {manifest['version']} ({len(manifest['files'])} files)")


if __name__ == "__main__":
    main()
