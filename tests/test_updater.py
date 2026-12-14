# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Host updater: verification, backup, switch, health check, rollback and recovery.

Docker and GitHub are replaced by fakes; everything else (files, SQLite, tar, locks) is real.
"""
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "updater.py"
spec = importlib.util.spec_from_file_location("updater", SCRIPT)
updater = importlib.util.module_from_spec(spec)
sys.modules["updater"] = updater
spec.loader.exec_module(updater)

from app.version import parse_version  # noqa: E402

SECRET = "super-secret-smtp-pass-123"
COMPOSE_OK = {"services": {"panel": {"ports": [{"host_ip": "127.0.0.1", "published": "8080", "target": 8080}]}}}


def make_release_tar(version, *, files=None, vfile=None, extra=None):
    prefix = f"selfhosted-runner-kit-{version}"
    content = {"Dockerfile": "FROM scratch\n", "compose.yaml": "services: {}\n", "requirements.txt": "x\n",
               "VERSION": (vfile or str(version)) + "\n", "app/main.py": "# new\n", "app/version.py": "# v\n",
               "scripts/updater.py": "# u\n", "README.md": "new readme\n"}
    content.update(files or {})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, text in content.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{prefix}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for info, data in extra or []:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


class FakeHttp:
    def __init__(self):
        self.json, self.blobs, self.downloads = {}, {}, []

    def add_release(self, version, tar=None, *, sums=None, digest=None, tag=None, extra_asset=None):
        tar = tar if tar is not None else make_release_tar(version)
        name = f"selfhosted-runner-kit-{version}.tar.gz"
        base = len(self.blobs) * 10 + 100
        sha = hashlib.sha256(tar).hexdigest()
        self.blobs[base] = tar
        self.blobs[base + 1] = (sums if sums is not None else f"{sha}  {name}\n").encode()
        asset = {"name": name, "id": base}
        if digest:
            asset["digest"] = digest
        release = {"tag_name": tag or f"v{version}", "draft": False, "prerelease": False,
                   "assets": [asset, {"name": "SHA256SUMS", "id": base + 1}]}
        self.json[f"https://api.github.com/repos/o/r/releases/tags/{release['tag_name']}"] = release
        listing = self.json.setdefault("https://api.github.com/repos/o/r/releases?per_page=100", [])
        listing.append(release)
        return release

    def get_json(self, url):
        if url not in self.json:
            raise updater.HttpNotFound(url)
        return self.json[url]

    def download(self, url, dest, max_bytes):
        asset_id = int(url.rsplit("/", 1)[1])
        data = self.blobs[asset_id]
        self.downloads.append(url)
        if len(data) > max_bytes:
            raise updater.UpdateFailure("The download exceeds the limit.")
        Path(dest).write_bytes(data)
        return hashlib.sha256(data).hexdigest()


class FakeDocker:
    """Records commands and models the one thing that matters: which VERSION the container runs."""

    def __init__(self, cfg):
        self.cfg, self.calls, self.fail, self.container_version = cfg, [], {}, "1.0.0"
        self.runners, self.images = ["aaa", "bbb"], ["rollback-0.9.0"]
        self.compose_config = COMPOSE_OK
        self.build_seen_version = []

    def run(self, args, timeout=120, cwd=None):
        self.calls.append(args)
        line = " ".join(args)
        for needle, result in self.fail.items():
            if needle in line:
                return result
        R = updater.Result
        if args[:3] == ["docker", "compose", "-f"]:
            return R(0, json.dumps(self.compose_config))
        if args[:2] == ["docker", "compose"] and "build" in args:
            self.build_seen_version.append((self.cfg.root / "VERSION").read_text().strip())
            return R(0, "built")
        if args[:2] == ["docker", "compose"] and "up" in args:
            self.container_version = (self.cfg.root / "VERSION").read_text().strip()
            return R(0)
        if args[:2] == ["docker", "exec"]:
            return R(0, self.container_version + "\n")
        if args[:2] == ["docker", "inspect"] or args[:3] == ["docker", "image", "inspect"]:
            return R(0, "sha256:previousimage\n")
        if args[:2] == ["docker", "ps"]:
            return R(0, "\n".join(self.runners))
        if args[:2] == ["docker", "images"]:
            return R(0, "\n".join(["local", *self.images]))
        return R(0)

    def commands(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]


@pytest.fixture
def env(tmp_path):
    root, state = tmp_path / "opt", tmp_path / "state"
    for name in ("app", "scripts", "systemd", "data/updates"):
        (root / name).mkdir(parents=True)
    (root / "app/main.py").write_text("# old\n")
    (root / "scripts/updater.py").write_text("# old updater\n")
    (root / "Dockerfile").write_text("FROM old\n")
    (root / "compose.yaml").write_text("services: {}\n")
    (root / "VERSION").write_text("1.0.0\n")
    (root / "README.md").write_text("old readme\n")
    (root / ".env").write_text(f"SMTP_PASSWORD={SECRET}\nMASTER_PASSWORD_HASH=abcdef123456\nOTHER=1\nUPDATE_REPOSITORY=o/r\n")
    os.chmod(root / ".env", 0o600)
    with sqlite3.connect(root / "data" / updater.DB_NAME) as db:
        db.execute("CREATE TABLE t(x)")
        db.execute("INSERT INTO t VALUES ('keep-me')")
        db.execute("PRAGMA user_version = 2")
    cfg = updater.Config(root=root, state=state, prune_lock=tmp_path / "prune.lock", unit_dir=tmp_path / "units",
                         health_timeout=10, health_interval=1, lock_wait=0, min_free_bytes=0, require_root=False)
    docker, http = FakeDocker(cfg), FakeHttp()
    clock = {"t": 0.0}

    def tick():
        clock["t"] += 1
        return clock["t"]

    mails = []
    up = updater.Updater(cfg, runner=docker, http=http, probe=lambda url: True, sleep=lambda s: None,
                         monotonic=tick, notifier=lambda subject, body: mails.append((subject, body)))
    http.add_release("1.1.0")
    return type("Env", (), {"cfg": cfg, "docker": docker, "http": http, "up": up, "mails": mails, "root": root,
                            "state": state})


def history(env):
    return [json.loads(line) for line in (env.state / "history.jsonl").read_text().splitlines()]


def live_rows(env):
    with sqlite3.connect(env.cfg.db) as db:
        return db.execute("SELECT x FROM t").fetchall(), db.execute("PRAGMA user_version").fetchone()[0]


def full_log(env):
    return "".join(p.read_text() for p in (env.state / "logs").glob("*.log"))


# ---------------------------------------------------------------- pure helpers ---

def test_parse_sha256sums_variants_and_errors():
    digest = "a" * 64
    assert updater.parse_sha256sums(f"{digest}  f.tar.gz\n{'b' * 64}  other\n", "f.tar.gz") == digest
    assert updater.parse_sha256sums(f"{digest.upper()} *f.tar.gz", "f.tar.gz") == digest
    with pytest.raises(updater.UpdateFailure, match="no entry"):
        updater.parse_sha256sums(f"{digest}  other\n", "f.tar.gz")
    with pytest.raises(updater.UpdateFailure, match="conflicting"):
        updater.parse_sha256sums(f"{digest}  f\n{'c' * 64}  f\n", "f")
    with pytest.raises(updater.UpdateFailure):
        updater.parse_sha256sums("short  f\n", "f")


def test_parse_env_quotes_and_comments():
    assert updater.parse_env("# c\nA=1\nB='x y'\nC=\"z\"\nbad\n") == {"A": "1", "B": "x y", "C": "z"}


def test_redactor_masks_secrets_only():
    redact = updater.Redactor({"SMTP_PASSWORD": SECRET, "OTHER": "visible-value", "TOKEN_ENCRYPTION_KEY": "CHANGE_ME_x1"})
    assert redact(f"pw {SECRET}!") == "pw ***!"
    assert redact("visible-value CHANGE_ME_x1") == "visible-value CHANGE_ME_x1"


def test_safe_extract_rejects_unsafe_members(tmp_path):
    def archive(info, data=None):
        path = tmp_path / "a.tgz"
        with tarfile.open(path, "w:gz") as tar:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
        return path

    def named(name, kind=tarfile.REGTYPE, link=""):
        info = tarfile.TarInfo(name)
        info.type, info.linkname = kind, link
        return info

    cases = [named("p/../../evil"), named("/abs"), named("other/f"), named("p/link", tarfile.SYMTYPE, "/etc/passwd"),
             named("p/hard", tarfile.LNKTYPE, "p/x"), named("p/dev", tarfile.CHRTYPE)]
    for info in cases:
        with pytest.raises(updater.UpdateFailure):
            updater.safe_extract(archive(info), tmp_path / "out", prefix="p")
    assert not (tmp_path / "evil").exists()


def test_safe_extract_limits(tmp_path, monkeypatch):
    path = tmp_path / "a.tgz"
    with tarfile.open(path, "w:gz") as tar:
        for name in ("p/a", "p/a"):
            info = tarfile.TarInfo(name)
            tar.addfile(info, io.BytesIO(b""))
    with pytest.raises(updater.UpdateFailure, match="duplicate"):
        updater.safe_extract(path, tmp_path / "o1", prefix="p")
    monkeypatch.setattr(updater, "MAX_EXTRACTED_BYTES", 3)
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("p/big")
        info.size = 10
        tar.addfile(info, io.BytesIO(b"x" * 10))
    with pytest.raises(updater.UpdateFailure, match="expands"):
        updater.safe_extract(path, tmp_path / "o2", prefix="p")


def test_lock_is_exclusive(tmp_path):
    lock = tmp_path / "l"
    with updater.exclusive_lock(lock, 0):
        with pytest.raises(updater.Busy):
            with updater.exclusive_lock(lock, 0):
                pass
    with updater.exclusive_lock(lock, 0):
        pass


def test_http_refuses_non_https():
    with pytest.raises(updater.UpdateFailure, match="non-HTTPS"):
        updater.Http().get_json("http://api.github.com/x")


def test_publish_json_refuses_symlinked_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(updater.UpdateFailure, match="symbolic link"):
        updater.publish_json(link, "x.json", {})
    assert not list(real.iterdir())


# ------------------------------------------------------------------ happy path ---

def test_successful_update(env):
    record = env.up.update("1.1.0")
    assert record["outcome"] == "success"
    assert (env.root / "VERSION").read_text().strip() == "1.1.0"
    assert (env.root / "app/main.py").read_text() == "# new\n"
    assert (env.root / "README.md").read_text() == "new readme\n"
    # build ran against the new tree, secrets and data untouched
    assert env.docker.build_seen_version == ["1.1.0"]
    assert SECRET in (env.root / ".env").read_text()
    assert live_rows(env) == ([("keep-me",)], 2)
    assert not list(env.root.glob(".new-*")) and not list(env.root.glob(".old-*"))
    # only the panel service is touched, runners are never stopped
    assert not env.docker.commands("stop") and not env.docker.commands("rm")
    assert any("--no-build" in c and "panel" in c for c in env.docker.commands("up"))
    assert history(env)[-1]["outcome"] == "success"
    mirror = json.loads((env.cfg.updates / "history.json").read_text())
    assert mirror[0]["to_version"] == "1.1.0"
    status = json.loads((env.cfg.updates / "status.json").read_text())
    assert status["state"] == "idle" and status["last_outcome"] == "success"
    assert env.mails == []


def test_backup_contents_and_permissions(env):
    env.up.update("1.1.0")
    (backup,) = env.up._backups()
    assert oct(backup.stat().st_mode & 0o777) == "0o700"
    assert oct((backup / "env").stat().st_mode & 0o777) == "0o600"
    assert (backup / "env").read_text() == (env.root / ".env").read_text()
    manifest = json.loads((backup / "manifest.json").read_text())
    assert manifest["version"] == "1.0.0" and manifest["db_user_version"] == 2
    assert manifest["image_id"] == "sha256:previousimage"
    with tarfile.open(backup / "code.tar.gz") as tar:
        assert tar.extractfile("VERSION").read().decode().strip() == "1.0.0"
        assert not any(name.startswith((".env", "data")) for name in tar.getnames())
    assert env.docker.commands("docker", "tag", "sha256:previousimage", "selfhosted-runner-kit:rollback-1.0.0")


def test_secrets_never_logged(env):
    env.docker.fail["build --pull"] = updater.Result(1, f"leaked {SECRET}", f"also {SECRET}")
    env.up.update("1.1.0")
    log = full_log(env)
    assert "leaked" in log and SECRET not in log
    assert SECRET not in (env.cfg.updates / "history.json").read_text()


def test_compose_config_output_not_logged(env):
    env.docker.compose_config = {**COMPOSE_OK, "marker": SECRET}
    env.up.update("1.1.0")
    assert SECRET not in full_log(env)


def test_same_version_is_skipped(env):
    record = env.up.update("1.0.0")
    assert record["outcome"] == "skipped"
    assert not env.docker.commands("build")
    assert not env.up._backups()


def test_downgrade_refused(env):
    env.http.add_release("0.9.5")
    record = env.up.update("0.9.5")
    assert record["outcome"] == "failed" and "downgrade" in record["reason"]
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"


def test_development_build_can_move_to_release(env):
    (env.root / "VERSION").write_text("0.0.0-dev\n")
    env.docker.container_version = "0.0.0-dev"
    assert env.up.update("1.1.0")["outcome"] == "success"


def test_prerelease_target_refused(env):
    record = env.up.update("1.2.0-rc.1")
    assert record["outcome"] == "failed" and "stable" in record["reason"]


def test_missing_release_fails_without_changes(env):
    record = env.up.update("9.9.9")
    assert record["outcome"] == "failed" and "not found" in record["reason"]
    assert (env.root / "app/main.py").read_text() == "# old\n"
    assert not env.docker.commands("build")


# ------------------------------------------------- verification failures (safe) ---

def assert_untouched(env):
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"
    assert (env.root / "app/main.py").read_text() == "# old\n"
    assert not env.docker.commands("build") and not env.docker.commands("up")


def test_checksum_mismatch_blocks_install(env):
    env.http.json.clear()
    env.http.add_release("1.1.0", sums=f"{'0' * 64}  selfhosted-runner-kit-1.1.0.tar.gz\n")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "Checksum mismatch" in record["reason"]
    assert_untouched(env)


def test_digest_disagreeing_with_sums_blocks_install(env):
    env.http.json.clear()
    env.http.add_release("1.1.0", digest="sha256:" + "1" * 64)
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "digest" in record["reason"]
    assert_untouched(env)


def test_matching_digest_accepted(env):
    env.http.json.clear()
    tar = make_release_tar("1.1.0")
    env.http.add_release("1.1.0", tar=tar, digest="sha256:" + hashlib.sha256(tar).hexdigest())
    assert env.up.update("1.1.0")["outcome"] == "success"


def test_artifact_version_must_match_target(env):
    env.http.json.clear()
    env.http.add_release("1.1.0", tar=make_release_tar("1.1.0", vfile="1.0.5"))
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "identifies itself" in record["reason"]
    assert_untouched(env)


def test_incomplete_artifact_refused(env):
    env.http.json.clear()
    tar = make_release_tar("1.1.0")
    with tarfile.open(fileobj=io.BytesIO(tar)) as src:
        keep = [m for m in src.getmembers() if not m.name.endswith("Dockerfile")]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as out:
            for m in keep:
                out.addfile(m, src.extractfile(m))
    env.http.add_release("1.1.0", tar=buf.getvalue())
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "Dockerfile is missing" in record["reason"]


def test_symlink_in_artifact_refused(env):
    env.http.json.clear()
    link = tarfile.TarInfo("selfhosted-runner-kit-1.1.0/app/evil")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/shadow"
    env.http.add_release("1.1.0", tar=make_release_tar("1.1.0", extra=[(link, None)]))
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "unsupported entry" in record["reason"]
    assert_untouched(env)


def test_release_without_checksum_asset_not_installable(env):
    env.http.json.clear()
    release = env.http.add_release("1.1.0")
    release["assets"] = release["assets"][:1]
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "not an installable" in record["reason"]


@pytest.mark.parametrize("ports", [[{"host_ip": "0.0.0.0", "target": 8080}], [{"target": 8080}]])
def test_compose_beyond_loopback_refused(env, ports):
    env.docker.compose_config = {"services": {"panel": {"ports": ports}}}
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "loopback" in record["reason"]
    assert_untouched(env)


@pytest.mark.parametrize("extra", [{"privileged": True}, {"network_mode": "host"}])
def test_compose_privileged_refused(env, extra):
    env.docker.compose_config = {"services": {"panel": {"ports": [], **extra}}}
    assert env.up.update("1.1.0")["outcome"] == "failed"
    assert_untouched(env)


def test_invalid_compose_refused(env):
    env.docker.fail["config --format json"] = updater.Result(1, "", "bad")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "not valid" in record["reason"]


def test_docker_daemon_down_fails_early(env):
    env.docker.fail["docker info"] = updater.Result(1)
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "Docker daemon" in record["reason"]
    assert not env.http.downloads


def test_low_disk_space_fails_early(env):
    env.cfg.min_free_bytes = 1 << 62
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "free disk space" in record["reason"]


def test_missing_env_file_fails_without_traceback(env):
    (env.root / ".env").unlink()
    with pytest.raises(updater.UpdateFailure, match="Cannot read"):
        env.up.update("1.1.0")


def test_bad_repository_in_env_refused(env):
    (env.root / ".env").write_text("UPDATE_REPOSITORY=not a repo\n")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "OWNER/REPOSITORY" in record["reason"]


def test_non_https_api_in_env_refused(env):
    (env.root / ".env").write_text("GITHUB_API_URL=http://evil.example\n")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "https" in record["reason"]


def test_backup_refuses_symlinks_in_managed_tree(env):
    (env.root / "app" / "sneaky").symlink_to("/etc/hostname")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "symbolic link" in record["reason"]
    assert_untouched(env)


# ------------------------------------------------------------------- rollback ---

def test_build_failure_rolls_back(env):
    env.docker.fail["build --pull"] = updater.Result(1, "boom", "")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "rolled_back" and "Building" in record["reason"]
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"
    assert (env.root / "app/main.py").read_text() == "# old\n"
    assert (env.root / "README.md").read_text() == "old readme\n"
    assert env.docker.container_version == "1.0.0"
    assert SECRET in (env.root / ".env").read_text()
    assert live_rows(env) == ([("keep-me",)], 2)
    assert env.docker.commands("tag", "sha256:previousimage", "selfhosted-runner-kit:local")
    assert any("--force-recreate" in c for c in env.docker.commands("up"))
    assert len(env.mails) == 1 and "rolled back" in env.mails[0][0]
    assert SECRET not in env.mails[0][1]


def test_unhealthy_new_version_rolls_back(env):
    state = {"calls": 0}

    def probe(url):
        state["calls"] += 1
        return env.docker.container_version == "1.0.0"  # new version never answers

    env.up.probe = probe
    record = env.up.update("1.1.0")
    assert record["outcome"] == "rolled_back" and "did not become healthy" in record["reason"]
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"
    assert env.docker.container_version == "1.0.0"


def test_version_mismatch_in_container_counts_as_unhealthy(env):
    original = env.docker.run

    def run(args, timeout=120, cwd=None):
        if args[:2] == ["docker", "exec"]:
            return updater.Result(0, "1.0.0\n" if (env.root / "VERSION").read_text().strip() == "1.0.0" else "stale\n")
        return original(args, timeout, cwd)

    env.docker.run = run
    record = env.up.update("1.1.0")
    assert record["outcome"] == "rolled_back"


def test_migrated_database_is_restored_when_schema_changed(env):
    original = env.docker.run

    def run(args, timeout=120, cwd=None):
        if args[:2] == ["docker", "compose"] and "up" in args and "--force-recreate" not in args:
            with sqlite3.connect(env.cfg.db) as db:  # the "new panel" migrates and writes
                db.execute("INSERT INTO t VALUES ('new-row')")
                db.execute("PRAGMA user_version = 3")
            return updater.Result(1, "compose up failed", "")
        return original(args, timeout, cwd)

    env.docker.run = run
    record = env.up.update("1.1.0")
    assert record["outcome"] == "rolled_back"
    assert live_rows(env) == ([("keep-me",)], 2)
    (aside,) = list((env.state / "replaced-databases").iterdir())
    with sqlite3.connect(aside / updater.DB_NAME) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert ("new-row",) in db.execute("SELECT x FROM t").fetchall()


def test_unchanged_schema_keeps_live_database(env):
    original = env.docker.run

    def run(args, timeout=120, cwd=None):
        if args[:2] == ["docker", "compose"] and "up" in args and "--force-recreate" not in args:
            with sqlite3.connect(env.cfg.db) as db:
                db.execute("INSERT INTO t VALUES ('written-meanwhile')")
            return updater.Result(1)
        return original(args, timeout, cwd)

    env.docker.run = run
    assert env.up.update("1.1.0")["outcome"] == "rolled_back"
    assert ("written-meanwhile",) in live_rows(env)[0]
    assert not (env.state / "replaced-databases").exists()


def test_missing_previous_image_is_rebuilt(env):
    env.docker.fail["tag sha256:previousimage selfhosted-runner-kit:local"] = updater.Result(1, "", "no such image")
    env.docker.fail["up -d --no-build panel"] = updater.Result(1)
    # the first up fails; the forced recreate during rollback must also work, so allow it
    original = env.docker.run

    def run(args, timeout=120, cwd=None):
        if "--force-recreate" in args:
            env.docker.container_version = (env.root / "VERSION").read_text().strip()
            return updater.Result(0)
        return original(args, timeout, cwd)

    env.docker.run = run
    assert env.up.update("1.1.0")["outcome"] == "rolled_back"
    rebuilds = [c for c in env.docker.commands("build") if env.docker.build_seen_version]
    assert len(rebuilds) == 2  # forward build + rebuild of the restored tree
    assert env.docker.build_seen_version[-1] == "1.0.0"


def test_rollback_failure_is_reported_and_notified(env):
    env.docker.fail["--force-recreate"] = updater.Result(1, "", "daemon error")
    env.docker.fail["build --pull"] = updater.Result(1, "", "")
    record = env.up.update("1.1.0")
    assert record["outcome"] == "rollback_failed"
    assert "DOWN" in env.mails[0][1]
    assert (env.root / "app/main.py").read_text() == "# old\n"  # code is nevertheless restored


def test_corrupt_backup_aborts_before_switch(env, monkeypatch):
    def bad_snapshot(source, dest):
        Path(dest).write_bytes(b"this is not a database")

    monkeypatch.setattr(updater, "snapshot_database", bad_snapshot)
    record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "integrity check" in record["reason"]
    assert_untouched(env)


def test_manual_rollback_refuses_to_race_with_an_active_update(env):
    # A running dashboard/systemd update owns update.lock. Manual rollback must
    # not enter the code/image/database replacement path concurrently.
    with updater.exclusive_lock(env.state / "update.lock", 0):
        before = (env.root / "VERSION").read_text()
        record = env.up.rollback()
    assert record["outcome"] == "failed"
    assert "update.lock" in record["reason"]
    assert (env.root / "VERSION").read_text() == before
    assert env.docker.commands("up") == []


def test_manual_rollback_lock_contention_does_not_reuse_previous_attempt(env):
    # A previous completed operation leaves self.ctx populated. A rejected rollback
    # must not finalize or mutate that stale attempt, append history, or notify.
    completed = env.up.update("1.1.0")
    previous_attempt = completed.copy()
    previous_history = history(env)
    previous_notifications = list(env.mails)
    previous_up_commands = list(env.docker.commands("up"))

    with updater.exclusive_lock(env.state / "update.lock", 0):
        record = env.up.rollback()

    assert record == {"outcome": "failed", "reason": "Another operation holds update.lock."}
    assert env.up.ctx["attempt"] == previous_attempt
    assert history(env) == previous_history
    assert env.mails == previous_notifications
    assert env.docker.commands("up") == previous_up_commands


def test_manual_rollback_prune_lock_contention_does_not_start_orphaned_attempt(env):
    # The update lock is available, but a concurrent prune/update owns prune.lock.
    # Rollback must acquire both locks before writing a new journal.
    completed = env.up.update("1.1.0")
    previous_attempt = completed.copy()
    previous_history = history(env)
    previous_notifications = list(env.mails)
    previous_journal = json.loads((env.state / "journal.json").read_text())

    with updater.exclusive_lock(env.cfg.prune_lock, 0):
        record = env.up.rollback()

    assert record == {"outcome": "failed", "reason": "Another operation holds " + env.cfg.prune_lock.name + "."}
    assert env.up.ctx["attempt"] == previous_attempt
    assert history(env) == previous_history
    assert env.mails == previous_notifications
    assert json.loads((env.state / "journal.json").read_text()) == previous_journal


def test_manual_rollback_without_db_restore(env):
    env.up.update("1.1.0")
    with sqlite3.connect(env.cfg.db) as db:
        db.execute("PRAGMA user_version = 3")
    record = env.up.rollback()
    assert record["outcome"] == "rollback_failed"
    assert "--restore-database" in full_log(env)
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"  # code restored, DB left for the admin


def test_manual_rollback_with_db_restore(env):
    env.up.update("1.1.0")
    with sqlite3.connect(env.cfg.db) as db:
        db.execute("PRAGMA user_version = 3")
    record = env.up.rollback(restore_database=True)
    assert record["outcome"] == "rolled_back"
    assert live_rows(env)[1] == 2
    assert env.docker.container_version == "1.0.0"


def test_manual_rollback_schema_unchanged(env):
    env.up.update("1.1.0")
    record = env.up.rollback()
    assert record["outcome"] == "rolled_back"
    assert (env.root / "app/main.py").read_text() == "# old\n"


def test_rollback_without_backup_or_unknown_backup(env):
    with pytest.raises(updater.UpdateFailure, match="no backup"):
        env.up.rollback()
    env.up.update("1.1.0")
    with pytest.raises(updater.UpdateFailure, match="No matching backup"):
        env.up.rollback("nope")


# ------------------------------------------------------------------- recovery ---

def write_journal(env, phase, backup=None):
    env.state.mkdir(parents=True, exist_ok=True)
    record = {"id": "a" * 32, "source": "ui", "started_at": "2026-01-01T00:00:00+00:00", "finished_at": None,
              "from_version": "1.0.0", "to_version": "1.1.0", "outcome": None, "reason": None, "log": "x.log"}
    (env.state / "logs").mkdir(exist_ok=True)
    (env.state / "journal.json").write_text(json.dumps({"attempt": record, "phase": phase, "backup": backup,
                                                        "prev_image_id": "sha256:previousimage", "runners": []}))


def test_interrupted_before_switch_is_failed_without_rollback(env):
    write_journal(env, "downloading")
    record = env.up.recover_interrupted()
    assert record["outcome"] == "failed" and "nothing had been changed" in record["reason"]
    assert not env.docker.commands("up")


def test_interrupted_after_switch_rolls_back(env):
    env.up.update("1.1.0")  # produces a real backup and a switched tree
    (backup,) = env.up._backups()
    write_journal(env, "building", str(backup))
    record = env.up.recover_interrupted()
    assert record["outcome"] == "rolled_back"
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"
    assert env.up.recover_interrupted() is None  # journal is closed


def test_no_journal_or_done_journal_is_noop(env):
    assert env.up.recover_interrupted() is None
    write_journal(env, "done")
    assert env.up.recover_interrupted() is None


def test_apply_recovers_then_processes_request(env):
    write_journal(env, "downloading")
    (env.cfg.updates / "request.json").write_text(json.dumps(
        {"schema": 1, "id": "b" * 32, "version": "1.1.0", "requested_by": "admin"}))
    assert env.up.apply_request() == 0
    outcomes = [h["outcome"] for h in history(env)]
    assert outcomes == ["failed", "success"]
    assert not (env.cfg.updates / "request.json").exists()
    assert history(env)[-1]["id"] == "b" * 32 and history(env)[-1]["source"] == "ui"


def test_apply_without_request_is_noop(env):
    assert env.up.apply_request() == 0
    assert not (env.state / "history.jsonl").exists()


@pytest.mark.parametrize("payload", ["not json", json.dumps([]), json.dumps({"schema": 2}),
                                     json.dumps({"schema": 1, "id": "x", "version": "1.1.0", "requested_by": "admin"}),
                                     json.dumps({"schema": 1, "id": "c" * 32, "version": "latest", "requested_by": "admin"}),
                                     json.dumps({"schema": 1, "id": "c" * 32, "version": "1.1.0", "requested_by": "root"}),
                                     "x" * 70000])
def test_invalid_requests_are_recorded_and_ignored(env, payload):
    (env.cfg.updates / "request.json").write_text(payload)
    assert env.up.apply_request() == 0
    assert history(env)[-1]["outcome"] == "failed" and "Invalid update request" in history(env)[-1]["reason"]
    assert not (env.cfg.updates / "request.json").exists()
    assert not env.docker.commands("build")


def test_request_symlink_is_not_followed(env, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("{}")
    (env.cfg.updates / "request.json").symlink_to(target)
    assert env.up.apply_request() == 0
    assert history(env)[-1]["outcome"] == "failed"
    assert target.exists()


def test_apply_is_serialized_by_lock(env):
    with updater.exclusive_lock(env.state / "update.lock", 0):
        (env.cfg.updates / "request.json").write_text(json.dumps(
            {"schema": 1, "id": "b" * 32, "version": "1.1.0", "requested_by": "admin"}))
        assert env.up.apply_request() == 1
    assert (env.cfg.updates / "request.json").exists()  # left for the next run


def test_update_waits_for_prune_lock(env):
    with updater.exclusive_lock(env.cfg.prune_lock, 0):
        record = env.up.update("1.1.0")
    assert record["outcome"] == "failed" and "holds" in record["reason"]
    assert_untouched(env)


# ------------------------------------------------------------- housekeeping ---

def test_retention_keeps_three_backups_and_matching_images(env):
    for index in range(4):
        env.up.now = lambda i=index: updater.utcnow().replace(microsecond=0) + __import__("datetime").timedelta(seconds=i * 5)
        (env.root / "VERSION").write_text(f"1.0.{index}\n")
        env.docker.container_version = f"1.0.{index}"
        env.http.json.clear()
        env.http.add_release("2.0.0")
        env.up.update("2.0.0")
    assert len(env.up._backups()) == updater.KEEP_BACKUPS
    removed = [c for c in env.docker.commands("rmi")]
    assert any("rollback-0.9.0" in c[-1] for c in removed)


def test_old_logs_are_pruned(env):
    env.state.mkdir(parents=True)
    (env.state / "logs").mkdir()
    for index in range(updater.KEEP_LOGS + 5):
        (env.state / "logs" / f"2020{index:04d}.log").write_text("x")
    env.up._prune_logs()
    assert len(list((env.state / "logs").glob("*.log"))) == updater.KEEP_LOGS


def test_unit_files_refreshed_only_when_installed(env):
    (env.root / "systemd" / updater.UNIT_FILES[0]).write_text("new unit")
    env.cfg.unit_dir.mkdir()
    (env.cfg.unit_dir / updater.UNIT_FILES[0]).write_text("old unit")
    env.up._refresh_units()
    assert (env.cfg.unit_dir / updater.UNIT_FILES[0]).read_text() == "new unit"
    (env.root / "systemd" / updater.UNIT_FILES[1]).write_text("path")
    env.up._refresh_units()
    assert not (env.cfg.unit_dir / updater.UNIT_FILES[1]).exists()
    assert env.docker.commands("daemon-reload")


def test_install_helper_creates_units_and_marker(env):
    for name in updater.HELPER_UNITS:
        (env.root / "systemd" / name).write_text(f"[{name}]")
    assert env.up.install_helper() == 0
    assert all((env.cfg.unit_dir / n).is_file() for n in updater.HELPER_UNITS)
    assert env.docker.commands("systemctl", "enable", "--now", updater.PATH_UNIT)
    marker = json.loads((env.cfg.updates / "helper.json").read_text())
    assert marker["schema"] == 1


def test_install_helper_requires_root(env, capsys):
    env.cfg.require_root = True
    if os.geteuid() != 0:
        assert env.up.install_helper() == 1
        assert "root" in capsys.readouterr().err


def test_failure_notification_errors_do_not_change_outcome(env):
    env.up.notifier = lambda subject, body: (_ for _ in ()).throw(OSError("smtp down"))
    env.docker.fail["build --pull"] = updater.Result(1)
    assert env.up.update("1.1.0")["outcome"] == "rolled_back"
    assert "Could not send the notification email" in full_log(env)


def test_send_mail_requires_configuration(env):
    env.up.env = {}
    assert env.up._send_mail("s", "b") is False


def test_run_update_requires_confirmation(env, capsys):
    assert env.up.run_update("1.1.0", confirmed=False) == 0
    assert "Nothing was changed" in capsys.readouterr().out
    assert (env.root / "VERSION").read_text().strip() == "1.0.0"
    assert env.up.run_update("1.1.0", confirmed=True) == 0
    assert (env.root / "VERSION").read_text().strip() == "1.1.0"


def test_run_update_picks_latest_stable(env, capsys):
    env.http.add_release("1.3.0")
    pre = env.http.add_release("2.0.0-rc.1")
    pre["prerelease"] = True
    assert env.up.run_update(None, confirmed=False) == 0
    assert "Target:    1.3.0" in capsys.readouterr().out


def test_status_command(env, capsys):
    env.up.update("1.1.0")
    assert env.up.status() == 0
    out = capsys.readouterr().out
    assert "Installed version: 1.1.0" in out and "success" in out and "Backups:" in out


def test_main_dispatch_errors_exit_nonzero(tmp_path, capsys):
    code = updater.main(["--root", str(tmp_path / "none"), "--state", str(tmp_path / "s"), "update", "--yes"])
    assert code == 1
    assert "error:" in capsys.readouterr().err


def test_updater_is_stdlib_only():
    import ast
    stdlib = set(sys.stdlib_module_names)
    tree = ast.parse(SCRIPT.read_text())
    imported = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 0}
    assert imported - stdlib - {"app"} == set()
    assert parse_version("1.0.0")
