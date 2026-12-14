#!/usr/bin/env python3
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Host-side updater for Self-hosted Runner Kit (standard library only, runs as root).

The web panel never installs anything: it only drops a small request file. This script, started
by a systemd path unit or run by an administrator, re-validates everything itself:

  1. resolve the requested release from the configured GitHub repository (stable, published,
     newer than the installed version) and download its tarball and SHA256SUMS
  2. verify the checksum, unpack with strict path/type checks and confirm the VERSION inside
  3. refuse a compose.yaml that would publish a port beyond loopback
  4. back up code, .env and the SQLite database, then verify the backup
  5. switch the code tree, rebuild and recreate only the panel container, wait for health
  6. on any failure after the switch: restore code, image and (only if migrated) the database

Subcommands: install-helper, apply, update, rollback, status.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import smtplib
import sqlite3
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.version import (  # noqa: E402
    ARTIFACT_PREFIX, CHECKSUM_ASSET, Version, VersionError, artifact_name, eligible_release,
    installed_version, parse_version, select_latest,
)

DEFAULT_ROOT = Path("/opt/selfhosted-runner-kit")
DEFAULT_STATE = Path("/var/lib/selfhosted-runner-kit")
CONTAINER = "selfhosted-runner-kit"
SERVICE = "panel"
IMAGE = "selfhosted-runner-kit"
DB_NAME = "runner-kit.sqlite3"
MANAGED_PATHS = ("app", "scripts", "systemd", "docs", "compose.yaml", "Dockerfile", "requirements.txt",
                 ".dockerignore", ".env.example", "VERSION", "README.md", "LICENSE", "SECURITY.md",
                 "CONTRIBUTING.md")
REQUIRED_IN_RELEASE = ("Dockerfile", "compose.yaml", "requirements.txt", "VERSION", "app/main.py",
                       "app/version.py", "scripts/updater.py")
REQUIRED_IN_BACKUP = ("compose.yaml", "Dockerfile", "app/main.py")
UNIT_FILES = ("selfhosted-runner-kit-update.service", "selfhosted-runner-kit-update.path",
              "selfhosted-runner-kit-prune.service", "selfhosted-runner-kit-prune.timer")
HELPER_UNITS = UNIT_FILES[:2]
PATH_UNIT = "selfhosted-runner-kit-update.path"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
MAX_MEMBERS = 5000
MAX_CHECKSUM_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 64 * 1024
KEEP_BACKUPS = 3
KEEP_LOGS = 20
HISTORY_MIRROR = 50
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SECRET_KEY_PATTERN = re.compile(r"PASSWORD|SECRET|TOKEN|KEY|HASH", re.IGNORECASE)
# Phases before the live installation is touched; an interruption there needs no rollback.
SAFE_PHASES = ("started", "downloading", "staged", "backed_up")
FAILURE_OUTCOMES = ("failed", "rolled_back", "rollback_failed")


class UpdateFailure(Exception):
    """An expected failure whose message is safe to show to the administrator."""


class Busy(UpdateFailure):
    pass


class Skipped(Exception):
    pass


class HttpNotFound(Exception):
    pass


@dataclass
class Config:
    root: Path = DEFAULT_ROOT
    state: Path = DEFAULT_STATE
    prune_lock: Path = Path("/run/lock/selfhosted-runner-kit-prune.lock")
    unit_dir: Path = Path("/etc/systemd/system")
    health_url: str = "http://127.0.0.1:8080/healthz"
    health_timeout: float = 180.0
    health_interval: float = 3.0
    lock_wait: float = 1800.0
    min_free_bytes: int = 512 * 1024 * 1024
    require_root: bool = True

    @property
    def updates(self) -> Path:
        return self.root / "data" / "updates"

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def db(self) -> Path:
        return self.root / "data" / DB_NAME


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class Runner:
    """Runs external commands; replaced by a fake in tests."""

    def run(self, args, timeout=120, cwd=None) -> Result:
        try:
            done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            return Result(124, "", f"timed out after {timeout}s")
        except OSError as exc:
            return Result(127, "", str(exc))
        return Result(done.returncode, done.stdout, done.stderr)


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError("refusing to follow a redirect to a non-HTTPS URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Http:
    """HTTPS-only client for the GitHub release API; replaced by a fake in tests."""

    def __init__(self, timeout=60):
        self.timeout = timeout
        self.opener = urllib.request.build_opener(_HttpsOnly)

    def _open(self, url, accept):
        if not url.lower().startswith("https://"):
            raise UpdateFailure("Refusing to contact a non-HTTPS release URL.")
        request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "selfhosted-runner-kit-updater",
                                                       "X-GitHub-Api-Version": "2022-11-28"})
        try:
            return self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise HttpNotFound(url) from exc
            raise UpdateFailure(f"The release server returned HTTP {exc.code}.") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise UpdateFailure(f"Could not reach the release server: {exc}") from exc

    def get_json(self, url):
        with self._open(url, "application/vnd.github+json") as response:
            data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise UpdateFailure("The release server response is too large.")
        try:
            return json.loads(data)
        except ValueError as exc:
            raise UpdateFailure("The release server returned invalid JSON.") from exc

    def download(self, url, dest: Path, max_bytes) -> str:
        digest, size = hashlib.sha256(), 0
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out, self._open(url, "application/octet-stream") as response:
            while chunk := response.read(65536):
                size += len(chunk)
                if size > max_bytes:
                    raise UpdateFailure(f"The download exceeds the {max_bytes // (1024 * 1024)} MiB limit.")
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_env(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def parse_sha256sums(text: str, filename: str) -> str:
    found = set()
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line.strip())
        if match and match.group(2) == filename:
            found.add(match.group(1).lower())
    if not found:
        raise UpdateFailure(f"{CHECKSUM_ASSET} has no entry for {filename}.")
    if len(found) > 1:
        raise UpdateFailure(f"{CHECKSUM_ASSET} lists conflicting checksums for {filename}.")
    return found.pop()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def write_json_atomic(path: Path, data, mode=0o600) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def publish_json(directory: Path, name: str, data) -> None:
    """Write into the panel-writable data directory without ever following a planted symlink."""
    if directory.is_symlink():
        raise UpdateFailure(f"{directory} is a symbolic link; refusing to write through it.")
    directory.mkdir(parents=True, exist_ok=True)
    write_json_atomic(directory / name, data, mode=0o644)


