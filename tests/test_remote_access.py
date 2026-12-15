# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import importlib.util
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("remote_access", ROOT / "scripts" / "remote_access.py")
remote_access = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(remote_access)


def test_remote_access_is_opt_in_and_panel_origin_stays_loopback_only():
    compose = (ROOT / "compose.yaml").read_text()
    installer = (ROOT / "scripts" / "install.sh").read_text()
    script = (ROOT / "scripts" / "remote-access.sh").read_text()
    assert '"127.0.0.1:8080:8080"' in compose
    assert 'ORIGIN = "http://127.0.0.1:8080"' in (ROOT / "scripts" / "remote_access.py").read_text()
    assert "Enable guided Cloudflare Tunnel remote access now?" in installer
    assert 'remote_access.py" setup' in script
    assert "remote-access.sh" not in compose


def test_hostname_and_email_validation():
    assert remote_access.validate_inputs("example.com", "runners.example.com", "admin@example.com") == (
        "example.com", "runners.example.com", "admin@example.com"
    )
    for zone, hostname, email in [
        ("example.com", "runners.other.com", "admin@example.com"),
        ("example.com", "runners.example.com", "not-an-email"),
        ("example.com", "https://runners.example.com", "admin@example.com"),
        ("bad zone", "runners.bad zone", "admin@example.com"),
    ]:
        try:
            remote_access.validate_inputs(zone, hostname, email)
        except remote_access.SetupError:
            pass
        else:
            raise AssertionError("Invalid Cloudflare setup input was accepted")


def test_tunnel_ingress_only_routes_panel_and_has_terminal_fallback():
    config = remote_access.build_tunnel_config("runners.example.com")
    assert config == {
        "config": {"ingress": [
            {"hostname": "runners.example.com", "service": "http://127.0.0.1:8080"},
            {"service": "http_status:404"},
        ]}
    }
    assert all("docker.sock" not in str(rule) and "2375" not in str(rule) for rule in config["config"]["ingress"])


def test_access_policy_is_restricted_to_explicit_admin_and_mfa():
    payload = remote_access.build_access_app_payload("runners.example.com", "admin@example.com")
    policy = payload["policies"][0]
    assert payload["type"] == "self_hosted"
    assert policy["decision"] == "allow"
    assert policy["include"] == [{"email": {"email": "admin@example.com"}}]
    assert policy["exclude"] == []
    assert payload["mfa_config"] == {
        "mfa_disabled": False,
        "session_duration": "1h",
        "allowed_authenticators": ["totp", "security_key"],
    }


def test_api_request_never_includes_token_in_cloudflare_error(monkeypatch):
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self):
            return json.dumps({"success": False, "errors": [{"message": "permission denied"}]}).encode()

    monkeypatch.setattr(remote_access.urllib.request, "urlopen", lambda *_args, **_kwargs: Response())
    try:
        remote_access.api_request("super-secret-token", "GET", "/zones")
    except remote_access.SetupError as exc:
        assert "permission denied" in str(exc)
        assert "super-secret-token" not in str(exc)
    else:
        raise AssertionError("Failed Cloudflare API response was accepted")


