#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail

readonly CONFIG_DIR="/etc/cloudflared"
readonly CREDENTIAL_FILE="${CONFIG_DIR}/tunnel.token"
readonly SERVICE_FILE="/etc/systemd/system/selfhosted-runner-kit-tunnel.service"
readonly SERVICE_NAME="selfhosted-runner-kit-tunnel"
readonly ORIGIN="http://127.0.0.1:8080"

log() { printf '[remote-access] %s\n' "$*"; }
die() { printf '[remote-access] ERROR: %s\n' "$*" >&2; exit 1; }
require_root() { [[ $EUID -eq 0 ]] || die "Run this command with sudo."; }
usage() {
  cat <<'EOF'
Usage: sudo bash scripts/remote-access.sh <command>

Commands:
  install   Configure an opt-in Cloudflare Tunnel using a tunnel token
  status    Show tunnel service status (never displays credentials)
  start     Start the tunnel service
  stop      Stop the tunnel service
  restart   Restart the tunnel service
  logs      Show recent tunnel logs
  rotate    Replace the tunnel token securely
  remove    Disable and remove tunnel configuration (keeps application data)
EOF
}

install_cloudflared() {
  if [[ -x /usr/bin/cloudflared ]]; then
    /usr/bin/cloudflared --version
    return
  fi
  . /etc/os-release
  [[ "${ID:-}" == debian || "${ID:-}" == ubuntu ]] || die "Debian/Ubuntu only."
  install -d -m 0755 /usr/share/keyrings
  local key_tmp
  key_tmp="$(mktemp /usr/share/keyrings/cloudflare-main.gpg.XXXXXX)"
  if ! curl --fail --silent --show-error --location https://pkg.cloudflare.com/cloudflare-main.gpg -o "$key_tmp"; then
    rm -f "$key_tmp"
    die "Could not download Cloudflare APT signing key."
  fi
  install -o root -g root -m 0644 "$key_tmp" /usr/share/keyrings/cloudflare-main.gpg
  rm -f "$key_tmp"
  printf '%s\n' "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    >/etc/apt/sources.list.d/cloudflared.list
  apt-get update
  apt-get install -y cloudflared
  [[ -x /usr/bin/cloudflared ]] || die "cloudflared package installation did not provide /usr/bin/cloudflared."
  /usr/bin/cloudflared --version
}

read_token() {
  local token confirm
  printf '%s' "Paste the Cloudflare Tunnel token (input hidden): "
  IFS= read -r -s token
  printf '\n'
  [[ -n "$token" && "$token" != *[$'\r\n ']* ]] || die "Token is empty or contains whitespace."
  if [[ "${1:-}" == rotate ]]; then
    printf '%s' "Confirm the new token (input hidden): "
    IFS= read -r -s confirm
    printf '\n'
    [[ "$token" == "$confirm" ]] || die "Tokens do not match."
    unset confirm
  fi
  umask 077
  install -d -o root -g root -m 0700 "$CONFIG_DIR"
  local tmp
  tmp="$(mktemp "${CONFIG_DIR}/.token.XXXXXX")"
  trap 'rm -f "$tmp"' RETURN
  printf '%s' "$token" >"$tmp"
  chmod 0600 "$tmp"
  chown root:root "$tmp"
  mv -f "$tmp" "$CREDENTIAL_FILE"
  trap - RETURN
  unset token
}

write_service() {
  cat >"$SERVICE_FILE" <<EOF
[Unit]
Description=Self-hosted Runner Kit Cloudflare Tunnel
Wants=network-online.target docker.service
After=network-online.target docker.service

[Service]
Type=simple
User=root
Group=root
UMask=0077
ExecStartPre=/usr/bin/test -s ${CREDENTIAL_FILE}
ExecStart=/usr/bin/cloudflared tunnel --no-autoupdate run --token-file ${CREDENTIAL_FILE}
Restart=on-failure
RestartSec=5s
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=${CONFIG_DIR}

[Install]
WantedBy=multi-user.target
EOF
  chown root:root "$SERVICE_FILE"
  chmod 0644 "$SERVICE_FILE"
  systemctl daemon-reload
}

