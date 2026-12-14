# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import hashlib
import os
import subprocess
import tarfile

import pytest

from scripts import build_release
from scripts.build_release import ReleaseBuildError, build, main


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "tests").mkdir()
    (root / ".github" / "workflows").mkdir(parents=True)
    files = {"VERSION": "0.0.0-dev\n", "Dockerfile": "FROM scratch\n", "app/main.py": "print('hi')\n",
             "scripts/install.sh": "#!/bin/sh\n", "tests/test_x.py": "pass\n", ".github/workflows/ci.yml": "x\n"}
    for name, content in files.items():
        (root / name).write_text(content)
    (root / "scripts" / "install.sh").chmod(0o755)
    (root / "untracked.txt").write_text("never packaged")
    git(root, "init", "-q")
    git(root, "add", "VERSION", "Dockerfile", "app", "scripts", "tests", ".github")
    git(root, "commit", "-q", "-m", "init")
    return root


def members(path):
    with tarfile.open(path) as archive:
        return {member.name: member for member in archive.getmembers()}, None


def read_member(path, name):
    with tarfile.open(path) as archive:
        return archive.extractfile(name).read()


def test_artifact_has_one_top_level_directory_and_a_stamped_version(repo, tmp_path):
    artifact, sums = build(repo, "v1.2.3", tmp_path / "dist")
    assert artifact.name == "selfhosted-runner-kit-1.2.3.tar.gz" and sums.name == "SHA256SUMS"
    found, _ = members(artifact)
    assert {name.split("/")[0] for name in found} == {"selfhosted-runner-kit-1.2.3"}
    assert read_member(artifact, "selfhosted-runner-kit-1.2.3/VERSION") == b"1.2.3\n"
    assert "selfhosted-runner-kit-1.2.3/Dockerfile" in found


def test_only_tracked_non_test_files_are_packaged(repo, tmp_path):
    artifact, _ = build(repo, "v1.2.3", tmp_path / "dist")
    names = {name.split("/", 1)[1] for name in members(artifact)[0]}
    assert names == {"VERSION", "Dockerfile", "app/main.py", "scripts/install.sh"}


def test_members_are_regular_files_with_normalised_metadata(repo, tmp_path):
    artifact, _ = build(repo, "v1.2.3", tmp_path / "dist")
    found, _ = members(artifact)
    for member in found.values():
        assert member.isfile() and member.uid == member.gid == 0 and member.uname == member.gname == ""
    assert found["selfhosted-runner-kit-1.2.3/scripts/install.sh"].mode == 0o755
    assert found["selfhosted-runner-kit-1.2.3/app/main.py"].mode == 0o644


def test_checksum_file_matches_the_artifact_in_sha256sum_format(repo, tmp_path):
    artifact, sums = build(repo, "v1.2.3", tmp_path / "dist")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert sums.read_text() == f"{digest}  selfhosted-runner-kit-1.2.3.tar.gz\n"


def test_build_is_reproducible(repo, tmp_path):
    first, _ = build(repo, "v1.2.3", tmp_path / "one")
    for path in repo.rglob("*"):
        if path.is_file():
            os.utime(path, (1_000_000_000, 1_000_000_000))
    second, _ = build(repo, "v1.2.3", tmp_path / "two")
    assert first.read_bytes() == second.read_bytes()


def test_source_date_epoch_controls_member_timestamps(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    artifact, _ = build(repo, "v1.2.3", tmp_path / "dist")
    assert {member.mtime for member in members(artifact)[0].values()} == {1700000000}


def test_prerelease_tags_are_built_but_unversioned_or_metadata_tags_are_refused(repo, tmp_path):
    artifact, _ = build(repo, "v1.3.0-rc.1", tmp_path / "dist")
    assert artifact.name == "selfhosted-runner-kit-1.3.0-rc.1.tar.gz"
    for tag in ("latest", "1.2", "v1.2", "v1.2.3+build.7", "", "v01.2.3"):
        with pytest.raises(ReleaseBuildError):
            build(repo, tag, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_symlinks_are_never_packaged(repo, tmp_path):
    (repo / "evil").symlink_to("/etc/passwd")
    git(repo, "add", "evil")
    git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(ReleaseBuildError, match="non-regular"):
        build(repo, "v1.2.3", tmp_path / "dist")
    assert not (tmp_path / "dist" / "SHA256SUMS").exists()


def test_cli_reports_success_and_failure(repo, tmp_path, capsys):
    assert main(["--tag", "v2.0.0", "--root", str(repo), "--output", str(tmp_path / "out")]) == 0
    assert "selfhosted-runner-kit-2.0.0.tar.gz" in capsys.readouterr().out
    assert main(["--tag", "nope", "--root", str(repo), "--output", str(tmp_path / "out2")]) == 1
    assert "error:" in capsys.readouterr().err


def test_module_reuses_the_shared_artifact_naming():
    from app.version import ARTIFACT_PREFIX, CHECKSUM_ASSET
    assert (build_release.ARTIFACT_PREFIX, build_release.CHECKSUM_ASSET) == (ARTIFACT_PREFIX, CHECKSUM_ASSET)