def test_setup_provisions_api_resources_and_persists_only_tunnel_credential(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "selfhosted-runner-kit.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(remote_access, "write_service", lambda: calls.append(("service", None)))
    monkeypatch.setattr(remote_access, "verify_public_access", lambda _host: None)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(remote_access.os, "chown", lambda *_args: None)
    answers = iter(["example.com", "runners.example.com", "admin@example.com"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token-never-persisted")

    def fake_api(token, method, path, payload=None):
        assert token == "api-token-never-persisted"
        calls.append((method, path, payload))
        if path.startswith("/zones?"):
            return [{"name": "example.com", "id": "zone-1", "account": {"id": "account-1"}}]
        if path.endswith("/access/identity_providers?per_page=100"):
            return [{"id": "idp-1", "type": "onetimepin"}]
        if path.endswith("/dns_records?name=runners.example.com&per_page=100"):
            return []
        if path.endswith("/access/apps?domain=runners.example.com&exact=true&per_page=100"):
            return []
        if method == "POST" and path.endswith("/cfd_tunnel"):
            return {"id": "tunnel-1"}
        if method == "POST" and path.endswith("/dns_records"):
            return {"id": "dns-1"}
        if method == "POST" and path.endswith("/access/apps"):
            return {"id": "app-1"}
        if path.endswith("/tunnel-1/token"):
            return "eyJ-test-tunnel-token"
        if path.endswith("/tunnel-1"):
            return {"status": "healthy"}
        return {}

    monkeypatch.setattr(remote_access, "api_request", fake_api)
    remote_access.PANEL_DIR.mkdir()
    (remote_access.PANEL_DIR / ".env").write_text("COOKIE_SECURE=false\n")
    remote_access.provision()

    state = json.loads(remote_access.STATE_FILE.read_text())
    assert state["hostname"] == "runners.example.com"
    assert state["access_app_id"] == "app-1"
    assert remote_access.TOKEN_FILE.read_text().strip() == "eyJ-test-tunnel-token"
    assert "COOKIE_SECURE=true" in (remote_access.PANEL_DIR / ".env").read_text()
    assert "api-token-never-persisted" not in remote_access.STATE_FILE.read_text()
    assert any(call[0] == "PUT" and call[1].endswith("/configurations") for call in calls if len(call) == 3)
    assert any(call[0] == "POST" and call[1].endswith("/access/apps") for call in calls if len(call) == 3)
    access_index = next(i for i, call in enumerate(calls) if len(call) == 3 and call[0] == "POST" and call[1].endswith("/access/apps"))
    dns_index = next(i for i, call in enumerate(calls) if len(call) == 3 and call[0] == "POST" and call[1].endswith("/dns_records"))
    assert access_index < dns_index


def test_ensure_panel_ready_starts_a_stopped_panel_and_waits_for_health(monkeypatch, tmp_path):
    commands = []
    responses = iter([
        subprocess.CompletedProcess(["curl"], 7, "", "Connection refused"),
        subprocess.CompletedProcess(["curl"], 0, "", ""),
    ])

    def fake_run(command, **kwargs):
        commands.append((command, kwargs.get("cwd")))
        if command[:4] == ["docker", "compose", "up", "-d"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "curl":
            return next(responses)
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path)
    monkeypatch.setattr(remote_access, "run", fake_run)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)

    remote_access.ensure_panel_ready(timeout_seconds=10)

    assert commands[0][0] == ["docker", "compose", "up", "-d", "panel"]
    assert sum(command[0] == "curl" for command, _cwd in commands) == 2
    assert commands[0][1] == tmp_path
    assert all(cwd is None for command, cwd in commands[1:])


def test_ensure_panel_ready_reports_compose_start_failure_and_diagnostics(monkeypatch, tmp_path):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[:4] == ["docker", "compose", "up", "-d"]:
            return subprocess.CompletedProcess(command, 1, "", "Docker daemon unavailable")
        if command[:4] == ["docker", "compose", "ps", "--all"]:
            return subprocess.CompletedProcess(command, 0, "panel exited (1)", "")
        if command[:4] == ["docker", "compose", "logs", "--no-color"]:
            return subprocess.CompletedProcess(command, 0, "Application startup failed", "")
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path)
    monkeypatch.setattr(remote_access, "run", fake_run)

    try:
        remote_access.ensure_panel_ready(timeout_seconds=1)
    except remote_access.SetupError as exc:
        message = str(exc)
        assert "Could not start the management panel" in message
        assert "Docker daemon unavailable" in message
        assert "panel exited (1)" in message
        assert "Application startup failed" in message
    else:
        raise AssertionError("Panel startup failure was not reported")

    assert not any(command[0] == "curl" for command in commands)


def test_ensure_panel_ready_includes_health_endpoint_error_body(monkeypatch, tmp_path):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[:4] == ["docker", "compose", "up", "-d"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "curl":
            return subprocess.CompletedProcess(
                command, 22, "Docker unavailable: Cannot connect to the Docker daemon", "HTTP 503"
            )
        if command[0:3] == ["docker", "compose", "ps"]:
            return subprocess.CompletedProcess(command, 0, "panel running (unhealthy)", "")
        if command[0:3] == ["docker", "compose", "logs"]:
            return subprocess.CompletedProcess(command, 0, "startup log", "")
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path)
    monkeypatch.setattr(remote_access, "run", fake_run)

    try:
        remote_access.ensure_panel_ready(timeout_seconds=0)
    except remote_access.SetupError as exc:
        assert "Docker unavailable: Cannot connect to the Docker daemon" in str(exc)
        assert "panel running (unhealthy)" in str(exc)
    else:
        raise AssertionError("An unhealthy Docker-backed health endpoint was accepted")

    curl_command = next(command for command in commands if command[0] == "curl")
    assert "--fail-with-body" in curl_command


def test_panel_startup_diagnostics_redact_secrets(monkeypatch, tmp_path):
    outputs = iter([
        subprocess.CompletedProcess([], 0, '{"State":"running"}', ""),
        subprocess.CompletedProcess([], 0, "api_token=super-secret Bearer abc.def.ghi eyJabcdefghijklmnop.qwerty", ""),
    ])
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path)
    monkeypatch.setattr(remote_access, "run", lambda *_args, **_kwargs: next(outputs))

    diagnostics = remote_access.panel_startup_diagnostics()

    assert "running" in diagnostics
    assert "super-secret" not in diagnostics
    assert "abc.def.ghi" not in diagnostics
    assert "eyJabcdefghijklmnop" not in diagnostics
    assert "[REDACTED]" in diagnostics


