#!/usr/bin/env python3
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Build the verifiable release artifacts consumed by the Update Manager.

Produces, for a release tag such as v1.2.3:
  selfhosted-runner-kit-1.2.3.tar.gz   tracked files only, one top-level directory, VERSION stamped
  SHA256SUMS                           "<sha256>  <file name>" lines, as written by sha256sum

The archive is reproducible: files are sorted, ownership and timestamps are normalised and the
gzip header carries no name or time, so rebuilding the same commit yields identical bytes.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.version import ARTIFACT_PREFIX, CHECKSUM_ASSET, VersionError, artifact_name, parse_version  # noqa: E402

EXCLUDED_PREFIXES = (".github/", "tests/")


class ReleaseBuildError(RuntimeError):
    pass


def _git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ReleaseBuildError(f"git {' '.join(args)} failed: {exc}") from exc


def build(root: Path, tag: str, output: Path) -> tuple[Path, Path]:
    try:
        version = parse_version(tag, allow_v_prefix=True)
    except VersionError as exc:
        raise ReleaseBuildError(f"Release tag must be a SemVer version such as v1.2.3: {exc}") from exc
    if version.build:
        raise ReleaseBuildError("Release tags must not carry build metadata (+...).")
    root = Path(root)
    files = sorted(name for name in _git(root, "ls-files", "-z").decode().split("\0")
                   if name and name != "VERSION" and not name.startswith(EXCLUDED_PREFIXES))
    if not files:
        raise ReleaseBuildError("The repository has no tracked files.")
    mtime = int(os.environ.get("SOURCE_DATE_EPOCH") or _git(root, "log", "-1", "--format=%ct").decode().strip())
    top = f"{ARTIFACT_PREFIX}-{version}"

    def add(archive: tarfile.TarFile, name: str, data: bytes, executable: bool) -> None:
        info = tarfile.TarInfo(f"{top}/{name}")
        info.size, info.mtime, info.mode = len(data), mtime, 0o755 if executable else 0o644
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        archive.addfile(info, io.BytesIO(data))

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        add(archive, "VERSION", f"{version}\n".encode(), False)
        for name in files:
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ReleaseBuildError(f"Refusing to package a non-regular file: {name}")
            add(archive, name, path.read_bytes(), bool(path.stat().st_mode & 0o111))
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    artifact = output / artifact_name(version)
    artifact.write_bytes(packed.getvalue())
    sums = output / CHECKSUM_ASSET
    sums.write_text(f"{hashlib.sha256(packed.getvalue()).hexdigest()}  {artifact.name}\n", encoding="utf-8")
    return artifact, sums


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", required=True, help="release tag, for example v1.2.3")
    parser.add_argument("--root", default=".", help="repository checkout of the tag")
    parser.add_argument("--output", default="dist")
    args = parser.parse_args(argv)
    try:
        artifact, sums = build(Path(args.root), args.tag, Path(args.output))
    except ReleaseBuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{artifact}\n{sums}\n{sums.read_text().strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
