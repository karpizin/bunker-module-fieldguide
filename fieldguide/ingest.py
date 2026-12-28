"""Deterministic page index for validated local packs."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import Any

from .books import EPUB, MEDIA_TYPES as BOOK_TYPES, BookError, book_pages
from .packs import PILOT_SCOPE, PackError
from .store import ActivePack, PackStore

PAGE_MARKER = re.compile(r"<!-- fieldguide-page: (p[1-9][0-9]*) -->")


class IngestError(ValueError):
    """An active pack cannot be indexed without losing citation integrity."""


def _markdown_pages(text: str, expected_refs: list[str]) -> list[str]:
    if "\x00" in text:
        raise IngestError("Markdown contains a NUL byte")
    lines = text.replace("\r\n", "\n").splitlines(keepends=True)
    markers: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        if line.startswith("<!-- fieldguide-page:"):
            match = PAGE_MARKER.fullmatch(line.strip())
            if match is None:
                raise IngestError("malformed page marker")
            markers.append((index, match.group(1)))
    if not markers:
        if len(expected_refs) != 1 or not text.strip():
            raise IngestError("multi-page Markdown requires page markers")
        return [text.strip()]
    if "".join(lines[: markers[0][0]]).strip():
        raise IngestError("content before first page marker")
    if [reference for _, reference in markers] != expected_refs:
        raise IngestError("page markers do not match manifest")
    pages = []
    for marker_index, (line_index, _) in enumerate(markers):
        next_line = markers[marker_index + 1][0] if marker_index + 1 < len(markers) else len(lines)
        page = "".join(lines[line_index + 1 : next_line]).strip()
        if not page:
            raise IngestError("page content is empty")
        pages.append(page)
    return pages


OCR_LANGUAGES = {"en": "eng", "ru": "rus"}


def _ocr_image(image: Path, label: str, language: str) -> str:
    ocr_language = OCR_LANGUAGES.get(language)
    if ocr_language is None:
        raise IngestError(f"{label} OCR for {language} is not supported")
    if not image.is_file() or not 0 < image.stat().st_size <= 12_000_000:
        raise IngestError(f"{label} OCR image is missing or exceeds limit")
    try:
        result = subprocess.run(
            ["tesseract", str(image), "stdout", "-l", ocr_language, "--oem", "1", "--psm", "6"],
            capture_output=True, timeout=30, check=True,
        )
        text = result.stdout.decode("utf-8").strip()
        if not text or len(text) > 100_000:
            raise IngestError(f"{label} OCR returned empty or oversized text")
        return text
    except FileNotFoundError as exc:
        raise IngestError("OCR requires Tesseract and the selected language data") from exc
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"{label} OCR timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise IngestError(f"{label} OCR failed") from exc
    except UnicodeDecodeError as exc:
        raise IngestError(f"{label} OCR returned invalid UTF-8") from exc


def _pdf_ocr(document: Path, index: int, directory: Path, language: str) -> str:
    if language not in OCR_LANGUAGES:
        raise IngestError(f"PDF page {index} has no text layer; OCR for {language} is not supported")
    image_base = directory / f"pdf-page-{index}"
    try:
        subprocess.run(
            ["pdftoppm", "-f", str(index), "-l", str(index), "-singlefile", "-scale-to", "2000", "-gray", str(document), str(image_base)],
            capture_output=True, timeout=20, check=True,
        )
    except FileNotFoundError as exc:
        raise IngestError("PDF OCR requires Poppler pdftoppm") from exc
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"PDF page {index} rendering timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise IngestError(f"PDF page {index} could not be rendered") from exc
    return _ocr_image(image_base.with_suffix(".pgm"), f"PDF page {index}", language)


def _pdf_pages(raw: bytes, expected_refs: list[str], language: str) -> list[tuple[str, str]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise IngestError("PDF ingest requires the pinned pypdf dependency") from exc
    try:
        reader = PdfReader(BytesIO(raw), strict=True)
        if reader.is_encrypted:
            raise IngestError("encrypted PDF is not supported")
        if len(reader.pages) != len(expected_refs) or len(reader.pages) > 100:
            raise IngestError("PDF page count does not match manifest")
        with tempfile.TemporaryDirectory(prefix="fieldguide-pdf-") as directory:
            document = Path(directory) / "verified.pdf"
            document.write_bytes(raw)
            pages = []
            for index, page in enumerate(reader.pages, 1):
                text = (page.extract_text() or "").strip()
                method = "pdf_text"
                if not text:
                    text = _pdf_ocr(document, index, Path(directory), language)
                    method = "pdf_ocr"
                if len(text) > 100_000:
                    raise IngestError(f"PDF page {index} text exceeds limit")
                pages.append((text, method))
            return pages
    except IngestError:
        raise
    except Exception as exc:
        raise IngestError("PDF could not be parsed safely") from exc


def _djvu_ocr(document: Path, index: int, directory: Path, language: str) -> str:
    if language not in OCR_LANGUAGES:
        raise IngestError(f"DjVu page {index} has no text layer; OCR for {language} is not supported")
    image = directory / f"page-{index}.ppm"
    try:
        subprocess.run(
            ["ddjvu", "-format=ppm", "-size=2000x2000", f"-page={index}", str(document), str(image)],
            capture_output=True, timeout=20, check=True,
        )
        return _ocr_image(image, f"DjVu page {index}", language)
    except FileNotFoundError as exc:
        raise IngestError("DjVu OCR requires ddjvu and Tesseract with English data") from exc
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"DjVu page {index} OCR timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise IngestError(f"DjVu page {index} OCR failed") from exc


def _djvu_pages(raw: bytes, expected_refs: list[str], language: str) -> list[tuple[str, str]]:
    with tempfile.TemporaryDirectory(prefix="fieldguide-djvu-") as directory:
        document = Path(directory) / "verified.djvu"
        document.write_bytes(raw)
        try:
            count_result = subprocess.run(
                ["djvused", str(document), "-e", "n"],
                capture_output=True, text=True, timeout=10, check=True,
            )
            count = int(count_result.stdout.strip())
            if count != len(expected_refs) or count > 100:
                raise IngestError("DjVu page count does not match manifest")
            pages = []
            for index in range(1, count + 1):
                result = subprocess.run(
                    ["djvutxt", f"--page={index}", str(document)],
                    capture_output=True, timeout=10, check=True,
                )
                text = result.stdout.decode("utf-8").strip()
                method = "djvu_text"
                if not text:
                    text = _djvu_ocr(document, index, Path(directory), language)
                    method = "djvu_ocr"
                if len(text) > 100_000:
                    raise IngestError(f"DjVu page {index} text exceeds limit")
                pages.append((text, method))
            return pages
        except IngestError:
            raise
        except FileNotFoundError as exc:
            raise IngestError("DjVuLibre tools are unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise IngestError("DjVu extraction timed out") from exc
        except subprocess.CalledProcessError as exc:
            raise IngestError("DjVu could not be parsed safely") from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise IngestError("DjVu returned invalid page text or count") from exc


def _book_pages(raw: bytes, media_type: str, declared: list[dict[str, Any]]) -> list[tuple[str, str]]:
    try:
        pages = book_pages(raw, media_type)
    except BookError as exc:
        raise IngestError(f"book could not be read: {exc}") from exc
    if len(pages) != len(declared):
        raise IngestError(f"book has {len(pages)} pages, the manifest declares {len(declared)}")
    for page, (label, _) in zip(declared, pages):
        # The label is the citation of a book: it must name the chapter.
        if page["label"] != label:
            raise IngestError(f"book page {page['ref']} is {label!r}, the manifest calls it {page['label']!r}")
    method = "epub_text" if media_type == EPUB else "fb2_text"
    return [(text, method) for _, text in pages]


def page_metadata(active: ActivePack) -> Iterator[dict[str, Any]]:
    if active.manifest["pack_scope"] not in ("test_only", PILOT_SCOPE):
        raise IngestError("pack scope cannot be indexed")
    sources = {source["source_id"]: source for source in active.manifest["sources"]}
    canonical_manifest = json.dumps(active.manifest, sort_keys=True, separators=(",", ":"))
    manifest_digest = hashlib.sha256(canonical_manifest.encode("utf-8")).hexdigest()
    for entry in sorted(active.manifest["files"], key=lambda item: item["path"]):
        source = sources[entry["source_id"]]
        for page in entry["pages"]:
            yield {
                "schema_version": "fieldguide.page-index/v3",
                "citation_id": f"{active.pack_id}@{active.version}:{entry['path']}#{page['ref']}",
                "pack_id": active.pack_id,
                "pack_version": active.version,
                "pack_manifest_sha256": manifest_digest,
                "language": active.manifest["language"],
                "regions": active.manifest["regions"],
                "source_id": source["source_id"],
                "source_title": source["title"],
                "source_uri": source["source_uri"],
                "path": entry["path"],
                "page_ref": page["ref"],
                "page_label": page["label"],
                "risk": page.get("risk", "unclassified"),
                "content_sha256": entry["sha256"],
            }


def extract_pages(active: ActivePack) -> list[dict[str, Any]]:
    metadata = page_metadata(active)
    output: list[dict[str, Any]] = []
    for entry in sorted(active.manifest["files"], key=lambda item: item["path"]):
        raw = active.directory.joinpath(*entry["path"].split("/")).read_bytes()
        if len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise IngestError("source file changed during indexing")
        expected_refs = [page["ref"] for page in entry["pages"]]
        if entry["media_type"] == "text/markdown":
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise IngestError("Markdown must be UTF-8") from exc
            pages = [(page, "markdown") for page in _markdown_pages(text, expected_refs)]
        elif entry["media_type"] == "application/pdf":
            pages = _pdf_pages(raw, expected_refs, active.manifest["language"])
        elif entry["media_type"] == "image/vnd.djvu":
            pages = _djvu_pages(raw, expected_refs, active.manifest["language"])
        elif entry["media_type"] in BOOK_TYPES:
            pages = _book_pages(raw, entry["media_type"], entry["pages"])
        else:
            raise IngestError("unsupported ingest media type")
        if len(pages) != len(expected_refs):
            raise IngestError("extracted page count does not match manifest")
        for page_text, extraction_method in pages:
            output.append({
                **next(metadata),
                "extraction_method": extraction_method,
                "text": page_text,
            })
    return output


def build_index(store: PackStore, pack_id: str, destination: Path) -> tuple[int, str]:
    active = store.get_active(pack_id)
    if active is None:
        raise IngestError("pack is not active")
    records = extract_pages(active)
    if not records:
        raise IngestError("active pack has no pages")
    destination = Path(destination)
    if active.directory.resolve() == destination.resolve() or active.directory.resolve() in destination.resolve().parents:
        raise IngestError("index output cannot be inside the active pack")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent, prefix=".page-index-", delete=False) as handle:
            temporary = Path(handle.name)
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return len(records), hashlib.sha256(destination.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a deterministic index from an active test pack")
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--pack", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        count, digest = build_index(PackStore(args.store), args.pack, args.output)
    except (IngestError, OSError, PackError) as exc:
        print(f"ingest failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"indexed {count} pages; sha256={digest}")


if __name__ == "__main__":
    main()