def test_setup_restores_cookie_setting_when_local_panel_is_unhealthy(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "state.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access.os, "chown", lambda *_args: None)

    def fake_run(command, **_kwargs):
        status = 1 if command[0] == "curl" else 0
        return subprocess.CompletedProcess(command, status, "", "")

    monkeypatch.setattr(remote_access, "run", fake_run)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(remote_access, "PANEL_STARTUP_TIMEOUT", 0)
    remote_access.PANEL_DIR.mkdir()
    env_file = remote_access.PANEL_DIR / ".env"
    env_file.write_text("COOKIE_SECURE=false\nOTHER=value\n")
    try:
        remote_access.provision()
    except remote_access.SetupError as exc:
        assert "did not become healthy" in str(exc)
    else:
        raise AssertionError("Setup continued with an unhealthy panel")
    assert env_file.read_text() == "COOKIE_SECURE=false\nOTHER=value\n"


def test_cloudflare_provisioning_failure_rolls_back_created_tunnel(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "selfhosted-runner-kit.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(remote_access, "write_service", lambda: None)
    monkeypatch.setattr(remote_access.os, "chown", lambda *_args: None)
    answers = iter(["example.com", "runners.example.com", "admin@example.com"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token")

    def failing_api(_token, method, path, _payload=None):
        calls.append((method, path))
        if path.startswith("/zones?"):
            return [{"name": "example.com", "id": "zone-1", "account": {"id": "account-1"}}]
        if path.endswith("/access/identity_providers?per_page=100"):
            return [{"id": "idp-1", "type": "onetimepin"}]
        if path.endswith("/dns_records?name=runners.example.com&per_page=100"):
            return []
        if path.endswith("/access/apps?domain=runners.example.com&exact=true&per_page=100"):
            return []
        if method == "POST" and path.endswith("/cfd_tunnel"):
            return {"id": "tunnel-created"}
        if method == "PUT":
            return {}
        if method == "POST" and path.endswith("/access/apps"):
            return {"id": "app-created"}
        if method == "POST" and path.endswith("/dns_records"):
            return {"id": "dns-created"}
        if method == "GET" and path.endswith("/tunnel-created/token"):
            raise remote_access.SetupError("simulated token retrieval failure")
        return {}

    monkeypatch.setattr(remote_access, "api_request", failing_api)
    remote_access.PANEL_DIR.mkdir()
    (remote_access.PANEL_DIR / ".env").write_text("COOKIE_SECURE=true\n")
    try:
        remote_access.provision()
    except remote_access.SetupError as exc:
        assert "simulated token retrieval failure" in str(exc)
    else:
        raise AssertionError("Provisioning failure was not surfaced")
    deleted = [(method, path) for method, path in calls if method == "DELETE"]
    assert deleted == [
        ("DELETE", "/zones/zone-1/dns_records/dns-created"),
        ("DELETE", "/accounts/account-1/access/apps/app-created"),
        ("DELETE", "/accounts/account-1/cfd_tunnel/tunnel-created/connections"),
        ("DELETE", "/accounts/account-1/cfd_tunnel/tunnel-created"),
    ]
    assert not remote_access.TOKEN_FILE.exists()
    assert not remote_access.STATE_FILE.exists()


def test_setup_requires_existing_access_identity_provider(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "state.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    answers = iter(["example.com", "runners.example.com", "admin@example.com"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token")

    def fake_api(_token, method, path, _payload=None):
        calls.append((method, path))
        if path.startswith("/zones?"):
            return [{"name": "example.com", "id": "zone-1", "account": {"id": "account-1"}}]
        if path.endswith("/access/identity_providers?per_page=100"):
            return []
        return []

    monkeypatch.setattr(remote_access, "api_request", fake_api)
    remote_access.PANEL_DIR.mkdir()
    (remote_access.PANEL_DIR / ".env").write_text("COOKIE_SECURE=true\n")
    try:
        remote_access.provision()
    except remote_access.SetupError as exc:
        assert "identity provider" in str(exc)
    else:
        raise AssertionError("Setup continued without an Access identity provider")
    assert not any(method == "POST" for method, _path in calls)


def test_remove_deletes_only_resources_recorded_in_managed_state(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "selfhosted-runner-kit.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access.os, "chown", lambda *_args: None)
    actions = []
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: actions.append(("run", command)) or subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token")
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    remote_access.PANEL_DIR.mkdir()
    (remote_access.PANEL_DIR / ".env").write_text("COOKIE_SECURE=true\nOTHER=value\n")
    remote_access.CONFIG_DIR.mkdir()
    remote_access.SERVICE_FILE.parent.mkdir()
    remote_access.SERVICE_FILE.write_text("[Service]\\n")
    remote_access.TOKEN_FILE.write_text("eyJ-secret-tunnel-token")
    remote_access.STATE_FILE.write_text(json.dumps({
        "managed_by": "selfhosted-runner-kit", "account_id": "account-1", "zone_id": "zone-1",
        "hostname": "runners.example.com", "tunnel_id": "tunnel-1", "tunnel_name": "runner",
        "dns_record_id": "dns-1", "access_app_id": "app-1",
    }))
    deleted = []
    def record_api(_token, method, path, _payload=None):
        deleted.append((method, path))
        actions.append(("api", path))
        return {}
    monkeypatch.setattr(remote_access, "api_request", record_api)
    remote_access.remove()
    assert deleted == [
        ("DELETE", "/zones/zone-1/dns_records/dns-1"),
        ("DELETE", "/accounts/account-1/access/apps/app-1"),
        ("DELETE", "/accounts/account-1/cfd_tunnel/tunnel-1/connections"),
        ("DELETE", "/accounts/account-1/cfd_tunnel/tunnel-1"),
    ]
    stop_index = next(i for i, action in enumerate(actions) if action[0] == "run" and action[1][:2] == ["systemctl", "stop"])
    cleanup_index = next(i for i, action in enumerate(actions) if action[0] == "api" and action[1].endswith("/connections"))
    tunnel_delete_index = next(i for i, action in enumerate(actions) if action[0] == "api" and action[1].endswith("/tunnel-1"))
    assert stop_index < cleanup_index < tunnel_delete_index
    assert not remote_access.TOKEN_FILE.exists()
    assert not remote_access.STATE_FILE.exists()
    assert "COOKIE_SECURE=false" in (remote_access.PANEL_DIR / ".env").read_text()
    assert "OTHER=value" in (remote_access.PANEL_DIR / ".env").read_text()


def test_legacy_token_only_remove_preserves_cloudflare_resources_and_cleans_local_files(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "selfhosted-runner-kit.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    remote_access.CONFIG_DIR.mkdir()
    remote_access.LEGACY_TOKEN_FILE.write_text("legacy-secret-token")
    remote_access.SERVICE_FILE.parent.mkdir()
    remote_access.SERVICE_FILE.write_text("[Service]\n")
    remote_access.remove()
    assert not remote_access.LEGACY_TOKEN_FILE.exists()
    assert not remote_access.SERVICE_FILE.exists()


def test_secret_prompt_refuses_noninteractive_stdin(monkeypatch):
    class NoTerminal:
        def isatty(self):
            return False

    monkeypatch.setattr(remote_access.sys, "stdin", NoTerminal())
    monkeypatch.setattr(remote_access.sys, "stdout", NoTerminal())
    try:
        remote_access.get_secret("token: ")
    except remote_access.SetupError as exc:
        assert "interactive terminal" in str(exc)
    else:
        raise AssertionError("Credential prompt fell back to potentially echoed stdin")


def test_post_requests_are_not_retried_after_uncertain_server_error(monkeypatch):
    import io
    calls = []

    def fail_post(request, **_kwargs):
        calls.append(request.method)
        body = json.dumps({"success": False, "errors": [{"message": "temporary server error"}]}).encode()
        raise remote_access.urllib.error.HTTPError(request.full_url, 500, "server error", {}, io.BytesIO(body))

    monkeypatch.setattr(remote_access.urllib.request, "urlopen", fail_post)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    try:
        remote_access.api_request("api-token", "POST", "/accounts/account/cfd_tunnel", {"name": "runner"})
    except remote_access.SetupError:
        pass
    else:
        raise AssertionError("Failed create request was not surfaced")
    assert calls == ["POST"]


def test_uncertain_create_reconciliation_waits_for_resource_visibility(monkeypatch):
    calls = []

    def delayed_list(_token, method, _path, _payload=None):
        calls.append(method)
        return [] if len(calls) < 3 else [{"id": "resource-1", "name": "runner"}]

    monkeypatch.setattr(remote_access, "api_request", delayed_list)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    result = remote_access.recover_created_result(
        "api-token", "/accounts/account/cfd_tunnel?name=runner",
        lambda item: item.get("name") == "runner",
        "tunnel", remote_access.SetupError("uncertain POST response"),
    )
    assert result["id"] == "resource-1"
    assert calls == ["GET", "GET", "GET"]


def test_setup_refuses_incomplete_dns_lookup_before_creating_resources(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path / "panel")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "state.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "", ""))
    answers = iter(["example.com", "runners.example.com", "admin@example.com"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token")

    def incomplete_api(_token, method, path, _payload=None):
        calls.append((method, path))
        if path.startswith("/zones?"):
            return [{"name": "example.com", "id": "zone-1", "account": {"id": "account-1"}}]
        if path.endswith("/access/identity_providers?per_page=100"):
            return [{"id": "idp-1"}]
        if path.endswith("/dns_records?name=runners.example.com&per_page=100"):
            return None
        return []

    monkeypatch.setattr(remote_access, "api_request", incomplete_api)
    remote_access.PANEL_DIR.mkdir()
    (remote_access.PANEL_DIR / ".env").write_text("COOKIE_SECURE=true\n")
    try:
        remote_access.provision()
    except remote_access.SetupError as exc:
        assert "incomplete DNS lookup" in str(exc)
    else:
        raise AssertionError("Setup continued after an incomplete DNS lookup")
    assert not any(method == "POST" for method, _path in calls)


def test_remove_keeps_access_policy_if_dns_deletion_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "LEGACY_TOKEN_FILE", tmp_path / "legacy-tunnel.token")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", tmp_path / "tunnel.token")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "etc-cloudflared")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "selfhosted-runner-kit.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    monkeypatch.setattr(remote_access.getpass, "getpass", lambda _prompt: "api-token")
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    remote_access.CONFIG_DIR.mkdir()
    remote_access.TOKEN_FILE.write_text("eyJ-secret-tunnel-token")
    remote_access.STATE_FILE.write_text(json.dumps({
        "managed_by": "selfhosted-runner-kit", "account_id": "account-1", "zone_id": "zone-1",
        "hostname": "runners.example.com", "tunnel_id": "tunnel-1", "tunnel_name": "runner",
        "dns_record_id": "dns-1", "access_app_id": "app-1",
    }))
    deleted = []

    def fail_dns(_token, method, path, _payload=None):
        deleted.append((method, path))
        raise remote_access.SetupError("DNS deletion denied")

    monkeypatch.setattr(remote_access, "api_request", fail_dns)
    try:
        remote_access.remove()
    except remote_access.SetupError as exc:
        assert "DNS deletion denied" in str(exc)
    else:
        raise AssertionError("Removal continued after DNS deletion failed")
    assert deleted == [("DELETE", "/zones/zone-1/dns_records/dns-1")]
    assert remote_access.STATE_FILE.exists()
    assert remote_access.TOKEN_FILE.exists()


def test_runtime_cookie_check_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(remote_access, "PANEL_DIR", tmp_path)
    monkeypatch.setattr(
        remote_access, "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 1, "", "COOKIE_SECURE is false"),
    )
    try:
        remote_access.verify_panel_secure_cookie()
    except remote_access.SetupError as exc:
        assert "COOKIE_SECURE=true" in str(exc)
    else:
        raise AssertionError("Remote access proceeded with an insecure runtime cookie setting")


def test_rotate_replaces_token_and_verifies_new_connector(tmp_path, monkeypatch):
    actions = []
    api_calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "get_secret", lambda _prompt: "api-token")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "cloudflared" / "selfhosted-runner-kit")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "state.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    cloudflared_bin = tmp_path / "usr" / "bin" / "cloudflared"
    cloudflared_bin.parent.mkdir(parents=True)
    cloudflared_bin.write_text("test binary")
    monkeypatch.setattr(remote_access, "CLOUDFLARED_BIN", cloudflared_bin)
    monkeypatch.setattr(remote_access.os, "chown", lambda *_args: None)
    monkeypatch.setattr(remote_access.secrets, "token_bytes", lambda _length: b"x" * 32)
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(remote_access, "verify_public_access", lambda hostname: actions.append(("public-check", hostname)))

    def fake_run(command, **_kwargs):
        actions.append(("run", command))
        return subprocess.CompletedProcess(command, 0, "", "")

    def fake_api(token, method, path, payload=None):
        api_calls.append((token, method, path, payload))
        actions.append(("api", method, path))
        if method == "GET" and path.endswith("/token"):
            return "eyJ-new-tunnel-token"
        if method == "GET" and path.endswith("/tunnel-1"):
            return {"status": "healthy"}
        return {}

    monkeypatch.setattr(remote_access, "run", fake_run)
    monkeypatch.setattr(remote_access, "api_request", fake_api)
    remote_access.CONFIG_DIR.mkdir(parents=True)
    remote_access.TOKEN_FILE.write_text("eyJ-old-tunnel-token")
    remote_access.STATE_FILE.write_text(json.dumps({
        "managed_by": "selfhosted-runner-kit", "account_id": "account-1",
        "zone_id": "zone-1", "hostname": "runners.example.com", "tunnel_id": "tunnel-1", "tunnel_name": "runner",
    }))
    remote_access.SERVICE_FILE.parent.mkdir()
    remote_access.SERVICE_FILE.write_text("[Service]\n")

    remote_access.rotate()

    expected_secret = remote_access.base64.b64encode(b"x" * 32).decode("ascii")
    assert api_calls[0] == ("api-token", "PATCH", "/accounts/account-1/cfd_tunnel/tunnel-1", {"name": "runner", "tunnel_secret": expected_secret})
    assert api_calls[1][1:3] == ("GET", "/accounts/account-1/cfd_tunnel/tunnel-1/token")
    assert api_calls[2][1:] == ("DELETE", "/accounts/account-1/cfd_tunnel/tunnel-1/connections", None)
    assert api_calls[3][1:3] == ("GET", "/accounts/account-1/cfd_tunnel/tunnel-1")
    assert remote_access.TOKEN_FILE.read_text() == "eyJ-new-tunnel-token"
    patch_index = next(i for i, action in enumerate(actions) if action[:2] == ("api", "PATCH"))
    token_index = next(i for i, action in enumerate(actions) if action[0] == "api" and action[1] == "GET" and action[2].endswith("/token"))
    stop_index = next(i for i, action in enumerate(actions) if action[0] == "run" and action[1][:2] == ["systemctl", "stop"])
    cleanup_index = next(i for i, action in enumerate(actions) if action[0] == "api" and action[1] == "DELETE")
    start_index = next(i for i, action in enumerate(actions) if action[0] == "run" and action[1][:2] == ["systemctl", "start"])
    assert patch_index < token_index < stop_index < cleanup_index < start_index
    assert ("public-check", "runners.example.com") in actions


def test_rotate_keeps_existing_connector_when_new_token_cannot_be_retrieved(tmp_path, monkeypatch):
    actions = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "require_interactive", lambda: None)
    monkeypatch.setattr(remote_access, "get_secret", lambda _prompt: "api-token")
    monkeypatch.setattr(remote_access, "CONFIG_DIR", tmp_path / "cloudflared" / "selfhosted-runner-kit")
    monkeypatch.setattr(remote_access, "TOKEN_FILE", remote_access.CONFIG_DIR / "tunnel.token")
    monkeypatch.setattr(remote_access, "STATE_FILE", remote_access.CONFIG_DIR / "state.json")
    monkeypatch.setattr(remote_access, "SERVICE_FILE", tmp_path / "systemd" / "tunnel.service")
    cloudflared_bin = tmp_path / "usr" / "bin" / "cloudflared"
    cloudflared_bin.parent.mkdir(parents=True)
    cloudflared_bin.write_text("test binary")
    monkeypatch.setattr(remote_access, "CLOUDFLARED_BIN", cloudflared_bin)
    monkeypatch.setattr(remote_access.secrets, "token_bytes", lambda _length: b"x" * 32)
    monkeypatch.setattr(remote_access, "run", lambda command, **_kwargs: actions.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
    def failing_api(_token, method, path, _payload=None):
        if method == "GET" and path.endswith("/token"):
            raise remote_access.SetupError("token endpoint unavailable")
        return {}

    monkeypatch.setattr(remote_access, "api_request", failing_api)
    remote_access.CONFIG_DIR.mkdir(parents=True)
    remote_access.TOKEN_FILE.write_text("eyJ-old-tunnel-token")
    remote_access.STATE_FILE.write_text(json.dumps({
        "managed_by": "selfhosted-runner-kit", "account_id": "account-1",
        "zone_id": "zone-1", "hostname": "runners.example.com", "tunnel_id": "tunnel-1", "tunnel_name": "runner",
    }))
    remote_access.SERVICE_FILE.parent.mkdir()
    remote_access.SERVICE_FILE.write_text("[Service]\n")

    try:
        remote_access.rotate()
    except remote_access.SetupError as exc:
        assert "left running" in str(exc)
    else:
        raise AssertionError("Rotation succeeded without retrieving a new token")
    assert remote_access.TOKEN_FILE.read_text() == "eyJ-old-tunnel-token"
    assert not any(command[:2] == ["systemctl", "stop"] for command in actions)
    assert not any(command[:2] == ["systemctl", "start"] for command in actions)



def test_remote_access_commands_use_python_entrypoint_and_shell_wrapper():
    """Guard every shipped command and recovery instruction against interpreter mismatches."""
    installer = (ROOT / "scripts" / "install.sh").read_text()
    wrapper = (ROOT / "scripts" / "remote-access.sh").read_text()
    docs = (ROOT / "docs" / "REMOTE_ACCESS.md").read_text()
    uninstaller = (ROOT / "scripts" / "uninstall.sh").read_text()
    updater = (ROOT / "scripts" / "updater.py").read_text()

    # Public install and recovery commands must use the shell wrapper. The
    # wrapper translates its install alias to the Python CLI's "setup" action.
    assert 'bash "$DIR/scripts/remote-access.sh" install' in installer
    assert "sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh install" in docs
    assert 'sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh remove' in uninstaller
    assert 'install|setup) cmd_install ;;' in wrapper
    assert 'python3 "$DIR/scripts/remote_access.py" setup' in wrapper
    assert 'python3 "$DIR/scripts/remote_access.py" rotate' in wrapper
    assert 'python3 "$DIR/scripts/remote_access.py" remove' in wrapper
    assert 'MANAGED_PATHS = ("app", "scripts", "systemd", "docs' in updater

    # Scan all shipped text/configuration files, not only the primary README
    # path: this includes scripts, updater/recovery output, docs, systemd and CI.
    text_suffixes = {".py", ".sh", ".md", ".yml", ".yaml", ".toml", ".service", ".timer", ".path", ".txt"}
    shipped_text = (
        path for path in ROOT.rglob("*")
        if path.is_file()
        and (path.suffix in text_suffixes or path.name == "README")
        and not any(part in {".git", ".venv", "__pycache__"} for part in path.parts)
    )
    invalid_invocation = re.compile(r"\bbash\s+(?:\S*/)?remote_access\.py\b")
    for path in shipped_text:
        content = path.read_text(encoding="utf-8")
        assert not invalid_invocation.search(content), f"Python module invoked through Bash in {path.relative_to(ROOT)}"

    # Every shell-wrapper delegation must explicitly select the Python 3 CLI.
    delegated = [
        line.strip()
        for line in wrapper.splitlines()
        if "remote_access.py" in line
    ]
    assert len(delegated) == 3
    assert all(re.match(r"python3\s+", line) for line in delegated)



def test_remote_access_python_entrypoint_is_safe_when_invoked_by_bash():
    """Legacy Bash invocations must re-exec Python instead of parsing Python as shell."""
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "remote_access.py"), "--help"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "Usage: remote_access.py [py] install|setup|rotate|remove" in result.stdout
    assert "command not found" not in result.stderr
    assert "syntax error" not in result.stderr


def test_remote_access_cli_normalizes_legacy_install_aliases(monkeypatch):
    calls = []
    monkeypatch.setattr(remote_access.os, "geteuid", lambda: 0)
    monkeypatch.setattr(remote_access, "LOCK_FILE", Path("/tmp/runner-kit-test-remote-access.lock"))
    monkeypatch.setattr(remote_access.fcntl, "flock", lambda *_args: None)
    monkeypatch.setattr(remote_access.os, "open", lambda *_args, **_kwargs: 123)
    monkeypatch.setattr(remote_access.os, "close", lambda *_args: None)
    monkeypatch.setattr(remote_access, "provision", lambda: calls.append("setup"))
    monkeypatch.setattr(remote_access.sys, "argv", ["remote_access.py", "install"])
    assert remote_access.main() == 0
    monkeypatch.setattr(remote_access.sys, "argv", ["remote_access.py", "py", "install"])
    assert remote_access.main() == 0
    assert calls == ["setup", "setup"]
