"""Resume local OCR of pinned PDF and DjVu pages without altering the archive."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from fieldguide.library import file_sha256


def page_command(source: dict, original: Path, page: str) -> list[str]:
    if source["kind"] == "pdf":
        return ["pdftoppm", "-f", page, "-l", page, "-r", "200", "-gray", str(original)]
    if source["kind"] == "djvu":
        return ["ddjvu", "-format=pgm", f"-page={page}", "-size=1800x2300", str(original), "-"]
    raise ValueError("only PDF and DjVu inventories are supported")


def matches(record: dict, source: dict, ref: str) -> bool:
    return (isinstance(record, dict) and record.get("id") == source["id"] and record.get("ref") == ref
            and record.get("source_sha256") == source["sha256"] and isinstance(record.get("text"), str))


def recognize(source: dict, previous: Path | None, output: Path) -> dict:
    original = Path(source["path"])
    if original.is_symlink() or original.stat().st_size != source["bytes"] or file_sha256(original) != source["sha256"]:
        raise ValueError("original does not match its inventory pin")
    key = source["id"]
    refs = source["missing_native_refs"]
    if not isinstance(refs, list) or len(set(refs)) != len(refs) or any(
            not re.fullmatch(r"p[1-9][0-9]*", ref) or int(ref[1:]) > source["segments"] for ref in refs):
        raise ValueError("invalid page map")
    count = reused = with_text = 0
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    failures = []
    for ref in refs:
        path = output / f"{key}-{ref}.json"
        if path.exists() or path.is_symlink():
            record = None if path.is_symlink() else json.loads(path.read_bytes())
            if not matches(record, source, ref):
                raise ValueError(f"existing page does not match its original: {ref}")
            reused += 1
        else:
            prior = previous / path.name if previous else None
            stored = json.loads(prior.read_bytes()) if prior and prior.is_file() and not prior.is_symlink() else None
            if matches(stored, source, ref):
                record = stored
                reused += 1
            else:
                try:
                    image = subprocess.run(page_command(source, original, ref[1:]),
                                           check=True, capture_output=True, timeout=45).stdout
                    text = subprocess.run(["tesseract", "stdin", "stdout", "-l", "rus+eng"], input=image,
                                          check=True, capture_output=True, timeout=60, env=env).stdout.decode()
                except (subprocess.SubprocessError, UnicodeError) as error:
                    failures.append({"ref": ref, "error": type(error).__name__})
                    continue
                count += 1
                record = {"id": key, "ref": ref, "text": text, "method": "ocr",
                          "status": "needs_visual_check" if text.strip() else "no_ocr_text",
                          "source_sha256": source["sha256"]}
            with tempfile.NamedTemporaryFile(dir=output) as staged:
                staged.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
                staged.flush()
                os.link(staged.name, path)
        with_text += bool(record["text"].strip())
    return {"source": key, "source_sha256": source["sha256"], "requested_pages": len(refs), "new_pages": count,
            "reused_pages": reused, "pages_with_text": with_text, "failed_pages": failures,
            "status": "ocr_incomplete" if failures else "needs_visual_check"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--source", required=True, action="append")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    all_sources = [json.loads(line) for line in args.inventory.read_bytes().splitlines() if line.strip()]
    if len(set(args.source)) != len(args.source) or any(not re.fullmatch(r"[a-z0-9-]+", key) for key in args.source):
        parser.error("expected unique and valid source IDs")
    selected = []
    for key in args.source:
        candidates = [row for row in all_sources if row["id"] == key and row["kind"] in ("pdf", "djvu")]
        if len(candidates) != 1:
            parser.error(f"expected exactly one PDF or DjVu inventory entry for {key}")
        selected.extend(candidates)
    if len({row.get("edition", row["id"]) for row in selected}) != len(selected):
        parser.error("choose at most one format per edition")
    args.output.mkdir(exist_ok=True)
    lock = args.output / ".ocr-running"
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        failed = False
        for source in selected:
            print(json.dumps({"source": source["id"], "status": "started"}), flush=True)
            try:
                report = recognize(source, args.previous, args.output)
            except (OSError, ValueError) as error:
                report = {"source": source["id"], "status": "source_blocked", "reason": str(error)}
            failed |= report["status"] != "needs_visual_check"
            print(json.dumps(report, ensure_ascii=False), flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
