# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def test_remote_access_is_opt_in_and_targets_loopback_only():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    compose = (ROOT / "compose.yaml").read_text()
    installer = (ROOT / "scripts" / "install.sh").read_text()
    assert '"127.0.0.1:8080:8080"' in compose
    assert 'readonly ORIGIN="http://127.0.0.1:8080"' in script
    assert "cmd_install" in script
    assert "enable --now" in script
    assert "remote-access.sh" not in installer

def test_tunnel_token_is_stored_with_restricted_permissions():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert 'install -d -o root -g root -m 0700 "$CONFIG_DIR"' in script
    assert 'chmod 0600 "$tmp"' in script
    assert 'chown root:root "$tmp"' in script
    assert 'printf \'%s\' "$token" >"$tmp"' in script
    assert "run --token-file ${CREDENTIAL_FILE}" in script
    assert 'echo "$token"' not in script

def test_tunnel_does_not_publish_internal_control_endpoints():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    service = (ROOT / "systemd" / "selfhosted-runner-kit-tunnel.service").read_text()
    assert 'readonly ORIGIN="http://127.0.0.1:8080"' in script
    assert "docker.sock" not in script
    assert "127.0.0.1:2375" not in script
    assert "127.0.0.1:2376" not in script
    assert "2375" not in service
    assert "2376" not in service
