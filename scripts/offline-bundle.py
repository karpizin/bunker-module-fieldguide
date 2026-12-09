"""Export and validate a self-contained FieldGuide container image."""

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


SCHEMA = "fieldguide.offline-image/v1"
PILOT_SCHEMA = "fieldguide.internal-pilot-bundle/v1"
LIBRARY_SCHEMA = "fieldguide.offline-library/v1"
PLATFORMS = {"linux/amd64", "linux/arm64"}
ARCHIVE = "fieldguide-image.tar"
MANIFEST = "manifest.json"
PACK_DIRECTORY = "internal-pack"
LIBRARY_FILE = "fieldguide-library.sqlite3"
SMOKE = Path(__file__).resolve().with_name("offline-smoke.sh")
sys.path.insert(0, str(SMOKE.parents[1]))

from fieldguide.inference import Ollama
from fieldguide.library import LibrarySearch
from fieldguide.packs import PILOT_SCOPE, validate_pack


def docker_info(*args):
    output = subprocess.check_output(["docker", *args], text=True)
    return json.loads(output)


def image_info(image):
    return docker_info("image", "inspect", "--format", "{{json .}}", image)


def platform(info):
    return f"{info['Os']}/{info['Architecture']}"


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pack_descriptor(path):
    manifest = validate_pack(path)
    if manifest["pack_scope"] != PILOT_SCOPE or manifest["pack_id"] != "camp-basics-pilot":
        raise ValueError("expected a pinned internal camp-basics pilot")
    descriptor = {
        "pack_id": manifest["pack_id"],
        "version": manifest["version"],
        "manifest_sha256": sha256(path / MANIFEST),
    }
    return descriptor, [MANIFEST, *(entry["path"] for entry in manifest["files"])]


def library_descriptor(database, expected_sha256):
    if database.is_symlink() or not database.is_file():
        raise ValueError("library database must be a regular file")
    library = LibrarySearch.load(database, expected_sha256, Ollama("http://127.0.0.1:1"), None)
    fields = ("library_id", "version", "manifest_sha256", "model", "model_digest", "dimension")
    if library.metadata.get("distribution") != "release" or not all(library.metadata.get(key) for key in fields):
        raise ValueError("only an explicitly release-classified library can be paired")
    return {"sha256": expected_sha256, "bytes": database.stat().st_size,
            **{key: library.metadata[key] for key in fields}}


