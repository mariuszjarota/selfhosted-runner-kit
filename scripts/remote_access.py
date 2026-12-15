#!/bin/sh
""":"
exec python3 "$0" "$@"
":"""
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Provision and remove the Runner Kit Cloudflare Tunnel integration."""
from __future__ import annotations

import fcntl
import base64
import getpass
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

API = "https://api.cloudflare.com/client/v4"
CONFIG_DIR = Path("/etc/cloudflared/selfhosted-runner-kit")
TOKEN_FILE = CONFIG_DIR / "tunnel.token"
STATE_FILE = CONFIG_DIR / "state.json"
LEGACY_TOKEN_FILE = Path("/etc/cloudflared/tunnel.token")
SERVICE_FILE = Path("/etc/systemd/system/selfhosted-runner-kit-tunnel.service")
CLOUDFLARED_BIN = Path("/usr/bin/cloudflared")
SERVICE = "selfhosted-runner-kit-tunnel"
LOCK_FILE = Path("/run/lock/selfhosted-runner-kit-remote-access.lock")
ORIGIN = "http://127.0.0.1:8080"
PANEL_DIR = Path("/opt/selfhosted-runner-kit")
PANEL_STARTUP_TIMEOUT = 180
PANEL_POLL_INTERVAL = 3
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class SetupError(RuntimeError):
    """An actionable, secret-safe setup failure."""


def require_interactive() -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SetupError("This operation requires an interactive terminal so Cloudflare credentials are never echoed.")


def get_secret(prompt: str) -> str:
    require_interactive()
    return getpass.getpass(prompt)


def validate_inputs(zone: str, hostname: str, email: str) -> tuple[str, str, str]:
    zone = zone.strip().lower().rstrip(".")
    hostname = hostname.strip().lower().rstrip(".")
    email = email.strip().lower()
    try:
        zone = zone.encode("idna").decode("ascii")
        hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise SetupError("The domain name is not valid IDNA.") from exc
    if not HOSTNAME_RE.fullmatch(zone) or not HOSTNAME_RE.fullmatch(hostname):
        raise SetupError("Enter a valid DNS zone and fully qualified hostname.")
    if hostname != zone and not hostname.endswith("." + zone):
        raise SetupError("The hostname must belong to the selected Cloudflare zone.")
    if not EMAIL_RE.fullmatch(email):
        raise SetupError("Enter a valid administrator email address.")
    return zone, hostname, email


def build_tunnel_config(hostname: str) -> dict:
    return {"config": {"ingress": [
        {"hostname": hostname, "service": ORIGIN},
        {"service": "http_status:404"},
    ]}}


def build_access_app_payload(hostname: str, email: str, tunnel_id: str | None = None) -> dict:
    suffix = " - " + tunnel_id[:8] if tunnel_id else ""
    return {
        "name": "Self-hosted Runner Kit - " + hostname + suffix,
        "domain": hostname,
        "type": "self_hosted",
        "session_duration": "12h",
        "mfa_config": {
            "mfa_disabled": False,
            "session_duration": "1h",
            "allowed_authenticators": ["totp", "security_key"],
        },
        "policies": [{
            "name": "Runner Kit administrators - " + hostname + suffix,
            "decision": "allow",
            "include": [{"email": {"email": email}}],
            "exclude": [],
            "require": [],
        }],
    }


def atomic_secret(path: Path, value: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".runner-kit-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chown(path, 0, 0)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def save_state(account_id: str, zone_id: str, hostname: str, created: dict[str, str]) -> None:
    state = {
        "managed_by": "selfhosted-runner-kit",
        "account_id": account_id,
        "zone_id": zone_id,
        "hostname": hostname,
        **created,
    }
    atomic_secret(STATE_FILE, json.dumps(state, sort_keys=True))


def delete_cloudflare_resource(token: str, path: str) -> None:
    try:
        api_request(token, "DELETE", path)
    except SetupError as exc:
        if "HTTP 404" not in str(exc) and "not found" not in str(exc).lower():
            raise


def recover_created_result(token: str, path: str, matcher, resource: str, original_error: SetupError) -> dict:
    for attempt in range(5):
        try:
            results = api_request(token, "GET", path)
        except SetupError:
            results = []
        matches = [item for item in results if isinstance(item, dict) and matcher(item)] if isinstance(results, list) else []
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise SetupError(f"Multiple {resource} resources matched an uncertain create response; refusing to choose one.") from original_error
        if attempt < 4:
            time.sleep(1)
    raise original_error


def api_request(token: str, method: str, path: str, payload: dict | None = None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        API + path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "selfhosted-runner-kit/remote-access",
        },
    )
    retry_safe = method.upper() in {"GET", "HEAD", "PUT", "PATCH", "DELETE"}
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            retryable = retry_safe and (exc.code == 429 or 500 <= exc.code <= 599)
            if retryable and attempt < 2:
                time.sleep(2**attempt)
                continue
            try:
                detail = json.loads(exc.read().decode("utf-8"))
                messages = "; ".join(str(item.get("message", "")) for item in detail.get("errors", []))
            except (ValueError, AttributeError):
                messages = ""
            raise SetupError(f"Cloudflare API returned HTTP {exc.code}" + (f": {messages}" if messages else ".")) from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if retry_safe and attempt < 2:
                time.sleep(2**attempt)
                continue
            raise SetupError(f"Cloudflare API request failed ({type(exc).__name__}). Check DNS and outbound HTTPS.") from None
    if not isinstance(result, dict) or not result.get("success"):
        messages = "; ".join(str(item.get("message", "")) for item in result.get("errors", [])) if isinstance(result, dict) else ""
        raise SetupError("Cloudflare rejected the request or returned an incomplete response" + (f": {messages}" if messages else "."))
    return result.get("result")


def run(command: list[str], *, check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise SetupError(f"Command failed: {command[0]} (exit {result.returncode}). " + (detail[-1] if detail else ""))
    return result


def write_service() -> None:
    if not CLOUDFLARED_BIN.is_file():
        raise SetupError("cloudflared is not installed at /usr/bin/cloudflared. Install it from Cloudflare's signed APT repository first.")
    cloudflared = str(CLOUDFLARED_BIN)
    content = f"""[Unit]
