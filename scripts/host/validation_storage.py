"""Read-only Windows disk sizing for the post-thesis validation campaign."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

GIB = 1024**3


def size_record(size):
    return {"bytes": size, "gib": round(size / GIB, 3)}


def emit(kind, **payload):
    print(kind, json.dumps(payload, ensure_ascii=False))


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def classify(path):
    name = path.name.casefold()
    parents = "/".join(part.casefold() for part in path.parts[:-1])
    if "checkpoint_" in name:
        return "checkpoint"
    if any(k in parents for k in ("_run_failed_", "_mesh_failed_", "failed_attempt_", "_failed_")):
        return "failed_attempt"
    if any(k in parents + "/" + name for k in (".tmp_", "_copy_pending", ".copy_tmp_", ".copy_bak_",
                                                   "__pycache__", "/scratch/")):
        return "temporary"
    if any(k in parents for k in (".prev_", "reports_prev_", "_prev_", "/work/")):
        return "archived_or_working_copy"
    return "other"


def walk(root, *, hash_duplicates):
    directory_total, categories, physical = Counter(), Counter(), set()
    h5_sizes = defaultdict(list)
    errors = []

    def record_error(exc):
        errors.append(str(exc))

    for parent, dirs, files in os.walk(root, followlinks=False, onerror=record_error):
        directory = Path(parent)
        for name in list(dirs):
            child = directory / name
            try:
                if child.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    dirs.remove(name)
                    emit("SKIP_REPARSE_POINT", path=str(child))
            except OSError as exc:
                dirs.remove(name)
                record_error(exc)
        for name in files:
            path = directory / name
            try:
                details = path.lstat()
                if details.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
            except OSError as exc:
                record_error(exc)
                continue
            rel = path.relative_to(root)
            key = (details.st_dev, details.st_ino)
            if details.st_ino and key in physical:
                categories["hard_link_logical_bytes"] += details.st_size
                continue
            physical.add(key)
            categories[classify(rel)] += details.st_size
            directory_total[rel.parts[0] if len(rel.parts) > 1 else "<root files>"] += details.st_size
            if len(rel.parts) > 2 and rel.parts[1] in ("runs", "meshes", "geometries", "studies", "queues"):
                directory_total["/".join(rel.parts[:2])] += details.st_size
            if hash_duplicates and name.lower().endswith((".cas.h5", ".dat.h5", ".msh.h5")):
                h5_sizes[details.st_size].append(path)
    for name, size in sorted(directory_total.items()):
        emit("DIRECTORY", path=str(root / name), **size_record(size))
    for name, size in sorted(categories.items()):
        emit("ARTIFACT_CLASS", name=name, **size_record(size))
    if hash_duplicates:
        duplicate_size = 0
        groups = 0
        for size, paths in h5_sizes.items():
            if len(paths) < 2:
                continue
            matches = defaultdict(list)
            for path in paths:
                try:
                    matches[digest(path)].append(path)
                except OSError as exc:
                    record_error(exc)
            for sha, peers in matches.items():
                if len(peers) > 1:
                    groups += 1
                    duplicate_size += size * (len(peers) - 1)
                    if groups <= 10:
                        emit("SAME_CONTENT", sha256=sha, copies=len(peers),
                             representative_paths=[str(p) for p in peers[:4]], **size_record(size))
        emit("DUPLICATE_CONTENT_TOTAL", groups=groups, **size_record(duplicate_size))
    if errors:
        emit("READ_ERRORS", count=len(errors), examples=errors[:10])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="C:/ro_data_mfbo")
    parser.add_argument("--hash-duplicates", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Run only in Windows Python.")
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    if not mask:
        raise OSError("Windows drive inventory unavailable.")
    for i in range(26):
        if not mask & (1 << i):
            continue
        name = f"{chr(65+i)}:/"
        if ctypes.windll.kernel32.GetDriveTypeW(name) in (2, 3, 6):
            try:
                usage = shutil.disk_usage(name)
                emit("DRIVE", name=name, total=size_record(usage.total), free=size_record(usage.free))
            except OSError as exc:
                emit("DRIVE_UNAVAILABLE", name=name, error=str(exc))
    root = Path(args.root).resolve(strict=True)
    walk(root, hash_duplicates=args.hash_duplicates)
    emit("PLANNING", preferred_available_gib=250, default_runtime_reserve_gib=30,
         estimated_seed3_additional_gib=[15, 30],
         accounting="seed-3 range is a planning allowance, not an observed footprint")


if __name__ == "__main__":
    main()
