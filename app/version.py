# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Installed-version metadata, SemVer 2.0.0 comparison and stable-release selection.

This module must stay standard-library only: the host-side updater (scripts/updater.py)
imports it so that the web application and the privileged updater share exactly the same
version semantics.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering
from pathlib import Path

DEV_VERSION = "0.0.0-dev"
APP_ROOT = Path(__file__).resolve().parent.parent
ARTIFACT_PREFIX = "selfhosted-runner-kit"
CHECKSUM_ASSET = "SHA256SUMS"

_IDENT = r"(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
_SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    rf"(?:-({_IDENT}(?:\.{_IDENT})*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?"
)
_MAX_LENGTH = 64


class VersionError(ValueError):
    pass


@total_ordering
@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: tuple[str, ...] = ()

    @property
    def is_stable(self) -> bool:
        return not self.prerelease

    def __str__(self) -> str:
        text = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            text += "-" + ".".join(self.prerelease)
        if self.build:
            text += "+" + ".".join(self.build)
        return text

    def _key(self):
        # SemVer 2.0.0 section 11: build metadata is ignored; a version without a
        # pre-release outranks the same version with one; numeric identifiers rank
        # below alphanumeric ones; a longer identifier list outranks its own prefix.
        parts = tuple((0, int(i), "") if i.isdigit() else (1, 0, i) for i in self.prerelease)
        return (self.major, self.minor, self.patch, 1 if not self.prerelease else 0, parts)

    def __eq__(self, other):
        return isinstance(other, Version) and self._key() == other._key()

    def __lt__(self, other):
        if not isinstance(other, Version):
            return NotImplemented
        return self._key() < other._key()

    def __hash__(self):
        return hash(self._key())


def parse_version(text, *, allow_v_prefix=False) -> Version:
    """Parse a strict SemVer 2.0.0 string. Raises VersionError for anything else."""
    if not isinstance(text, str):
        raise VersionError("Version must be a string.")
    value = text.strip()
    if allow_v_prefix and value[:1] == "v":
        value = value[1:]
    if not value or len(value) > _MAX_LENGTH:
        raise VersionError(f"Invalid version: {text!r}")
    match = _SEMVER.fullmatch(value)
    if not match:
        raise VersionError(f"Invalid version: {text!r}")
    major, minor, patch, pre, build = match.groups()
    return Version(int(major), int(minor), int(patch),
                   tuple(pre.split(".")) if pre else (), tuple(build.split(".")) if build else ())


@dataclass(frozen=True)
class InstalledVersion:
    raw: str
    parsed: Version | None
    development: bool

    def __str__(self) -> str:
        return self.raw


def installed_version(path: Path | None = None) -> InstalledVersion:
    """Read the packaged VERSION file; fall back to a safe development marker."""
    target = path or APP_ROOT / "VERSION"
    try:
        raw = target.read_text(encoding="utf-8").strip()
        parsed = parse_version(raw)
    except (OSError, UnicodeDecodeError, VersionError):
        return InstalledVersion(DEV_VERSION, parse_version(DEV_VERSION), True)
    return InstalledVersion(raw, parsed, raw == DEV_VERSION)


def artifact_name(version: Version | str) -> str:
    return f"{ARTIFACT_PREFIX}-{version}.tar.gz"


def _asset_names(release) -> set[str]:
    assets = release.get("assets")
    if not isinstance(assets, list):
        return set()
    return {a.get("name") for a in assets if isinstance(a, dict) and isinstance(a.get("name"), str)}


def eligible_release(release) -> Version | None:
    """Return the release's version when it is a published, stable, installable release."""
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        return None
    tag = release.get("tag_name")
    try:
        version = parse_version(tag, allow_v_prefix=True)
    except VersionError:
        return None
    if not version.is_stable or version.build:
        return None
    if {artifact_name(version), CHECKSUM_ASSET} - _asset_names(release):
        return None
    return version


def select_latest(releases):
    """Pick the highest eligible stable release by SemVer precedence.

    Returns (release, version, skipped) where skipped counts published stable releases that
    were ignored only because they lack the verifiable artifact assets. Release order and
    GitHub's own "latest" flag are deliberately ignored: a backported 1.9.1 published after
    2.0.0 must not shadow 2.0.0.
    """
    best = None
    skipped = 0
    for release in releases if isinstance(releases, list) else []:
        version = eligible_release(release)
        if version is None:
            if isinstance(release, dict) and not release.get("draft") and not release.get("prerelease"):
                try:
                    candidate = parse_version(release.get("tag_name"), allow_v_prefix=True)
                except VersionError:
                    continue
                if candidate.is_stable and not candidate.build:
                    skipped += 1
            continue
        if best is None or version > best[1]:
            best = (release, version)
    return (best[0], best[1], skipped) if best else (None, None, skipped)
