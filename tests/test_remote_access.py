# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_remote_access_is_opt_in_and_targets_loopback_only():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    compose = (ROOT / "compose.yaml").read_text()

    assert '"127.0.0.1:8080:8080"' in compose
    assert 'readonly ORIGIN="http://127.0.0.1:8080"' in script
    assert "cmd_install" in script
    assert "enable --now" in script
    assert "scripts/remote-access.sh install" not in (ROOT / "scripts" / "install.sh").read_text()


def test_tunnel_token_is_not_embedded_in_config_or_service():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert 'printf \'%s\' "$token"' in script
    assert 'echo "$token"' not in script
    assert 'chown root:root "$tmp"' in script
    assert "token-file ${CREDENTIAL_FILE}" in script
    assert "printf '%s' "$token"" in script
    assert "echo "$token"" not in script
    assert "ReadWritePaths=${CONFIG_DIR}" in script


def test_tunnel_never_publishes_docker_or_runner_control_endpoints():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()

    assert 'readonly ORIGIN="http://127.0.0.1:8080"' in script
    assert "127.0.0.1:2375" not in script
    assert "docker.sock" not in script
    assert "runner port" in script