Description=Self-hosted Runner Kit Cloudflare Tunnel
Wants=network-online.target docker.service
After=network-online.target docker.service

[Service]
Type=simple
User=root
Group=root
UMask=0077
ExecStartPre=/usr/bin/test -s {TOKEN_FILE}
ExecStart={cloudflared} tunnel --no-autoupdate run --token-file {TOKEN_FILE}
Restart=on-failure
RestartSec=5s
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths={CONFIG_DIR}

[Install]
WantedBy=multi-user.target
"""
    SERVICE_FILE.write_text(content, encoding="utf-8")
    os.chown(SERVICE_FILE, 0, 0)
    os.chmod(SERVICE_FILE, 0o644)
    run(["systemctl", "daemon-reload"])


def set_panel_cookie_secure(enabled: bool) -> bool:
    env_file = PANEL_DIR / ".env"
    if not env_file.is_file():
        print("WARNING: panel .env was not found; COOKIE_SECURE was not changed.", file=sys.stderr)
        return False
    lines = env_file.read_text(encoding="utf-8").splitlines()
    value = "true" if enabled else "false"
    updated = []
    found = False
    for line in lines:
        if line.startswith("COOKIE_SECURE="):
            if not found:
                updated.append(f"COOKIE_SECURE={value}")
                found = True
        else:
            updated.append(line)
    if not found:
        updated.append(f"COOKIE_SECURE={value}")
    fd, temp_name = tempfile.mkstemp(prefix=".runner-kit-env-", dir=PANEL_DIR)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(updated) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, env_file)
        os.chown(env_file, 0, 0)
        os.chmod(env_file, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    result = run(["docker", "compose", "up", "-d", "--force-recreate", "panel"], check=False, cwd=PANEL_DIR)
    if result.returncode:
        print("WARNING: COOKIE_SECURE was updated, but the panel did not restart. Run docker compose up -d --force-recreate panel in /opt/selfhosted-runner-kit.", file=sys.stderr)
        return False
    return True


def verify_panel_secure_cookie() -> None:
    result = run([
        "docker", "compose", "exec", "-T", "panel", "python3", "-c",
        "import os,sys; sys.exit(0 if os.getenv('COOKIE_SECURE', '').lower() == 'true' else 1)",
    ], check=False, cwd=PANEL_DIR)
    if result.returncode:
        raise SetupError("The running panel container is not using COOKIE_SECURE=true; refusing to publish remote access.")


def restore_panel_env(original_content: str) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=".runner-kit-env-rollback-", dir=PANEL_DIR)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(original_content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, PANEL_DIR / ".env")
        os.chown(PANEL_DIR / ".env", 0, 0)
        os.chmod(PANEL_DIR / ".env", 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    result = run(["docker", "compose", "up", "-d", "--force-recreate", "panel"], check=False, cwd=PANEL_DIR)
    if result.returncode:
        print("WARNING: Previous .env was restored, but the panel did not restart. Restart it manually.", file=sys.stderr)


def redact_diagnostic_text(value: str) -> str:
    """Remove common credential formats before showing container logs to an operator."""
    value = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*", r"\1[REDACTED]", value)
    value = re.sub(
        r"(?i)\b(api[_-]?token|access[_-]?token|tunnel[_-]?token|password|secret|authorization)\b(\s*[:=]\s*)[^\s,;]+",
        r"\1\2[REDACTED]",
        value,
    )
    value = re.sub(r"\beyJ[A-Za-z0-9_-]{12,}(?:\.[A-Za-z0-9_-]+){0,2}\b", "[REDACTED_TOKEN]", value)
    value = re.sub(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "[REDACTED_TOKEN]", value)
    return value


def panel_startup_diagnostics() -> str:
    """Collect bounded, credential-redacted diagnostics without exposing container env."""
    sections = []
    commands = [
        ("Compose service state", ["docker", "compose", "ps", "--all", "--format", "json", "panel"]),
        ("Panel container logs (last 80 lines)", ["docker", "compose", "logs", "--no-color", "--tail=80", "panel"]),
    ]
    for label, command in commands:
        result = run(command, check=False, cwd=PANEL_DIR)
        output = (result.stdout or "").strip()
        error_output = (result.stderr or "").strip()
        details = output or error_output or f"Command exited with status {result.returncode} and returned no output."
        details = redact_diagnostic_text(details)
        sections.append(f"{label}:\n{details[-12000:]}")
    return "\n".join(sections)


def ensure_panel_ready(timeout_seconds: int | None = None) -> None:
    """Start the panel if needed and wait for its real HTTP health endpoint."""
    if timeout_seconds is None:
        timeout_seconds = PANEL_STARTUP_TIMEOUT
    started = run(["docker", "compose", "up", "-d", "panel"], check=False, cwd=PANEL_DIR)
    if started.returncode:
        details = redact_diagnostic_text((started.stderr or started.stdout or "").strip())
        diagnostics = panel_startup_diagnostics()
        raise SetupError(
            "Could not start the management panel with Docker Compose. "
            + (f"Compose reported: {details[-2000:]}. " if details else "")
            + f"\n{diagnostics}"
        )

    deadline = time.monotonic() + timeout_seconds
    last_error = "The health endpoint did not return HTTP 200."
    while True:
        response = run(
            [
                "curl", "--fail-with-body", "--silent", "--show-error",
                "--connect-timeout", "2", "--max-time", "5",
                f"{ORIGIN}/healthz",
            ],
            check=False,
        )
        if response.returncode == 0:
            return
        last_error = redact_diagnostic_text((response.stdout or response.stderr or "").strip()) or last_error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(PANEL_POLL_INTERVAL, remaining))

    diagnostics = panel_startup_diagnostics()
    raise SetupError(
        f"The local panel did not become healthy at 127.0.0.1:8080 within {timeout_seconds} seconds. "
        f"Last readiness error: {last_error[-1000:]}\n{diagnostics}"
    )


def verify_public_access(hostname: str) -> None:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    request = urllib.request.Request(f"https://{hostname}/", headers={"User-Agent": "Runner-Kit-Access-Check/1.0"})
    try:
        response = opener.open(request, timeout=15)
        status, headers = response.status, response.headers
    except urllib.error.HTTPError as exc:
        status, headers = exc.code, exc.headers
    except (urllib.error.URLError, TimeoutError, ssl.SSLError) as exc:
        raise SetupError(f"Public HTTPS verification failed ({type(exc).__name__}).") from None
    location = headers.get("Location", "")
    if status != 302 or "/cdn-cgi/access/login/" not in location:
        raise SetupError(
            "The hostname did not return the expected Cloudflare Access login redirect "
            f"(HTTP {status}). The tunnel may still be propagating or Access is not enforcing the policy."
        )


def provision() -> None:
    if os.geteuid() != 0:
        raise SetupError("Run with sudo: sudo bash scripts/remote-access.sh install")
    require_interactive()
    if STATE_FILE.exists() or SERVICE_FILE.exists() or TOKEN_FILE.exists() or LEGACY_TOKEN_FILE.exists():
        raise SetupError("A Runner Kit tunnel or unmanaged tunnel credential is already present. Use status or remove before provisioning again.")
    env_file = PANEL_DIR / ".env"
    if not env_file.is_file():
        raise SetupError("The panel must be installed at /opt/selfhosted-runner-kit first.")
    original_env = env_file.read_text(encoding="utf-8")
    cookie_changed = not re.search(r"(?m)^COOKIE_SECURE=true\s*$", original_env)
    if cookie_changed and not set_panel_cookie_secure(True):
        try:
            restore_panel_env(original_env)
        except Exception as exc:
            print(f"WARNING: Could not restore the previous panel environment: {exc}", file=sys.stderr)
        raise SetupError("Could not enable secure session cookies and recreate the panel. Remote access was not provisioned.")

    try:
        ensure_panel_ready()
        verify_panel_secure_cookie()
        print("Cloudflare setup provisions the tunnel, hostname route, DNS record and Access policy automatically.")
        print("Create a scoped API token with: Account: Cloudflare Tunnel Edit; Access: Apps and Policies Edit; Access: Organizations, Identity Providers, and Groups Read; Zone: DNS Edit and Zone Read.")
        zone, hostname, email = validate_inputs(
            input("Cloudflare zone (for example example.com): "),
            input("Public hostname (for example runners.example.com): "),
            input("Administrator email allowed by Cloudflare Access: "),
        )
        token = get_secret("Cloudflare API token (input hidden): ").strip()
        if not token or any(character.isspace() for character in token):
            raise SetupError("Cloudflare API token is empty or contains whitespace.")
    except (Exception, KeyboardInterrupt):
        if cookie_changed:
            try:
                restore_panel_env(original_env)
            except Exception as exc:
                print(f"WARNING: Could not restore the previous panel environment: {exc}", file=sys.stderr)
        raise

    created: dict[str, str] = {}
    try:
        zones = api_request(token, "GET", "/zones?" + urllib.parse.urlencode({"name": zone, "status": "active", "per_page": 50}))
        if not isinstance(zones, list):
            raise SetupError("Cloudflare returned an incomplete zone-list response.")
        matching = [item for item in zones if isinstance(item, dict) and item.get("name", "").lower() == zone]
        if len(matching) != 1:
            raise SetupError("The token cannot find exactly one active Cloudflare zone. Check Zone Read permission and zone ownership.")
        zone_info = matching[0]
        account_id, zone_id = zone_info.get("account", {}).get("id"), zone_info.get("id")
        if not account_id or not zone_id:
            raise SetupError("Cloudflare did not return the account and zone identifiers.")
        identity_providers = api_request(token, "GET", f"/accounts/{account_id}/access/identity_providers?per_page=100")
        if not isinstance(identity_providers, list):
            raise SetupError("Cloudflare returned an incomplete identity-provider response.")
        if not identity_providers:
            raise SetupError("Configure at least one Cloudflare Access identity provider (for example One-time PIN) before enabling remote access.")

        existing_dns = api_request(token, "GET", f"/zones/{zone_id}/dns_records?" + urllib.parse.urlencode({"name": hostname, "per_page": 100}))
        if not isinstance(existing_dns, list):
            raise SetupError("Cloudflare returned an incomplete DNS lookup response; refusing to publish a record.")
        if existing_dns:
            raise SetupError("A DNS record already exists for this hostname. Choose another hostname; existing records are never overwritten.")
        existing_apps = api_request(token, "GET", f"/accounts/{account_id}/access/apps?" + urllib.parse.urlencode({"domain": hostname, "exact": "true", "per_page": 100}))
        if not isinstance(existing_apps, list):
            raise SetupError("Cloudflare returned an incomplete Access-application lookup response.")
        if any(isinstance(app, dict) and app.get("domain", "").lower() == hostname for app in existing_apps):
            raise SetupError("A Cloudflare Access application already protects this hostname. Choose another hostname or remove the existing app first.")

        tunnel_name = "runner-kit-" + uuid.uuid4().hex[:10]
        tunnel_list_path = f"/accounts/{account_id}/cfd_tunnel?" + urllib.parse.urlencode({"name": tunnel_name, "is_deleted": "false", "per_page": 100})
        try:
            tunnel = api_request(token, "POST", f"/accounts/{account_id}/cfd_tunnel", {"name": tunnel_name, "config_src": "cloudflare"})
        except SetupError as create_error:
            tunnel = recover_created_result(token, tunnel_list_path, lambda item: item.get("name") == tunnel_name, "tunnel", create_error)
        if not isinstance(tunnel, dict) or not tunnel.get("id"):
            tunnel = recover_created_result(token, tunnel_list_path, lambda item: item.get("name") == tunnel_name, "tunnel", SetupError("Cloudflare did not return a tunnel identifier."))
        created["tunnel_id"] = tunnel["id"]
        tunnel_id = tunnel["id"]
        save_state(account_id, zone_id, hostname, created)
        api_request(token, "PUT", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations", build_tunnel_config(hostname))
        # Create Access before publishing DNS so a partially completed setup can
        # never expose the panel without its identity policy.
        app_payload = build_access_app_payload(hostname, email, tunnel_id)
        app_list_path = f"/accounts/{account_id}/access/apps?" + urllib.parse.urlencode({"domain": hostname, "exact": "true", "per_page": 100})
        try:
            access = api_request(token, "POST", f"/accounts/{account_id}/access/apps", app_payload)
        except SetupError as create_error:
            access = recover_created_result(
                token, app_list_path,
                lambda item: item.get("domain", "").lower() == hostname and item.get("name") == app_payload["name"],
                "Access application", create_error,
            )
        if not isinstance(access, dict) or not access.get("id"):
            access = recover_created_result(
                token, app_list_path,
                lambda item: item.get("domain", "").lower() == hostname and item.get("name") == app_payload["name"],
                "Access application", SetupError("Cloudflare did not return the Access application identifier."),
            )
        created["access_app_id"] = access["id"]
        save_state(account_id, zone_id, hostname, created)
        dns_content = f"{tunnel_id}.cfargotunnel.com"
        dns_list_path = f"/zones/{zone_id}/dns_records?" + urllib.parse.urlencode({
            "name": hostname, "type": "CNAME", "content": dns_content, "per_page": 100
        })
        try:
            dns = api_request(token, "POST", f"/zones/{zone_id}/dns_records", {
                "type": "CNAME", "name": hostname, "content": dns_content, "proxied": True, "ttl": 1
            })
        except SetupError as create_error:
            dns = recover_created_result(
                token, dns_list_path,
                lambda item: item.get("name", "").lower() == hostname and item.get("type") == "CNAME" and item.get("content") == dns_content,
                "DNS record", create_error,
            )
        if not isinstance(dns, dict) or not dns.get("id"):
            dns = recover_created_result(
                token, dns_list_path,
                lambda item: item.get("name", "").lower() == hostname and item.get("type") == "CNAME" and item.get("content") == dns_content,
                "DNS record", SetupError("Cloudflare did not return the DNS record identifier."),
            )
        created["dns_record_id"] = dns["id"]
        save_state(account_id, zone_id, hostname, created)
        tunnel_token = api_request(token, "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token")
        if not isinstance(tunnel_token, str) or not tunnel_token.startswith("eyJ") or any(character.isspace() for character in tunnel_token):
            raise SetupError("Cloudflare returned an invalid tunnel token.")

        CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(CONFIG_DIR, 0, 0)
        os.chmod(CONFIG_DIR, 0o700)
        atomic_secret(TOKEN_FILE, tunnel_token)
        state = {
            "managed_by": "selfhosted-runner-kit",
            "account_id": account_id,
            "zone_id": zone_id,
            "hostname": hostname,
            "tunnel_id": tunnel_id,
            "dns_record_id": created["dns_record_id"],
            "access_app_id": created["access_app_id"],
        }
        atomic_secret(STATE_FILE, json.dumps(state, sort_keys=True))
        write_service()
        run(["systemctl", "enable", "--now", SERVICE])

        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            tunnel_status = api_request(token, "GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}")
            if not isinstance(tunnel_status, dict):
                raise SetupError("Cloudflare returned an incomplete tunnel-health response.")
            if tunnel_status.get("status") == "healthy":
                break
            time.sleep(5)
        else:
            raise SetupError("The tunnel connector did not become healthy within 120 seconds.")

        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                verify_public_access(hostname)
                break
            except SetupError:
                time.sleep(5)
        else:
            raise SetupError("Tunnel is connected, but public HTTPS/Cloudflare Access verification did not pass within 120 seconds.")
        print(f"Remote access provisioned: https://{hostname}")
        print("Verified: healthy tunnel and unauthenticated requests are redirected to Cloudflare Access.")
        print("Sign in with the configured administrator identity, then use the Runner Kit password and enable panel TOTP.")
        print("The Cloudflare API token was used only in memory and was not stored on this server.")
    except (Exception, KeyboardInterrupt):
        # Roll back only resources created during this invocation. Delete DNS first
        # so a failed DNS deletion never leaves an unprotected public hostname.
        try:
            run(["systemctl", "disable", "--now", SERVICE], check=False)
        except Exception:
            pass
        cleanup_error = None
        try:
            if "dns_record_id" in created:
                delete_cloudflare_resource(token, f"/zones/{zone_id}/dns_records/{created['dns_record_id']}")
            if "access_app_id" in created:
                delete_cloudflare_resource(token, f"/accounts/{account_id}/access/apps/{created['access_app_id']}")
            if "tunnel_id" in created:
                delete_cloudflare_resource(token, f"/accounts/{account_id}/cfd_tunnel/{created['tunnel_id']}/connections")
                delete_cloudflare_resource(token, f"/accounts/{account_id}/cfd_tunnel/{created['tunnel_id']}")
        except Exception as exc:
            cleanup_error = exc
        if cleanup_error:
            try:
                save_state(account_id, zone_id, hostname, created)
            except Exception:
                pass
            print(
                "WARNING: Cloudflare rollback was incomplete. The root-only state file was retained when possible; "
                "retry with sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh remove. "
                f"Cleanup error: {cleanup_error}",
                file=sys.stderr,
            )
        else:
            TOKEN_FILE.unlink(missing_ok=True)
            STATE_FILE.unlink(missing_ok=True)
            SERVICE_FILE.unlink(missing_ok=True)
            run(["systemctl", "daemon-reload"], check=False)
        if cookie_changed:
            try:
                restore_panel_env(original_env)
            except Exception as exc:
                print(f"WARNING: Could not restore the previous panel environment: {exc}", file=sys.stderr)
        raise
    finally:
        token = ""
        tunnel_token = "" if "tunnel_token" in locals() else ""


def rotate() -> None:
    if os.geteuid() != 0:
        raise SetupError("Run with sudo.")
    require_interactive()
    if not STATE_FILE.is_file() or not TOKEN_FILE.is_file() or not SERVICE_FILE.is_file() or not CLOUDFLARED_BIN.is_file():
        raise SetupError("A complete managed tunnel installation with the package-managed cloudflared binary is required before token rotation.")
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if state.get("managed_by") != "selfhosted-runner-kit" or not state.get("tunnel_id") or not state.get("account_id") or not state.get("hostname"):
        raise SetupError("The saved tunnel state is incomplete or unrecognized; refusing token rotation.")
    token = get_secret("Cloudflare API token with Cloudflare Tunnel Edit permission (input hidden): ").strip()
    if not token or any(character.isspace() for character in token):
        raise SetupError("Cloudflare API token is empty or contains whitespace.")

    old_token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not old_token:
        raise SetupError("The current tunnel token file is empty; refusing to rotate an unverified credential.")
    tunnel_path = f"/accounts/{state['account_id']}/cfd_tunnel/{state['tunnel_id']}"
    tunnel_name = state.get("tunnel_name")
    if not isinstance(tunnel_name, str) or not tunnel_name:
        tunnel_info = api_request(token, "GET", tunnel_path)
        tunnel_name = tunnel_info.get("name") if isinstance(tunnel_info, dict) else None
    if not isinstance(tunnel_name, str) or not tunnel_name:
        raise SetupError("Cloudflare did not return the existing tunnel name; refusing to rotate it.")
    new_secret = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    token_installed = False
    try:
        # Keep the existing connector serving traffic while Cloudflare rotates
        # the secret and returns the replacement token.
        patch_result = api_request(token, "PATCH", tunnel_path, {"name": tunnel_name, "tunnel_secret": new_secret})
        candidate = patch_result.get("token") if isinstance(patch_result, dict) else None
        new_token = candidate if isinstance(candidate, str) else ""
        for attempt in range(5):
            if new_token.startswith("eyJ") and not any(character.isspace() for character in new_token) and new_token != old_token:
                break
            candidate = api_request(token, "GET", tunnel_path + "/token")
            new_token = candidate if isinstance(candidate, str) else ""
            if attempt < 4 and (not new_token.startswith("eyJ") or new_token == old_token):
                time.sleep(1)
        if not new_token.startswith("eyJ") or any(character.isspace() for character in new_token) or new_token == old_token:
            raise SetupError("Cloudflare did not return a changed tunnel token after rotation.")
        atomic_secret(TOKEN_FILE, new_token)
        token_installed = True

        # Stop the old process only after the new credential is safely stored.
        stopped = run(["systemctl", "stop", SERVICE], check=False)
        if stopped.returncode:
            raise SetupError("The new token was saved, but the old connector could not be stopped.")
        delete_cloudflare_resource(token, tunnel_path + "/connections")
    except KeyboardInterrupt:
        if token_installed:
            run(["systemctl", "stop", SERVICE], check=False)
        token = ""
        raise
    except Exception as exc:
        if token_installed:
            stop_retry = run(["systemctl", "stop", SERVICE], check=False)
            detail = (
                "The new token is installed and the connector was left stopped."
                if stop_retry.returncode == 0
                else "The new token is installed, but systemd could not confirm the old connector stopped; inspect and stop the service before continuing."
            )
        else:
            detail = "The existing connector was left running; its current connection may continue, but it cannot reconnect with a revoked token."
        token = ""
        raise SetupError(
            f"Tunnel token rotation did not complete. {detail} Rerun rotate with a valid Cloudflare Tunnel Edit API token. Details: {exc}"
        ) from None

    run(["systemctl", "start", SERVICE])
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = api_request(token, "GET", tunnel_path)
        if not isinstance(status, dict):
            raise SetupError("Cloudflare returned an incomplete tunnel-health response after rotation.")
        if status.get("status") == "healthy":
            break
        time.sleep(5)
    else:
        raise SetupError("The new tunnel token was saved, but the connector did not become healthy. Use status/logs and retry start.")
    verify_panel_secure_cookie()
    verify_public_access(state["hostname"])
    token = ""
    old_token = ""
    new_token = ""
    new_secret = ""
    print("Cloudflare Tunnel token rotated, old connections disconnected, and the new connector verified healthy.")
    print("The new token is stored in the root-only credential file; no token value was printed.")

def remove() -> None:
    if os.geteuid() != 0:
        raise SetupError("Run with sudo.")
    if not STATE_FILE.exists():
        if SERVICE_FILE.exists() or TOKEN_FILE.exists() or LEGACY_TOKEN_FILE.exists():
            keep_secure_cookie = sys.stdin.isatty() and sys.stdout.isatty() and input("Keep COOKIE_SECURE=true for another HTTPS reverse proxy? [y/N] ").strip().lower() in {"y", "yes"}
            run(["systemctl", "disable", "--now", SERVICE], check=False)
            SERVICE_FILE.unlink(missing_ok=True)
            TOKEN_FILE.unlink(missing_ok=True)
            LEGACY_TOKEN_FILE.unlink(missing_ok=True)
            try:
                CONFIG_DIR.rmdir()
            except OSError:
                pass
            run(["systemctl", "daemon-reload"])
            if not keep_secure_cookie:
                set_panel_cookie_secure(False)
            print("Legacy local tunnel connector removed. This older installation did not save Cloudflare resource IDs; delete its tunnel, hostname route, DNS record and Access app in Cloudflare before reusing that hostname.")
            return
        raise SetupError("No managed Cloudflare Tunnel state was found.")
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if state.get("managed_by") != "selfhosted-runner-kit":
        raise SetupError("The saved state is not recognized as a Runner Kit managed tunnel; refusing cleanup.")
    token = get_secret("Cloudflare API token with Tunnel, Access Apps/Policies and DNS edit permissions (input hidden): ").strip()
    if not token or any(character.isspace() for character in token):
        raise SetupError("Cloudflare API token is empty or contains whitespace.")
    keep_secure_cookie = input("Keep COOKIE_SECURE=true for another HTTPS reverse proxy? [y/N] ").strip().lower() in {"y", "yes"}
    # Remove the DNS route before the Access application. If DNS deletion fails,
    # keep the Access policy in place so the public hostname is never left unprotected.
    if state.get("dns_record_id"):
        delete_cloudflare_resource(token, f"/zones/{state['zone_id']}/dns_records/{state['dns_record_id']}")
    if state.get("access_app_id"):
        delete_cloudflare_resource(token, f"/accounts/{state['account_id']}/access/apps/{state['access_app_id']}")

    # A tunnel cannot be deleted while it has active connections.
    if SERVICE_FILE.exists():
        stopped = run(["systemctl", "stop", SERVICE], check=False)
        if stopped.returncode:
            token = ""
            raise SetupError("Could not stop the local tunnel service; DNS and Access were removed, but tunnel state/credentials were retained for retry.")
    if state.get("tunnel_id"):
        delete_cloudflare_resource(token, f"/accounts/{state['account_id']}/cfd_tunnel/{state['tunnel_id']}/connections")
        delete_cloudflare_resource(token, f"/accounts/{state['account_id']}/cfd_tunnel/{state['tunnel_id']}")
    token = ""
    run(["systemctl", "disable", "--now", SERVICE], check=False)
    SERVICE_FILE.unlink(missing_ok=True)
    TOKEN_FILE.unlink(missing_ok=True)
    STATE_FILE.unlink(missing_ok=True)
    try:
        CONFIG_DIR.rmdir()
    except OSError:
        pass
    run(["systemctl", "daemon-reload"])
    if not keep_secure_cookie:
        set_panel_cookie_secure(False)
    print("Cloudflare Access application, DNS record, tunnel, local service and local credentials removed.")


def main() -> int:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print("Usage: remote_access.py [py] install|setup|rotate|remove")
        return 0
    if args == ["install"] or args == ["py", "install"]:
        args = ["setup"]
    if len(args) != 1 or args[0] not in {"setup", "rotate", "remove"}:
        print("Usage: remote_access.py [py] install|setup|rotate|remove", file=sys.stderr)
        return 2
    command = args[0]
    if os.geteuid() != 0:
        print("[remote-access] ERROR: Run with sudo.", file=sys.stderr)
        return 1
    try:
        LOCK_FILE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        lock_fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SetupError("Another remote-access setup or removal operation is already running.") from None
            {"setup": provision, "rotate": rotate, "remove": remove}[command]()
        finally:
            os.close(lock_fd)
    except KeyboardInterrupt:
        print("[remote-access] Interrupted. Setup attempts roll back created resources where possible; rerun rotate after an interrupted token rotation to reconcile the connector.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[remote-access] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
