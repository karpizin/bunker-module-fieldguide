"""Resume local OCR of pinned PDF pages without altering the archive."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from fieldguide.library import file_sha256


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--source", required=True)
    parser.add_argument("--previous", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    sources = [json.loads(line) for line in args.inventory.read_bytes().splitlines() if line.strip()]
    if not re.fullmatch(r"[a-z0-9-]+", args.source):
        parser.error("invalid source ID")
    matches = [source for source in sources if source["id"] == args.source]
    if len(matches) != 1 or matches[0]["kind"] != "pdf":
        parser.error("expected exactly one PDF inventory entry")
    source = matches[0]
    original = Path(source["path"])
    if original.is_symlink() or original.stat().st_size != source["bytes"] or file_sha256(original) != source["sha256"]:
        parser.error("original does not match its inventory pin")
    args.output.mkdir(exist_ok=True)
    count = 0
    with (args.output / ".ocr-running").open("x") as lock:
        lock.write(str(os.getpid()))
    try:
        env = dict(os.environ, OMP_THREAD_LIMIT="1")
        for ref in source["missing_native_refs"]:
            if not re.fullmatch(r"p[1-9][0-9]*", ref):
                continue
            for path in (args.previous / f"{args.source}-{ref}.json", args.output / f"{args.source}-{ref}.json"):
                if path.is_file():
                    existing = json.loads(path.read_bytes())
                    if existing.get("id") == args.source and existing.get("ref") == ref and existing.get("text", "").strip():
                        break
            else:
                page = ref[1:]
                path = args.output / f"{args.source}-{ref}.json"
                if path.exists():
                    continue
                image = subprocess.run(["pdftoppm", "-f", page, "-l", page, "-r", "200", "-gray", str(original)],
                                       check=True, capture_output=True, timeout=45).stdout
                text = subprocess.run(["tesseract", "stdin", "stdout", "-l", "rus+eng"], input=image,
                                      check=True, capture_output=True, timeout=60, env=env).stdout.decode()
                record = {"id": args.source, "ref": ref, "text": text, "method": "ocr",
                          "status": "needs_visual_check" if text.strip() else "no_ocr_text",
                          "source_sha256": source["sha256"]}
                with tempfile.NamedTemporaryFile(dir=args.output) as staged:
                    staged.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
                    staged.flush()
                    os.link(staged.name, path)
                count += 1
    finally:
        (args.output / ".ocr-running").unlink()
    print(json.dumps({"source": args.source, "source_sha256": source["sha256"], "new_pages": count,
                      "status": "needs_visual_check"}))


if __name__ == "__main__":
    main()