class Redactor:
    def __init__(self, env: dict):
        self.secrets = sorted({value for key, value in env.items() if SECRET_KEY_PATTERN.search(key)
                               and len(value) >= 6 and not value.startswith("CHANGE_ME")}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return text


class RunLog:
    def __init__(self, path: Path | None, redact):
        self.path, self.redact = path, redact
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))

    def info(self, message: str) -> None:
        line = f"{utcnow().isoformat(timespec='seconds')} {self.redact(str(message))}"
        print(line, flush=True)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def block(self, text: str, limit=80) -> None:
        for line in text.strip().splitlines()[-limit:]:
            self.info("  | " + line)


@contextlib.contextmanager
def exclusive_lock(path: Path, wait: float, sleep=time.sleep, monotonic=time.monotonic):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = monotonic() + wait
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if monotonic() >= deadline:
                    raise Busy(f"Another operation holds {path.name}.") from exc
                sleep(1)
        yield
    finally:
        os.close(fd)


def safe_extract(archive: Path, dest: Path, *, prefix: str | None = None, allowed_roots=None) -> list[str]:
    """Extract regular files only, never following or creating links, staying inside dest."""
    names, total, seen = [], 0, set()
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if len(seen) >= MAX_MEMBERS:
                raise UpdateFailure("The archive contains too many entries.")
            if not (member.isfile() or member.isdir()):
                raise UpdateFailure(f"The archive contains an unsupported entry type: {member.name!r}.")
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name:
                raise UpdateFailure(f"The archive contains an unsafe path: {member.name!r}.")
            parts = path.parts
            if prefix is not None:
                if not parts or parts[0] != prefix:
                    raise UpdateFailure(f"The archive entry {member.name!r} is outside {prefix}/.")
                parts = parts[1:]
            elif not parts or parts[0] not in (allowed_roots or ()):
                raise UpdateFailure(f"The archive entry {member.name!r} is not a managed path.")
            if not parts:
                continue
            relative = "/".join(parts)
            if relative in seen:
                raise UpdateFailure(f"The archive contains a duplicate entry: {relative}.")
            seen.add(relative)
            target = dest.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > MAX_EXTRACTED_BYTES:
                raise UpdateFailure("The archive expands beyond the allowed size.")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            with open(target, "wb") as out:
                shutil.copyfileobj(source, out)
            os.chmod(target, 0o755 if member.mode & 0o111 else 0o644)
            names.append(relative)
    return names


def snapshot_database(source: Path, dest: Path) -> None:
    with contextlib.closing(sqlite3.connect(source, timeout=30)) as src, contextlib.closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)


