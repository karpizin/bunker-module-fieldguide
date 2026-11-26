"""Build local development inputs without fetching files or exporting labels."""

import argparse
import hashlib
import json
import re
from pathlib import Path

from PIL import __version__ as pillow_version

from .photos import MAX_PHOTO_BYTES, sanitize_photo

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "pilot" / "visual-seed.json"


def prepare(registry: Path, raw_dir: Path, output: Path) -> dict:
    registry_bytes = registry.read_bytes()
    catalog = json.loads(registry_bytes)
    if (catalog["schema"], catalog["purpose"]) != ("fieldguide.visual-seed/v1", "development_only"):
        raise ValueError("expected a development-only visual seed")

    frames = {}
    metadata = []
    for record in catalog["records"]:
        case_id = record["id"]
        if not re.fullmatch(r"fg-seed-[0-9]{3}", case_id) or case_id in frames:
            raise ValueError("invalid or duplicate visual seed ID")
        source = raw_dir / f"{case_id}.jpg"
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"{case_id}: a local regular image is required")
        with source.open("rb") as image:
            raw = image.read(MAX_PHOTO_BYTES + 1)
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise ValueError(f"{case_id}: source SHA-256 mismatch")
        if record["source_sha1"] is not None and hashlib.sha1(raw).hexdigest() != record["source_sha1"]:
            raise ValueError(f"{case_id}: source SHA-1 mismatch")
        photo = sanitize_photo(raw)
        frames[case_id] = photo.jpeg
        metadata.append({
            "id": case_id,
            "sha256": hashlib.sha256(photo.jpeg).hexdigest(),
            "width": photo.width,
            "height": photo.height,
        })
    if not frames:
        raise ValueError("visual seed cannot be empty")

    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    for case_id, frame in frames.items():
        (output / f"{case_id}.jpg").write_bytes(frame)
    result = {
        "schema": "fieldguide.visual-seed-input/v1",
        "purpose": "development_only",
        "registry_sha256": hashlib.sha256(registry_bytes).hexdigest(),
        "pillow": pillow_version,
        "images": metadata,
    }
    (output / "manifest.json").write_text(json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_dir", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        result = prepare(REGISTRY, args.raw_dir, args.output)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"visual seed: {error}\n")
    print(f"prepared {len(result['images'])} local development images")


if __name__ == "__main__":
    main()