verify_origin() {
  command -v curl >/dev/null 2>&1 || die "curl is required."
  curl --fail --silent --show-error --max-time 5 "${ORIGIN}/healthz" >/dev/null \
    || die "Panel origin ${ORIGIN} is not healthy. Start the panel before enabling the tunnel."
}

cmd_install() {
  require_root
  [[ -t 0 ]] || die "Run this command interactively so the tunnel token can be entered without echo."
  [[ -f /opt/selfhosted-runner-kit/compose.yaml ]] || die "Install the panel first at /opt/selfhosted-runner-kit."
  [[ -f /opt/selfhosted-runner-kit/.env ]] || die "Missing /opt/selfhosted-runner-kit/.env."
  grep -Eq '^COOKIE_SECURE=true
  log "Before continuing, create a Cloudflare Tunnel and configure its public hostname."
  log "Create a Cloudflare Access self-hosted application and an allow policy for your administrators."
  log "Route only your hostname to ${ORIGIN}; do not route Docker, runner, database, or health endpoints."
  log "The panel's own password login remains required; enable TOTP as an additional control."
  local access_confirm
  read -r -p "Confirm Cloudflare Access is configured and unauthenticated access is denied [y/N]: " access_confirm
  [[ "$access_confirm" == [yY] ]] || die "Configure and verify Cloudflare Access before enabling the tunnel."
  unset access_confirm
  install_cloudflared
  read_token
  write_service
  systemctl enable "$SERVICE_NAME"
  systemctl start "$SERVICE_NAME"
  if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    journalctl -u "$SERVICE_NAME" -n 40 --no-pager >&2 || true
    die "Tunnel service failed to start. Inspect journalctl -u $SERVICE_NAME."
  fi
  log "Tunnel service is active. Verify Cloudflare Access and end-to-end HTTPS before use."
}

cmd_status() {
  require_root
  if [[ ! -f "$SERVICE_FILE" ]]; then log "Tunnel is not installed."; return 0; fi
  systemctl --no-pager --full status "$SERVICE_NAME" || true
  if [[ -f "$CREDENTIAL_FILE" ]]; then
    local mode owner
    mode="$(stat -c '%a' "$CREDENTIAL_FILE")"
    owner="$(stat -c '%U:%G' "$CREDENTIAL_FILE")"
    [[ "$mode" == 600 && "$owner" == root:root ]] || log "WARNING: credential ownership/mode is not root:root 600."
  fi
}

cmd_rotate() {
  require_root
  [[ -f "$SERVICE_FILE" && -f "$CREDENTIAL_FILE" ]] || die "Tunnel is not installed."
  local backup
  backup="$(mktemp "${CONFIG_DIR}/.previous-token.XXXXXX")"
  chmod 0600 "$backup"
  cp --preserve=mode,ownership "$CREDENTIAL_FILE" "$backup"
  trap "rm -f \'$backup'" EXIT
  if ! read_token rotate; then
    rm -f "$backup"
    return 1
  fi
  if ! systemctl restart "$SERVICE_NAME" || ! systemctl is-active --quiet "$SERVICE_NAME"; then
    install -o root -g root -m 0600 "$backup" "$CREDENTIAL_FILE"
    systemctl restart "$SERVICE_NAME" || true
    rm -f "$backup"
    die "New token failed to start the tunnel; previous token restored. Inspect journalctl -u $SERVICE_NAME."
  fi
  rm -f "$backup"
  trap - EXIT
  log "New token installed. Confirm tunnel connectivity in Cloudflare before revoking the old token."
}

cmd_remove() {
  require_root
  if [[ -f "$SERVICE_FILE" ]]; then systemctl disable --now "$SERVICE_NAME" || true; fi
  rm -f "$SERVICE_FILE" "$CREDENTIAL_FILE"
  rmdir "$CONFIG_DIR" 2>/dev/null || true
  systemctl daemon-reload
  log "Tunnel service and local credentials removed. Delete/revoke the tunnel and hostname in Cloudflare separately."
}

command="${1:-}"
case "$command" in
  install) cmd_install ;;
  status) cmd_status ;;
  start|stop|restart)
    require_root
    [[ -f "$SERVICE_FILE" ]] || die "Tunnel is not installed."
    systemctl "$command" "$SERVICE_NAME"
    ;;
  logs)
    require_root
    [[ -f "$SERVICE_FILE" ]] || die "Tunnel is not installed."
    journalctl -u "$SERVICE_NAME" -n 100 --no-pager
    ;;
  rotate) cmd_rotate ;;
  remove) cmd_remove ;;
  -h|--help|"") usage ;;
  *) usage; die "Unknown command: $command" ;;