def database_info(path: Path):
    """Return (integrity_ok, user_version) or (False, None) when the file cannot be read."""
    try:
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as db:
            ok = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            return ok, int(db.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error:
        return False, None


def default_probe(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


class Updater:
    def __init__(self, cfg: Config | None = None, *, runner=None, http=None, probe=None, sleep=time.sleep,
                 monotonic=time.monotonic, now=utcnow, notifier=None):
        self.cfg = cfg or Config()
        self.runner = runner or Runner()
        self.http = http or Http()
        self.probe = probe or default_probe
        self.sleep, self.monotonic, self.now = sleep, monotonic, now
        self.notifier = notifier or self._send_mail
        self.env = {}
        self.redact = Redactor({})
        self.log = RunLog(None, self.redact)
        self.ctx: dict = {}

    # ------------------------------------------------------------------ environment ---
    def _load_env(self) -> None:
        try:
            self.env = parse_env(self.cfg.env_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise UpdateFailure(f"Cannot read {self.cfg.env_file}: {exc.strerror or exc}.") from exc
        self.redact = Redactor(self.env)
        self.log.redact = self.redact

    def _source(self):
        repository = self.env.get("UPDATE_REPOSITORY", "mariuszjarota/selfhosted-runner-kit").strip()
        api = self.env.get("GITHUB_API_URL", "https://api.github.com").strip().rstrip("/")
        if not REPOSITORY_PATTERN.fullmatch(repository):
            raise UpdateFailure("UPDATE_REPOSITORY in .env must use the OWNER/REPOSITORY format.")
        if not api.lower().startswith("https://"):
            raise UpdateFailure("GITHUB_API_URL in .env must be an https:// URL.")
        return repository, api

    def installed(self):
        return installed_version(self.cfg.root / "VERSION")

    def _dirs(self) -> None:
        for name in ("", "backups", "logs", "staging"):
            (self.cfg.state / name).mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.cfg.state / name, 0o700)

    def _cmd(self, args, *, timeout=120, check=True, what=None, show=True):
        result = self.runner.run(list(args), timeout=timeout, cwd=str(self.cfg.root))
        self.log.info(f"$ {' '.join(args)} -> exit {result.returncode}")
        if show and (result.stdout or result.stderr) and (not result.ok or timeout > 300):
            self.log.block(result.stdout + "\n" + result.stderr)
        if check and not result.ok:
            raise UpdateFailure(f"{what or args[0] + ' ' + args[1]} failed (exit {result.returncode}); see the update log.")
        return result

    def _compose(self, *args, **kwargs):
        return self._cmd(["docker", "compose", *args], **kwargs)

    # ----------------------------------------------------------------- state files ---
    def _set_phase(self, phase: str, **extra) -> None:
        self.ctx.update(extra, phase=phase, updated_at=self.now().isoformat())
        write_json_atomic(self.cfg.state / "journal.json", self.ctx)
        record = self.ctx["attempt"]
        terminal = phase == "done"
        status = {"state": "idle" if terminal else "running", "phase": phase, "target": record["to_version"],
                  "from": record["from_version"], "started_at": record["started_at"],
                  "updated_at": self.ctx["updated_at"], "request_id": record["id"]}
        if terminal:
            status["last_outcome"] = record["outcome"]
        with contextlib.suppress(UpdateFailure, OSError):
            publish_json(self.cfg.updates, "status.json", status)
        self.log.info(f"phase: {phase}")

    def _history_append(self, record: dict) -> None:
        with open(self.cfg.state / "history.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        os.chmod(self.cfg.state / "history.jsonl", 0o600)
        self._mirror_history()

    def _mirror_history(self) -> None:
        entries = []
        with contextlib.suppress(OSError):
            for line in (self.cfg.state / "history.jsonl").read_text(encoding="utf-8").splitlines():
                with contextlib.suppress(ValueError):
                    entries.append(json.loads(line))
        with contextlib.suppress(UpdateFailure, OSError):
            publish_json(self.cfg.updates, "history.json", entries[::-1][:HISTORY_MIRROR])

    def _begin(self, target: str, source: str, request_id: str | None, from_version=None) -> None:
        stamp = self.now().strftime("%Y%m%dT%H%M%SZ")
        installed = from_version or str(self.installed().raw)
        name = f"{stamp}-{installed}-to-{target}.log"
        self.log = RunLog(self.cfg.state / "logs" / name, self.redact)
        record = {"id": request_id or uuid.uuid4().hex, "source": source, "started_at": self.now().isoformat(),
                  "finished_at": None, "from_version": installed, "to_version": target, "outcome": None,
                  "reason": None, "log": name}
        self.ctx = {"attempt": record, "backup": None, "prev_image_id": None, "runners": []}
        self._set_phase("started")

    def _finish(self, outcome: str, reason: str | None = None) -> dict:
        record = self.ctx["attempt"]
        record.update(outcome=outcome, finished_at=self.now().isoformat(), reason=(reason or "")[:500] or None)
        self._history_append(record)
        self._set_phase("done")
        self.log.info(f"result: {outcome}" + (f" ({reason})" if reason else ""))
        self._prune_logs()
        if outcome in FAILURE_OUTCOMES:
            self._notify(record)
        return record

    def _prune_logs(self) -> None:
        logs = sorted((self.cfg.state / "logs").glob("*.log"))
        for old in logs[:-KEEP_LOGS]:
            with contextlib.suppress(OSError):
                old.unlink()

    # ---------------------------------------------------------------- notifications ---
    def _notify(self, record: dict) -> None:
        subject = f"Runner Kit update {record['outcome'].replace('_', ' ')}: {record['from_version']} -> {record['to_version']}"
        lines = [f"Outcome: {record['outcome']}", f"Reason: {record['reason']}", f"Log: {record['log']} "
                 f"(in {self.cfg.state / 'logs'} on the server)"]
        if record["outcome"] == "rolled_back":
            lines.append("The previous version was restored and is running.")
        if record["outcome"] == "rollback_failed":
            lines += ["The panel may be DOWN. Runner containers are unaffected.",
                      "Recover with: sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py rollback"]
        try:
            self.notifier(subject, "\n".join(lines))
        except Exception as exc:  # notification problems must never change the update outcome
            self.log.info(f"Could not send the notification email: {exc.__class__.__name__}")

    def _send_mail(self, subject: str, body: str) -> bool:
        env = self.env
        if not all(env.get(key) for key in ("SMTP_HOST", "SMTP_FROM", "SMTP_TO")):
            return False
        message = EmailMessage()
        message["Subject"], message["From"], message["To"] = subject, env["SMTP_FROM"], env["SMTP_TO"]
        message.set_content(body)
        with smtplib.SMTP(env["SMTP_HOST"], int(env.get("SMTP_PORT") or 587), timeout=15) as smtp:
            smtp.ehlo()
            if env.get("SMTP_STARTTLS", "true").lower() in ("1", "true", "yes", "on"):
                smtp.starttls()
                smtp.ehlo()
            if env.get("SMTP_USERNAME"):
                smtp.login(env["SMTP_USERNAME"], env.get("SMTP_PASSWORD", ""))
            smtp.send_message(message)
        return True

    # ------------------------------------------------------------------- the release ---
    def latest_release(self) -> Version:
        repository, api = self._source()
        releases = self.http.get_json(f"{api}/repos/{repository}/releases?per_page=100")
        release, version, _ = select_latest(releases)
        if release is None:
            raise UpdateFailure("No installable stable release has been published.")
        return version

    def _resolve(self, version: Version):
        repository, api = self._source()
        for tag in (f"v{version}", str(version)):
            try:
                release = self.http.get_json(f"{api}/repos/{repository}/releases/tags/{tag}")
            except HttpNotFound:
                continue
            if eligible_release(release) != version:
                raise UpdateFailure(f"Release {tag} is not an installable stable release.")
            return release, repository, api
        raise UpdateFailure(f"Release {version} was not found in {repository}.")

    @staticmethod
    def _asset(release: dict, name: str) -> dict:
        for asset in release["assets"]:
            if asset.get("name") == name:
                if not isinstance(asset.get("id"), int) or isinstance(asset.get("id"), bool):
                    raise UpdateFailure(f"Release asset {name} has no valid id.")
                return asset
        raise UpdateFailure(f"Release asset {name} is missing.")

    def _download_verified(self, version: Version, stage: Path) -> Path:
        release, repository, api = self._resolve(version)
        tarball, sums = self._asset(release, artifact_name(version)), self._asset(release, CHECKSUM_ASSET)
        url = lambda asset: f"{api}/repos/{repository}/releases/assets/{asset['id']}"  # noqa: E731
        sums_path = stage / CHECKSUM_ASSET
        self.http.download(url(sums), sums_path, MAX_CHECKSUM_BYTES)
        expected = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"), artifact_name(version))
        digest = tarball.get("digest")
        if isinstance(digest, str) and digest.lower().startswith("sha256:") and digest[7:].lower() != expected:
            raise UpdateFailure("The checksum in SHA256SUMS disagrees with the digest GitHub recorded for the artifact.")
        archive = stage / artifact_name(version)
        actual = self.http.download(url(tarball), archive, MAX_ARTIFACT_BYTES)
        if actual != expected:
            raise UpdateFailure("Checksum mismatch: the downloaded artifact does not match SHA256SUMS; nothing was installed.")
        self.log.info(f"verified {archive.name} sha256={actual}")
        return archive

    def _unpack(self, archive: Path, version: Version, stage: Path) -> Path:
        source = stage / "src"
        source.mkdir()
        safe_extract(archive, source, prefix=f"{ARTIFACT_PREFIX}-{version}")
        for relative in REQUIRED_IN_RELEASE:
            if not (source / relative).is_file():
                raise UpdateFailure(f"The release artifact is incomplete: {relative} is missing.")
        stamped = (source / "VERSION").read_text(encoding="utf-8").strip()
        if stamped != str(version):
            raise UpdateFailure(f"The artifact identifies itself as {stamped!r}, not {version}; refusing to install it.")
        return source

    def _validate_compose(self, compose_file: Path) -> None:
        result = self.runner.run(["docker", "compose", "-f", str(compose_file), "--project-directory", str(self.cfg.root),
                                  "config", "--format", "json"], timeout=60, cwd=str(self.cfg.root))
        # The resolved configuration contains .env values: parse it in memory, never log it.
        self.log.info(f"$ docker compose config (release compose.yaml) -> exit {result.returncode}")
        try:
            services = json.loads(result.stdout)["services"] if result.ok else None
        except (ValueError, KeyError, TypeError):
            services = None
        if not isinstance(services, dict) or SERVICE not in services:
            raise UpdateFailure("The release's compose.yaml is not valid or has no panel service.")
        for name, service in services.items():
            if service.get("privileged") or service.get("network_mode") == "host":
                raise UpdateFailure(f"The release's compose.yaml gives service {name} elevated network or privileges.")
            for port in service.get("ports") or []:
                if not isinstance(port, dict) or port.get("host_ip") not in ("127.0.0.1", "::1"):
                    raise UpdateFailure("The release would publish a port beyond loopback (127.0.0.1); refusing to install it.")

    # ----------------------------------------------------------------------- backup ---
    def _backup(self, target: str) -> Path:
        installed = self.ctx["attempt"]["from_version"]
        directory = self.cfg.state / "backups" / f"{self.now().strftime('%Y%m%dT%H%M%SZ')}-{installed}-to-{target}"
        directory.mkdir(mode=0o700)
        manifest = {"version": installed, "target": target, "created_at": self.now().isoformat(),
                    "image_id": self.ctx.get("prev_image_id"), "db_present": self.cfg.db.is_file(),
                    "db_user_version": None, "files": {}}
        with tarfile.open(directory / "code.tar.gz", "w:gz") as tar:
            for name in MANAGED_PATHS:
                path = self.cfg.root / name
                if not path.exists():
                    continue
                if path.is_symlink() or any(p.is_symlink() for p in path.rglob("*")):
                    raise UpdateFailure(f"{name} contains a symbolic link; refusing to back up and replace it.")
                tar.add(path, arcname=name, filter=lambda info: None if "__pycache__" in info.name else info)
        shutil.copyfile(self.cfg.env_file, directory / "env")
        os.chmod(directory / "env", 0o600)
        names = ["code.tar.gz", "env"]
        if manifest["db_present"]:
            snapshot_database(self.cfg.db, directory / DB_NAME)
            os.chmod(directory / DB_NAME, 0o600)
            names.append(DB_NAME)
            _, manifest["db_user_version"] = database_info(directory / DB_NAME)
        manifest["files"] = {name: sha256_file(directory / name) for name in names}
        write_json_atomic(directory / "manifest.json", manifest)
        self._verify_backup(directory)
        self.log.info(f"backup verified: {directory.name}")
        return directory

    def _verify_backup(self, directory: Path) -> dict:
        try:
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
            for name, digest in manifest["files"].items():
                if sha256_file(directory / name) != digest:
                    raise UpdateFailure(f"Backup file {name} is corrupt (checksum mismatch).")
            with tarfile.open(directory / "code.tar.gz") as tar:
                present = {PurePosixPath(n).as_posix() for n in tar.getnames()}
            for relative in REQUIRED_IN_BACKUP:
                if relative not in present:
                    raise UpdateFailure(f"The code backup is incomplete: {relative} is missing.")
            if manifest["db_present"]:
                ok, version = database_info(directory / DB_NAME)
                if not ok or version != manifest["db_user_version"]:
                    raise UpdateFailure("The database snapshot failed its integrity check.")
        except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
            raise UpdateFailure(f"The backup could not be verified: {exc.__class__.__name__}.") from exc
        return manifest

    def _backups(self) -> list[Path]:
        root = self.cfg.state / "backups"
        return sorted((p for p in root.iterdir() if (p / "manifest.json").is_file()), key=lambda p: p.name) if root.is_dir() else []

    def _cleanup_old(self) -> None:
        kept = self._backups()[-KEEP_BACKUPS:]
        for old in self._backups()[:-KEEP_BACKUPS]:
            shutil.rmtree(old, ignore_errors=True)
        wanted = set()
        for backup in kept:
            with contextlib.suppress(OSError, ValueError, KeyError):
                wanted.add(f"rollback-{json.loads((backup / 'manifest.json').read_text())['version']}")
        listing = self._cmd(["docker", "images", "--format", "{{.Tag}}", IMAGE], check=False, show=False)
        for tag in listing.stdout.split():
            if tag.startswith("rollback-") and tag not in wanted:
                self._cmd(["docker", "rmi", f"{IMAGE}:{tag}"], check=False, show=False)

    # ------------------------------------------------------------------------ tree ---
    def _apply_tree(self, source: Path) -> None:
        root = self.cfg.root
        for name in MANAGED_PATHS:
            for leftover in (root / f".new-{name}", root / f".old-{name}"):
                if leftover.is_dir() and not leftover.is_symlink():
                    shutil.rmtree(leftover)
                elif leftover.exists() or leftover.is_symlink():
                    leftover.unlink()
        for name in MANAGED_PATHS:
            new, current, old = source / name, root / name, root / f".old-{name}"
            if new.exists():
                staged = root / f".new-{name}"
                shutil.copytree(new, staged) if new.is_dir() else shutil.copy2(new, staged)
                if current.exists() or current.is_symlink():
                    os.rename(current, old)
                os.rename(staged, current)
                if old.is_dir() and not old.is_symlink():
                    shutil.rmtree(old)
                elif old.exists() or old.is_symlink():
                    old.unlink()
            elif current.exists() or current.is_symlink():
                shutil.rmtree(current) if current.is_dir() and not current.is_symlink() else current.unlink()

    def _restore_tree(self, backup: Path) -> None:
        staging = self.cfg.state / "staging" / f"restore-{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            safe_extract(backup / "code.tar.gz", staging, allowed_roots=MANAGED_PATHS)
            self._apply_tree(staging)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _refresh_units(self, names=UNIT_FILES, only_existing=True) -> None:
        changed = False
        for name in names:
            source, dest = self.cfg.root / "systemd" / name, self.cfg.unit_dir / name
            if not source.is_file() or (only_existing and not dest.exists()):
                continue
            if not dest.exists() or dest.read_bytes() != source.read_bytes():
                shutil.copyfile(source, dest)
                os.chmod(dest, 0o644)
                changed = True
        if changed:
            self._cmd(["systemctl", "daemon-reload"], check=False, show=False)
            self.log.info("systemd unit files refreshed")

    # ----------------------------------------------------------------------- health ---
    def _running_runners(self) -> list[str]:
        result = self._cmd(["docker", "ps", "-q", "--no-trunc", "--filter", "label=selfhosted-runner-kit=true"],
                           check=False, show=False)
        return sorted(result.stdout.split()) if result.ok else []

    def _health(self, expected: str):
        if not self.probe(self.cfg.health_url):
            return False, "the health endpoint is not answering"
        version = self.runner.run(["docker", "exec", CONTAINER, "cat", "/app/VERSION"], timeout=30, cwd=str(self.cfg.root))
        if not version.ok:
            return False, "the panel container is not running"
        if version.stdout.strip() != expected:
            return False, f"the container runs version {version.stdout.strip()!r}, expected {expected!r}"
        return True, ""

    def _wait_healthy(self, expected: str) -> None:
        deadline, detail = self.monotonic() + self.cfg.health_timeout, ""
        while True:
            healthy, detail = self._health(expected)
            if healthy:
                self.log.info(f"healthy: panel {expected} answers /healthz")
                return
            if self.monotonic() >= deadline:
                raise UpdateFailure(f"The panel did not become healthy within {int(self.cfg.health_timeout)}s ({detail}).")
            self.sleep(self.cfg.health_interval)

    # --------------------------------------------------------------------- pipeline ---
    def _preflight(self, version: Version) -> None:
        if not (self.cfg.root / "compose.yaml").is_file() or not self.cfg.env_file.is_file():
            raise UpdateFailure(f"{self.cfg.root} is not a Runner Kit installation (compose.yaml or .env missing).")
        if not self._cmd(["docker", "info"], check=False, show=False).ok:
            raise UpdateFailure("The Docker daemon is not reachable.")
        if not self._cmd(["docker", "compose", "version"], check=False, show=False).ok:
            raise UpdateFailure("The Docker Compose plugin is not available.")
        for path in (self.cfg.root, self.cfg.state):
            if shutil.disk_usage(path).free < self.cfg.min_free_bytes:
                raise UpdateFailure(f"Less than {self.cfg.min_free_bytes // (1024 * 1024)} MiB of free disk space on {path}.")
        current = self.installed().parsed
        if not version.is_stable:
            raise UpdateFailure("Only stable releases can be installed.")
        if version == current:
            raise Skipped(f"Already running {version}.")
        if version < current:
            raise UpdateFailure(f"Refusing to downgrade from {current} to {version}; use the rollback command for that.")

    def update(self, version: Version | str, *, source="cli", request_id=None) -> dict:
        version = parse_version(str(version), allow_v_prefix=True)
        self._dirs()
        self._load_env()
        self._begin(str(version), source, request_id)
        stage = self.cfg.state / "staging" / uuid.uuid4().hex
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(exclusive_lock(self.cfg.prune_lock, self.cfg.lock_wait, self.sleep, self.monotonic))
                self._preflight(version)
                stage.mkdir(mode=0o700)
                self._set_phase("downloading")
                archive = self._download_verified(version, stage)
                source_tree = self._unpack(archive, version, stage)
                self._validate_compose(source_tree / "compose.yaml")
                self._set_phase("staged")
                self.ctx["prev_image_id"] = self._previous_image()
                self.ctx["runners"] = self._running_runners()
                backup = self._backup(str(version))
                self._set_phase("backed_up", backup=str(backup))
                self._deploy(source_tree, version, backup)
            self._set_phase("verified")
            self._cleanup_old()
            return self._finish("success")
        except Skipped as exc:
            return self._finish("skipped", str(exc))
        except Exception as exc:
            reason = str(exc) if isinstance(exc, UpdateFailure) else "Unexpected error: " + exc.__class__.__name__
            if not isinstance(exc, UpdateFailure):
                self.log.block(traceback.format_exc())
            self.log.info(f"update failed: {reason}")
            if self.ctx.get("phase") in SAFE_PHASES:
                return self._finish("failed", reason)
            return self._finish(self._rollback(reason), reason)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _previous_image(self):
        for args in (["docker", "inspect", "--format", "{{.Image}}", CONTAINER],
                     ["docker", "image", "inspect", "--format", "{{.Id}}", f"{IMAGE}:local"]):
            result = self._cmd(args, check=False, show=False)
            if result.ok and result.stdout.strip():
                return result.stdout.strip()
        return None

    def _deploy(self, source_tree: Path, version: Version, backup: Path) -> None:
        self._set_phase("switching")
        previous = self.ctx["attempt"]["from_version"]
        if self.ctx.get("prev_image_id"):
            self._cmd(["docker", "tag", self.ctx["prev_image_id"], f"{IMAGE}:rollback-{previous}"], what="Tagging the rollback image")
        self._apply_tree(source_tree)
        self._set_phase("building")
        self._compose("build", "--pull", SERVICE, timeout=1800, what="Building the new image")
        self._set_phase("deploying")
        self._compose("up", "-d", "--no-build", SERVICE, timeout=300, what="Starting the new panel")
        self._set_phase("verifying")
        self._wait_healthy(str(version))
        gone = set(self.ctx["runners"]) - set(self._running_runners())
        if gone:
            self.log.info(f"warning: {len(gone)} runner container(s) that ran before the update are not running now")
        self._refresh_units()

    # --------------------------------------------------------------------- rollback ---
    def _rollback(self, reason: str, *, restore_db="auto") -> str:
        self.log.info(f"rolling back: {reason}")
        self._set_phase("rolling_back")
        try:
            backup = Path(self.ctx["backup"])
            manifest = self._verify_backup(backup)
            self._restore_tree(backup)
            self._refresh_units()
            self._restore_database(backup, manifest, restore_db)
            self._restore_image(manifest)
            self._compose("up", "-d", "--no-build", "--force-recreate", SERVICE, timeout=300, what="Restarting the previous panel")
            self._wait_healthy(manifest["version"])
            if not self.cfg.env_file.exists():
                shutil.copyfile(backup / "env", self.cfg.env_file)
                os.chmod(self.cfg.env_file, 0o600)
            return "rolled_back"
        except Exception as exc:
            self.log.info(f"ROLLBACK FAILED: {exc if isinstance(exc, UpdateFailure) else exc.__class__.__name__}")
            if not isinstance(exc, UpdateFailure):
                self.log.block(traceback.format_exc())
            return "rollback_failed"

    def _restore_database(self, backup: Path, manifest: dict, mode: str) -> None:
        if not manifest["db_present"]:
            return
        live_ok, live_version = database_info(self.cfg.db) if self.cfg.db.is_file() else (False, None)
        if live_ok and live_version == manifest["db_user_version"]:
            self.log.info("database schema unchanged: keeping the live database")
            return
        if mode == "never":
            raise UpdateFailure("The database schema was changed by the newer version; rerun with --restore-database "
                                "to restore the older snapshot (changes made since then are kept in the state directory).")
        self._compose("stop", SERVICE, check=False, what="Stopping the panel")
        aside = self.cfg.state / "replaced-databases" / self.now().strftime("%Y%m%dT%H%M%SZ")
        aside.mkdir(parents=True, mode=0o700)
        for suffix in ("", "-wal", "-shm"):
            live = Path(str(self.cfg.db) + suffix)
            if live.exists():
                shutil.move(str(live), aside / live.name)
        tmp = self.cfg.db.with_name(f".{DB_NAME}.restore")
        shutil.copyfile(backup / DB_NAME, tmp)
        os.replace(tmp, self.cfg.db)
        self.log.info(f"database restored from the pre-update snapshot (previous files kept in {aside})")

    def _restore_image(self, manifest: dict) -> None:
        image_id = manifest.get("image_id") or self.ctx.get("prev_image_id")
        if image_id and self._cmd(["docker", "tag", image_id, f"{IMAGE}:local"], check=False, show=False).ok:
            return
        self.log.info("the previous image is gone: rebuilding it from the restored code")
        self._compose("build", SERVICE, timeout=1800, what="Rebuilding the previous image")

    def rollback(self, name: str | None = None, restore_database=False) -> dict:
        """Restore a backup while holding the same operation lock as updates and recovery."""
        self._dirs()
        self._load_env()
        try:
            with exclusive_lock(self.cfg.state / "update.lock", 0, self.sleep, self.monotonic):
                self.recover_interrupted()
                backups = self._backups()
                chosen = next((b for b in backups if b.name == name), None) if name else (backups[-1] if backups else None)
                if chosen is None:
                    raise UpdateFailure("No matching backup exists." if name else "There is no backup to roll back to.")
                target = json.loads((chosen / "manifest.json").read_text())["version"]
                # Acquire every lock before creating an operation journal. A timeout
                # must not leave a started rollback that never reached its work phase.
                with exclusive_lock(self.cfg.prune_lock, self.cfg.lock_wait, self.sleep, self.monotonic):
                    self._begin(target, "rollback", None)
                    self.ctx["backup"] = str(chosen)
                    self.ctx["prev_image_id"] = None
                    outcome = self._rollback("manual rollback", restore_db="force" if restore_database else "never")
                return self._finish(outcome, "manual rollback" if outcome == "rolled_back" else "manual rollback failed")
        except Busy as exc:
            return {"outcome": "failed", "reason": str(exc)}

    def recover_interrupted(self) -> dict | None:
        """Finish an update that died mid-way (crash, reboot): roll back unless nothing was changed."""
        journal = self.cfg.state / "journal.json"
        try:
            ctx = json.loads(journal.read_text(encoding="utf-8"))
            phase, record = ctx["phase"], ctx["attempt"]
        except (OSError, ValueError, KeyError):
            return None
        if phase == "done":
            return None
        self._load_env()
        self.ctx = ctx
        self.log = RunLog(self.cfg.state / "logs" / record["log"], self.redact)
        self.log.info(f"recovering an interrupted update (last phase: {phase})")
        reason = f"Interrupted during {phase} (host restart or crash)"
        if phase in SAFE_PHASES:
            return self._finish("failed", reason + "; nothing had been changed")
        with exclusive_lock(self.cfg.prune_lock, self.cfg.lock_wait, self.sleep, self.monotonic):
            return self._finish(self._rollback(reason), reason)

    # ------------------------------------------------------------------ entry points ---
    def _read_request(self):
        path = self.cfg.updates / "request.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            return {"invalid": "the request file is not a regular file"}
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_REQUEST_BYTES + 1)
        with contextlib.suppress(OSError):
            path.unlink()
        try:
            data = json.loads(raw) if len(raw) <= MAX_REQUEST_BYTES else None
            if (not isinstance(data, dict) or data.get("schema") != 1 or data.get("requested_by") not in ("admin", "automatic")
                    or not isinstance(data.get("id"), str) or not re.fullmatch(r"[0-9a-f]{8,64}", data["id"])):
                raise ValueError("bad request")
            version = parse_version(data.get("version"))
        except (ValueError, VersionError):
            return {"invalid": "the request is malformed"}
        return {"version": version, "id": data["id"], "source": "ui" if data["requested_by"] == "admin" else "automatic"}

    def apply_request(self) -> int:
        """systemd entry point: handle the pending request (and any interrupted update first)."""
        self._dirs()
        try:
            with exclusive_lock(self.cfg.state / "update.lock", self.cfg.lock_wait, self.sleep, self.monotonic):
                self.recover_interrupted()
                request = self._read_request()
                if request is None:
                    return 0
                if "invalid" in request:
                    self._load_env()
                    self._begin("unknown", "ui", None)
                    self._finish("failed", f"Invalid update request: {request['invalid']}.")
                    return 0
                self.update(request["version"], source=request["source"], request_id=request["id"])
                return 0
        except Busy as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    def run_update(self, version: str | None, confirmed: bool) -> int:
        self._dirs()
        self._load_env()
        target = parse_version(version, allow_v_prefix=True) if version else self.latest_release()
        installed = self.installed()
        print(f"Installed: {installed.raw}{' (development build)' if installed.development else ''}\nTarget:    {target}")
        if not confirmed:
            print("Nothing was changed. Re-run with --yes to install it (a backup is made first).")
            return 0
        try:
            with exclusive_lock(self.cfg.state / "update.lock", 0, self.sleep, self.monotonic):
                self.recover_interrupted()
                record = self.update(target, source="cli")
        except Busy as exc:
            print(f"error: {exc} Another update is running.", file=sys.stderr)
            return 1
        return 0 if record["outcome"] in ("success", "skipped") else 1

    def install_helper(self) -> int:
        if self.cfg.require_root and os.geteuid() != 0:
            print("error: run as root (sudo).", file=sys.stderr)
            return 1
        self._dirs()
        self.cfg.updates.mkdir(parents=True, exist_ok=True)
        self.cfg.unit_dir.mkdir(parents=True, exist_ok=True)
        self._refresh_units(HELPER_UNITS, only_existing=False)
        self._cmd(["systemctl", "daemon-reload"], check=False, show=False)
        self._cmd(["systemctl", "enable", "--now", PATH_UNIT], what="Enabling the update path unit")
        publish_json(self.cfg.updates, "helper.json", {"schema": 1, "installed_at": self.now().isoformat(),
                                                       "version": self.installed().raw})
        print("Update helper installed: the dashboard can now request updates.")
        return 0

    def status(self) -> int:
        installed = self.installed()
        print(f"Installed version: {installed.raw}{' (development build)' if installed.development else ''}")
        try:
            ctx = json.loads((self.cfg.state / "journal.json").read_text())
            print(f"Last update phase: {ctx['phase']} ({ctx['attempt']['from_version']} -> {ctx['attempt']['to_version']})")
        except (OSError, ValueError, KeyError):
            print("No update has been run on this host.")
        for line in (self.cfg.state / "history.jsonl").read_text().splitlines()[-10:] if (self.cfg.state / "history.jsonl").is_file() else []:
            entry = json.loads(line)
            print(f"  {entry['finished_at']}  {entry['from_version']} -> {entry['to_version']}  {entry['outcome']}"
                  + (f"  ({entry['reason']})" if entry.get("reason") else ""))
        print(f"Backups: {', '.join(p.name for p in self._backups()) or 'none'}")
        return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Self-hosted Runner Kit host updater")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help=argparse.SUPPRESS)
    parser.add_argument("--state", default=str(DEFAULT_STATE), help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install-helper", help="install and enable the systemd path unit")
    commands.add_parser("apply", help="process a pending dashboard request (used by systemd)")
    update = commands.add_parser("update", help="update from the command line")
    update.add_argument("--version", help="stable version to install (default: latest)")
    update.add_argument("--yes", action="store_true", help="actually perform the update")
    rollback = commands.add_parser("rollback", help="restore the previous version from the newest backup")
    rollback.add_argument("--backup", help="backup directory name (see status)")
    rollback.add_argument("--restore-database", action="store_true", help="also restore the database snapshot")
    commands.add_parser("status", help="show installed version, last update and backups")
    args = parser.parse_args(argv)
    updater = Updater(Config(root=Path(args.root), state=Path(args.state)))
    try:
        if args.command == "install-helper":
            return updater.install_helper()
        if args.command == "apply":
            return updater.apply_request()
        if args.command == "update":
            return updater.run_update(args.version, args.yes)
        if args.command == "rollback":
            record = updater.rollback(args.backup, args.restore_database)
            return 0 if record["outcome"] == "rolled_back" else 1
        return updater.status()
    except (UpdateFailure, VersionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
