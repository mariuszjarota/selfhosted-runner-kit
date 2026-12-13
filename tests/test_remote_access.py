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
    assert "remote-access.sh" not in installer


def test_remote_access_requires_secure_cookies_and_access_policy():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert "grep -Eq '^COOKIE_SECURE=true$'" in script
    assert "Confirm Cloudflare Access is configured" in script
    assert "unauthenticated access is denied" in script


def test_tunnel_token_is_stored_with_restricted_permissions():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    service = (ROOT / "systemd" / "selfhosted-runner-kit-tunnel.service").read_text()
    assert 'install -d -o root -g root -m 0700 "$CONFIG_DIR"' in script
    assert 'chmod 0600 "$tmp"' in script
    assert 'chown root:root "$tmp"' in script
    assert 'printf \'%s\' "$token" > "$tmp"' in script
    assert "--token-file /etc/cloudflared/tunnel.token" in service
    assert 'echo "$token"' not in script


def test_remote_managed_tunnel_does_not_read_local_config_or_expose_other_services():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    service = (ROOT / "systemd" / "selfhosted-runner-kit-tunnel.service").read_text()
    assert "--config" not in script
    assert "--config" not in service
    assert "docker.sock" not in script
    assert "127.0.0.1:2375" not in script
    assert "127.0.0.1:2376" not in script
    assert "2375" not in service
    assert "2376" not in service


def test_cloudflared_uses_cloudflare_signed_apt_repository():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert "https://pkg.cloudflare.com/cloudflare-main.gpg" in script
    assert "signed-by=/usr/share/keyrings/cloudflare-main.gpg" in script
    assert "apt-get install -y cloudflared" in script


def test_token_rotation_restores_previous_credential_on_failure():
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert "cp --preserve=mode,ownership" in script
    assert "previous token restored" in script


def test_project_uninstaller_removes_tunnel_service_and_token():
    uninstall = (ROOT / "scripts" / "uninstall.sh").read_text()
    assert "selfhosted-runner-kit-tunnel.service" in uninstall
    assert 'rm -f /etc/cloudflared/tunnel.token' in uninstall
    assert "systemctl daemon-reload" in uninstall
