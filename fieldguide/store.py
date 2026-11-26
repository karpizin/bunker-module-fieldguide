"""Install and atomically activate validated local knowledge packs."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .packs import PACK_ID_RE, PackError, validate_pack


@dataclass(frozen=True)
class ActivePack:
    pack_id: str
    version: str
    directory: Path
    manifest: dict[str, Any]


class PackStore:
    def __init__(self, directory: Path):
        self.root = Path(directory)

    def _ensure_directories(self) -> None:
        for directory in (self.root, self.root / "packs", self.root / "active"):
            if directory.is_symlink():
                raise PackError("pack store contains a symlinked directory")
            directory.mkdir(parents=True, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise PackError("pack store directory is invalid")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._ensure_directories()
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.root / ".pack-lock", flags, 0o600)
        except OSError as exc:
            raise PackError("pack store lock is unavailable") from exc
        with os.fdopen(descriptor, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _version_directory(self, pack_id: str, version: str) -> Path:
        if (
            not isinstance(pack_id, str)
            or not PACK_ID_RE.fullmatch(pack_id)
            or not isinstance(version, str)
            or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version)
        ):
            raise PackError("invalid pack identity")
        parent = self.root / "packs" / pack_id
        if parent.is_symlink():
            raise PackError("pack directory is a symlink")
        return parent / version

    def _verified_version(self, pack_id: str, version: str) -> ActivePack:
        directory = self._version_directory(pack_id, version)
        if directory.is_symlink() or not directory.is_dir():
            raise PackError("installed pack version is missing or symlinked")
        manifest = validate_pack(directory)
        if manifest["pack_id"] != pack_id or manifest["version"] != version:
            raise PackError("installed pack identity mismatch")
        return ActivePack(pack_id, version, directory, manifest)

    def _activate_verified(self, active: ActivePack) -> None:
        pointer = {
            "schema_version": "fieldguide.active/v1",
            "pack_id": active.pack_id,
            "version": active.version,
            "manifest_sha256": hashlib.sha256((active.directory / "manifest.json").read_bytes()).hexdigest(),
        }
        active_dir = self.root / "active"
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=active_dir, prefix=".active-", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(pointer, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, active_dir / f"{active.pack_id}.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def install_and_activate(self, source: Path) -> ActivePack:
        source = Path(source)
        manifest = validate_pack(source)
        source_real = source.resolve()
        store_real = self.root.resolve()
        if source_real == store_real or source_real in store_real.parents or store_real in source_real.parents:
            raise PackError("source and store directories must not overlap")
        pack_id, version = manifest["pack_id"], manifest["version"]
        with self._locked():
            destination = self._version_directory(pack_id, version)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = Path(tempfile.mkdtemp(prefix=".incoming-", dir=destination.parent))
            try:
                shutil.copytree(source, temporary, dirs_exist_ok=True, symlinks=True)
                copied = validate_pack(temporary)
                if copied != manifest:
                    raise PackError("pack changed while being copied")
                if destination.exists() or destination.is_symlink():
                    installed = self._verified_version(pack_id, version)
                    if installed.manifest != manifest:
                        raise PackError("pack version already exists with different content")
                else:
                    os.rename(temporary, destination)
                active = self._verified_version(pack_id, version)
                self._activate_verified(active)
                return active
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)

    def activate_installed(self, pack_id: str, version: str) -> ActivePack:
        with self._locked():
            active = self._verified_version(pack_id, version)
            self._activate_verified(active)
            return active

    def get_active(self, pack_id: str) -> ActivePack | None:
        if not isinstance(pack_id, str) or not PACK_ID_RE.fullmatch(pack_id):
            raise PackError("invalid pack_id")
        if any(path.is_symlink() for path in (self.root, self.root / "packs", self.root / "active")):
            raise PackError("pack store contains a symlinked directory")
        pointer_path = self.root / "active" / f"{pack_id}.json"
        if pointer_path.is_symlink():
            raise PackError("active pointer is a symlink")
        if not pointer_path.exists():
            return None
        if pointer_path.stat().st_size > 4096:
            raise PackError("active pointer is too large")
        try:
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise PackError("active pointer is invalid") from exc
        if not isinstance(pointer, dict) or set(pointer) != {"schema_version", "pack_id", "version", "manifest_sha256"}:
            raise PackError("active pointer has invalid fields")
        if pointer["schema_version"] != "fieldguide.active/v1" or pointer["pack_id"] != pack_id:
            raise PackError("active pointer identity mismatch")
        active = self._verified_version(pack_id, pointer["version"])
        digest = hashlib.sha256((active.directory / "manifest.json").read_bytes()).hexdigest()
        if digest != pointer["manifest_sha256"]:
            raise PackError("active manifest was modified")
        return active


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage validated local FieldGuide knowledge packs")
    parser.add_argument("--store", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install").add_argument("source", type=Path)
    activation = commands.add_parser("activate")
    activation.add_argument("pack_id")
    activation.add_argument("version")
    commands.add_parser("status").add_argument("pack_id")
    args = parser.parse_args()
    store = PackStore(args.store)
    try:
        if args.command == "install":
            active = store.install_and_activate(args.source)
        elif args.command == "activate":
            active = store.activate_installed(args.pack_id, args.version)
        else:
            active = store.get_active(args.pack_id)
    except (OSError, PackError) as exc:
        print(f"pack operation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if active is None:
        print("inactive")
    else:
        print(f"active test pack: {active.pack_id} {active.version}")


if __name__ == "__main__":
    main()
