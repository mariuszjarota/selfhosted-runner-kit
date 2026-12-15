# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Static invariants of the update tooling: units, installer, image build and release workflow."""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def text(path):
    return (ROOT / path).read_text(encoding="utf-8")


def test_update_units_are_consistent():
    path_unit = text("systemd/selfhosted-runner-kit-update.path")
    service = text("systemd/selfhosted-runner-kit-update.service")
    assert "PathExists=/opt/selfhosted-runner-kit/data/updates/request.json" in path_unit
    assert "Unit=selfhosted-runner-kit-update.service" in path_unit
    assert re.search(r"(?m)^ExecStart=/usr/bin/python3 /opt/selfhosted-runner-kit/scripts/updater.py apply$", service)
    assert "Type=oneshot" in service and "NoNewPrivileges=true" in service
    assert "TimeoutStartSec" in service and "StartLimitBurst" in service


def test_updater_unit_list_matches_shipped_units():
    sys.path.insert(0, str(ROOT))
    source = text("scripts/updater.py")
    tree = ast.parse(source)
    units = next(ast.literal_eval(n.value) for n in ast.walk(tree)
                 if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "UNIT_FILES")
    for name in units:
        assert (ROOT / "systemd" / name).is_file(), name


def test_installer_installs_helper_and_uninstaller_removes_it():
    install, uninstall = text("scripts/install.sh"), text("scripts/uninstall.sh")
    assert 'updater.py" install-helper' in install
    assert install.index("docker compose up -d") < install.index("install-helper")
    assert "Enable guided Cloudflare Tunnel remote access now?" in install
    assert 'remote-access.sh" install' in install
    for unit in ("selfhosted-runner-kit-update.service", "selfhosted-runner-kit-update.path"):
        assert unit in uninstall
    assert "/var/lib/selfhosted-runner-kit" in uninstall


def test_image_carries_version_file_and_context_keeps_it():
    assert re.search(r"(?m)^COPY VERSION \./VERSION$", text("Dockerfile"))
    ignored = [line.strip() for line in text(".dockerignore").splitlines()]
    assert "VERSION" not in ignored


def test_repository_version_is_development_marker():
    assert text("VERSION").strip() == "0.0.0-dev"


def test_env_example_documents_update_settings():
    env = text(".env.example")
    for line in ("UPDATE_POLICY=manual", "UPDATE_CHECK_INTERVAL_HOURS=24", "RUNNER_IMAGE_PULL_POLICY=if-missing",
                 "UPDATE_REPOSITORY=mariuszjarota/selfhosted-runner-kit"):
        assert re.search(rf"(?m)^{re.escape(line)}$", env)


def test_release_workflow_is_least_privilege_and_verified():
    workflow = text(".github/workflows/release.yml")
    assert re.search(r"(?m)^permissions:\n  contents: read$", workflow)
    assert workflow.count("contents: write") == 1
    assert "needs: verify" in workflow
    assert "scripts/build_release.py" in workflow and "--verify-tag" in workflow
    assert "${{ github.ref_name }}" not in re.sub(r"(?m)^\s+TAG: \$\{\{ github.ref_name \}\}$", "", workflow)
    assert "pytest" in workflow


def test_failure_issue_workflow_covers_release():
    assert '"Release"' in text(".github/workflows/issue-on-failure.yml")
    assert "`Release`" in text("docs/AUTOMATED_FAILURE_ISSUES.md")


def test_dashboard_side_modules_are_stdlib_free_of_third_party():
    for path in ("app/version.py",):
        tree = ast.parse(text(path))
        names = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 0}
        assert names <= set(sys.stdlib_module_names), path


def test_updates_documentation_exists_and_is_linked():
    assert (ROOT / "docs/UPDATES.md").is_file()
    assert "](docs/UPDATES.md)" in text("README.md")
    guide = text("docs/UPDATES.md")
    for needle in ("rollback", "SHA256SUMS", "install-helper", "RUNNER_IMAGE_PULL_POLICY", "immutable"):
        assert needle in guide