esac
 /opt/selfhosted-runner-kit/.env || die "Set COOKIE_SECURE=true in /opt/selfhosted-runner-kit/.env and recreate the panel before enabling remote access."
  command -v systemctl >/dev/null 2>&1 || die "systemd is required."
  [[ ! -e "$SERVICE_FILE" ]] || die "Tunnel service already exists; use status or rotate instead of reinstalling."
  verify_origin
  log "Before continuing, create a Cloudflare Tunnel and configure its public hostname."
  log "Create a Cloudflare Access self-hosted application and an allow policy for your administrators."
  log "Route only your hostname to ${ORIGIN}; do not route Docker, runner, database, or health endpoints."
  log "The panel's own password login remains required; enable TOTP as an additional control."
  install_cloudflared
  read_token
  write_service
  systemctl enable "$SERVICE_NAME"
  systemctl start "$SERVICE_NAME"
  if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    journalctl -u "$SERVICE_NAME" -n 40 --no-pager >&2 || true
    die "Tunnel service failed to start. Inspect journalctl -u $SERVICE_NAME."
  fi
  log "Tunnel service is active. Verify Cloudflare Access and end-to-end HTTPS before use."
}

cmd_status() {
  require_root
  if [[ ! -f "$SERVICE_FILE" ]]; then log "Tunnel is not installed."; return 0; fi
  systemctl --no-pager --full status "$SERVICE_NAME" || true
  if [[ -f "$CREDENTIAL_FILE" ]]; then
    local mode owner
    mode="$(stat -c '%a' "$CREDENTIAL_FILE")"
    owner="$(stat -c '%U:%G' "$CREDENTIAL_FILE")"
    [[ "$mode" == 600 && "$owner" == root:root ]] || log "WARNING: credential ownership/mode is not root:root 600."
  fi
}

cmd_rotate() {
  require_root
  [[ -f "$SERVICE_FILE" && -f "$CREDENTIAL_FILE" ]] || die "Tunnel is not installed."
  local backup
  backup="$(mktemp "${CONFIG_DIR}/.previous-token.XXXXXX")"
  chmod 0600 "$backup"
  cp --preserve=mode,ownership "$CREDENTIAL_FILE" "$backup"
  if ! read_token rotate; then
    rm -f "$backup"
    return 1
  fi
  if ! systemctl restart "$SERVICE_NAME" || ! systemctl is-active --quiet "$SERVICE_NAME"; then
    install -o root -g root -m 0600 "$backup" "$CREDENTIAL_FILE"
    systemctl restart "$SERVICE_NAME" || true
    rm -f "$backup"
    die "New token failed to start the tunnel; previous token restored. Inspect journalctl -u $SERVICE_NAME."
  fi
  rm -f "$backup"
  log "New token installed. Confirm tunnel connectivity in Cloudflare before revoking the old token."
}

cmd_remove() {
  require_root
  if [[ -f "$SERVICE_FILE" ]]; then systemctl disable --now "$SERVICE_NAME" || true; fi
  rm -f "$SERVICE_FILE" "$CREDENTIAL_FILE"
  rmdir "$CONFIG_DIR" 2>/dev/null || true
  systemctl daemon-reload
  log "Tunnel service and local credentials removed. Delete/revoke the tunnel and hostname in Cloudflare separately."
}

command="${1:-}"
case "$command" in
  install) cmd_install ;;
  status) cmd_status ;;
  start|stop|restart)
    require_root
    [[ -f "$SERVICE_FILE" ]] || die "Tunnel is not installed."
    systemctl "$command" "$SERVICE_NAME"
    ;;
  logs)
    require_root
    [[ -f "$SERVICE_FILE" ]] || die "Tunnel is not installed."
    journalctl -u "$SERVICE_NAME" -n 100 --no-pager
    ;;
  rotate) cmd_rotate ;;
  remove) cmd_remove ;;
  -h|--help|"") usage ;;
  *) usage; die "Unknown command: $command" ;;
esac