def export(image, target, *, internal_pack=None, library=None, library_sha256=None):
    if target.exists() or target.is_symlink():
        raise ValueError("output path already exists")
    if bool(library) != bool(library_sha256) or (internal_pack and library):
        raise ValueError("provide --library and --library-sha256 together, instead of --internal-pack")
    pilot = pack_descriptor(internal_pack) if internal_pack is not None else None
    generation = library_descriptor(library, library_sha256) if library is not None else None
    info = image_info(image)
    image_id = info["Id"]
    image_platform = platform(info)
    if image_platform not in PLATFORMS:
        raise ValueError(f"unsupported image platform: {image_platform}")

    with tempfile.TemporaryDirectory(prefix=".fieldguide-", dir=target.parent) as stage:
        bundle = Path(stage) / "bundle"
        bundle.mkdir()
        if pilot is not None:
            descriptor, paths = pilot
            for name in paths:
                copy = bundle / PACK_DIRECTORY / name
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(internal_pack / name, copy)
            if pack_descriptor(bundle / PACK_DIRECTORY)[0] != descriptor:
                raise ValueError("knowledge pack changed during export")
        if generation is not None:
            destination = bundle / LIBRARY_FILE
            shutil.copyfile(library, destination)
            if library_descriptor(destination, library_sha256) != generation:
                raise ValueError("library generation changed during export")
        archive = bundle / ARCHIVE
        # Save by ID so loading the bundle does not assign a deployment tag.
        subprocess.run(["docker", "image", "save", "-o", str(archive), image_id], check=True)
        manifest = {
            "schema": PILOT_SCHEMA if pilot is not None else LIBRARY_SCHEMA if generation is not None else SCHEMA,
            "platform": image_platform,
            "image_id": image_id,
            "archive_sha256": sha256(archive),
        }
        if pilot is not None:
            manifest["internal_pack"] = descriptor
        if generation is not None:
            manifest["library"] = generation
        (bundle / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        bundle.rename(target)
    print(f"exported {image_id} ({image_platform}) to {target}", flush=True)


def verify(bundle, require_absent, *, internal_pilot=False, library_sha256=None, bundle_manifest_sha256=None):
    if internal_pilot and library_sha256:
        raise ValueError("provide --internal-pilot or --library-sha256, not both")
    expected_entries = {MANIFEST, ARCHIVE} | ({PACK_DIRECTORY} if internal_pilot else set())
    if library_sha256:
        expected_entries.add(LIBRARY_FILE)
    if bundle.is_symlink() or {entry.name for entry in bundle.iterdir()} != expected_entries:
        raise ValueError("unexpected bundle contents; use --internal-pilot or --library-sha256 for paired bundles")
    manifest_path, archive = bundle / MANIFEST, bundle / ARCHIVE
    if any(path.is_symlink() or not path.is_file() for path in (manifest_path, archive)):
        raise ValueError("bundle manifest and image archive must be regular files")
    manifest_bytes = manifest_path.read_bytes()
    if library_sha256 and not bundle_manifest_sha256:
        raise ValueError("paired library requires --bundle-manifest-sha256 from outside the bundle")
    if bundle_manifest_sha256 and hashlib.sha256(manifest_bytes).hexdigest() != bundle_manifest_sha256:
        raise ValueError("bundle manifest SHA-256 mismatch")
    manifest = json.loads(manifest_bytes)
    expected_fields = {"schema", "platform", "image_id", "archive_sha256"}
    if internal_pilot:
        expected_fields.add("internal_pack")
    if library_sha256:
        expected_fields.add("library")
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected_fields
        or manifest.get("schema") != (PILOT_SCHEMA if internal_pilot else LIBRARY_SCHEMA if library_sha256 else SCHEMA)
        or manifest.get("platform") not in ("linux/amd64", "linux/arm64")
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(manifest.get("image_id")))
        or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("archive_sha256")))
    ):
        raise ValueError("invalid offline bundle manifest")
    smoke = ["bash", str(SMOKE), manifest["image_id"]]
    if internal_pilot:
        pack = bundle.absolute() / PACK_DIRECTORY
        descriptor, _ = pack_descriptor(pack)
        if descriptor != manifest["internal_pack"]:
            raise ValueError("internal knowledge pack pin mismatch")
        if "," in str(pack):
            raise ValueError("internal knowledge pack path cannot contain a comma")
        smoke.append(str(pack))
    if library_sha256:
        database = bundle.absolute() / LIBRARY_FILE
        if "," in str(database):
            raise ValueError("library database path cannot contain a comma")
        if library_descriptor(database, library_sha256) != manifest["library"]:
            raise ValueError("library generation pin mismatch")
        smoke.extend(("--library", str(database), library_sha256))
    if sha256(archive) != manifest["archive_sha256"]:
        raise ValueError("image archive SHA-256 mismatch")

    server_platform = subprocess.check_output(
        ["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"], text=True
    ).strip()
    if server_platform != manifest["platform"]:
        raise ValueError(f"bundle targets {manifest['platform']}, Docker is {server_platform}")
    image_id = manifest["image_id"]
    if require_absent:
        existing = subprocess.check_output(
            ["docker", "image", "ls", "--all", "--no-trunc", "--format", "{{.ID}}"], text=True
        )
        if image_id in existing.splitlines():
            raise ValueError("image already exists; cannot verify a clean import")
    subprocess.run(["docker", "image", "load", "-i", str(archive)], check=True)
    if platform(image_info(image_id)) != manifest["platform"]:
        raise ValueError("loaded image platform does not match manifest")
    subprocess.run(smoke, check=True)
    print(f"verified {image_id} ({manifest['platform']}) offline")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("export")
    pack.add_argument("image")
    pack.add_argument("directory", type=Path)
    pack.add_argument("--internal-pack", type=Path, help="add a pinned internal camp-basics pack")
    pack.add_argument("--library", type=Path, help="add a release-classified SQLite generation")
    pack.add_argument("--library-sha256", help="trusted generation SHA-256 from release preparation")
    check = commands.add_parser("verify")
    check.add_argument("directory", type=Path)
    check.add_argument("--require-absent", action="store_true")
    check.add_argument("--internal-pilot", action="store_true", help="explicitly test a paired internal bundle")
    check.add_argument("--library-sha256", help="trusted generation SHA-256 from outside the bundle")
    check.add_argument("--bundle-manifest-sha256", help="trusted bundle manifest SHA-256 from outside the bundle")
    args = parser.parse_args()
    try:
        if args.command == "export":
            export(args.image, args.directory, internal_pack=args.internal_pack,
                   library=args.library, library_sha256=args.library_sha256)
        else:
            verify(args.directory, args.require_absent, internal_pilot=args.internal_pilot,
                   library_sha256=args.library_sha256, bundle_manifest_sha256=args.bundle_manifest_sha256)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"offline bundle: {exc}\n")


if __name__ == "__main__":
    main()
