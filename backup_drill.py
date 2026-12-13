"""Create, verify, and restore a bounded, portable ZIP backup of selected files."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import unicodedata
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

MANIFEST = "backup-manifest.json"
FORMAT = 1
MAX_FILES = 1000
MAX_TOTAL = 1024**3
MAX_MANIFEST = 1024**2
CHUNK = 128 * 1024
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in "123456789¹²³"
}


class BackupError(ValueError):
    pass


def safe_relative(name: str) -> PurePosixPath:
    if not isinstance(name, str) or not name or len(name) > 500:
        raise BackupError("Invalid relative path length")
    for part in name.split("/"):
        if (not part or part in {".", ".."} or part[-1] in {" ", "."}
                or part.split(".")[0].upper() in RESERVED
                or any(ord(ch) < 32 or ch in '\\:*?"<>|' for ch in part)):
            raise BackupError(f"Unsafe path: {name!r}")
    return PurePosixPath(name)


def check_names(names):
    seen: set[tuple[str, ...]] = set()
    directories: set[tuple[str, ...]] = set()
    spellings: dict[tuple[str, ...], tuple[str, ...]] = {}
    for name in names:
        spelling = safe_relative(name).parts
        key = tuple(unicodedata.normalize("NFC", p).casefold() for p in spelling)
        prefixes = [key[:i] for i in range(1, len(key))]
        if key in seen or key in directories or any(p in seen for p in prefixes):
            raise BackupError(f"Conflicting path: {name!r}")
        for i, p in enumerate(prefixes, 1):
            if spellings.setdefault(p, spelling[:i]) != spelling[:i]:
                raise BackupError(f"Conflicting directory spelling: {name!r}")
        directories.update(prefixes)
        seen.add(key)


def source_path(root: Path, name: str) -> Path:
    path = root
    for part in safe_relative(name).parts:
        path = path / part
        if path.is_symlink():
            raise BackupError(f"Symbolic links are not backed up: {name!r}")
    if not path.is_file():
        raise BackupError(f"Not a regular file: {name!r}")
    return path


def stream(source, target=None, limit=MAX_TOTAL):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(CHUNK):
        size += len(chunk)
        if size > limit:
            raise BackupError("File exceeds expected byte limit")
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return size, digest.hexdigest()


def create(root: Path, archive: Path, names: list[str]) -> dict:
    root = root.resolve(strict=True)
    if not root.is_dir() or not 1 <= len(names) <= MAX_FILES:
        raise BackupError(f"Select 1–{MAX_FILES} files under a source directory")
    check_names(names)
    files = [(n, source_path(root, n)) for n in sorted(names)]
    if sum(p.stat().st_size for _, p in files) > MAX_TOTAL:
        raise BackupError("Selected files exceed the 1 GiB backup limit")
    # Exclusive creation ensures an existing archive is never truncated.
    fd = archive.open("xb")
    items = []
    total = 0
    try:
        with fd, ZipFile(fd, "w", compression=ZIP_DEFLATED) as z:
            for name, path in files:
                path = source_path(root, name)
                with path.open("rb") as r, z.open(f"files/{name}", "w") as w:
                    size, sha = stream(r, w, MAX_TOTAL - total)
                total += size
                items.append({"path": name, "size": size, "sha256": sha})
            encoded = json.dumps({"format": FORMAT, "files": items}, ensure_ascii=False).encode()
            if len(encoded) > MAX_MANIFEST:
                raise BackupError("Manifest too large")
            z.writestr(MANIFEST, encoded)
    except BaseException:
        archive.unlink()
        raise
    return {"files": len(items), "bytes": total, "archive": str(archive)}


def inspect_archive(z: ZipFile):
    entries = z.infolist()
    by_name = {entry.filename: entry for entry in entries}
    if len(by_name) != len(entries) or not 2 <= len(entries) <= MAX_FILES + 1:
        raise BackupError("Invalid ZIP member count")
    for entry in entries:
        mode = entry.external_attr >> 16
        if (entry.orig_filename != entry.filename or entry.is_dir()
                or stat.S_IFMT(mode) not in (0, stat.S_IFREG) or entry.flag_bits & 1):
            raise BackupError(f"Unsupported ZIP member: {entry.filename!r}")
    info = by_name.get(MANIFEST)
    if info is None or info.file_size > MAX_MANIFEST:
        raise BackupError("Missing or oversized manifest")
    with z.open(info) as handle:
        encoded = handle.read(MAX_MANIFEST + 1)
    if len(encoded) > MAX_MANIFEST:
        raise BackupError("Manifest too large")
    data = json.loads(encoded)
    if (not isinstance(data, dict) or data.get("format") != FORMAT
            or not isinstance(data.get("files"), list)):
        raise BackupError("Unsupported manifest format")
    files = data["files"]
    if not 1 <= len(files) <= MAX_FILES:
        raise BackupError("Invalid manifest file count")
    for item in files:
        if not isinstance(item, dict):
            raise BackupError("Invalid manifest file record")
        name, size, sha = item.get("path"), item.get("size"), item.get("sha256")
        safe_relative(name)
        if (type(size) is not int or not 0 <= size <= MAX_TOTAL
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)):
            raise BackupError(f"Invalid integrity metadata: {name!r}")
    check_names(item["path"] for item in files)
    expected_members = {MANIFEST} | {f'files/{item["path"]}' for item in files}
    if set(by_name) != expected_members:
        raise BackupError("Manifest does not match the ZIP members")
    total = sum(item["size"] for item in files)
    if total > MAX_TOTAL:
        raise BackupError("Backup exceeds the 1 GiB restore limit")
    for item in files:
        if by_name[f'files/{item["path"]}'].file_size != item["size"]:
            raise BackupError(f'Member size mismatch: {item["path"]!r}')
    return files, total


def check_members(z, files, dest: Path | None = None):
    for item in files:
        name = item["path"]
        with z.open(f"files/{name}") as source:
            if dest is None:
                size, sha = stream(source, limit=item["size"])
            else:
                output = dest.joinpath(*safe_relative(name).parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("xb") as target:
                    size, sha = stream(source, target, item["size"])
        if (size, sha) != (item["size"], item["sha256"]):
            raise BackupError(f"SHA-256 verification failed: {name!r}")


def verify(archive: Path) -> dict:
    with ZipFile(archive) as z:
        files, total = inspect_archive(z)
        check_members(z, files)
    return {"files": len(files), "bytes": total, "verified": True}


def restore(archive: Path, dest: Path) -> dict:
    with ZipFile(archive) as z:
        files, total = inspect_archive(z)
        # Only a freshly created directory under a trusted parent may be written.
        dest.mkdir()
        try:
            check_members(z, files, dest)
        except BaseException:
            shutil.rmtree(dest)
            raise
    return {"files": len(files), "bytes": total, "verified": True, "restored_to": str(dest)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    pack = sub.add_parser("create", help="Back up selected regular files")
    pack.add_argument("--source", type=Path, required=True)
    pack.add_argument("--archive", type=Path, required=True)
    pack.add_argument("files", nargs="+", help="Slash-separated paths relative to the source")
    review = sub.add_parser("verify", help="Check all file sizes and SHA-256 digests")
    review.add_argument("archive", type=Path)
    recover = sub.add_parser("restore", help="Restore into a new directory")
    recover.add_argument("archive", type=Path)
    recover.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create(args.source, args.archive, args.files)
        elif args.command == "verify":
            result = verify(args.archive)
        else:
            result = restore(args.archive, args.destination)
    except (OSError, ValueError, RuntimeError, BadZipFile, RecursionError) as exc:
        print(f"backup-drill: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
