#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail

readonly DIR="/opt/selfhosted-runner-kit"
readonly CONFIG_DIR="/etc/cloudflared/selfhosted-runner-kit"
readonly CREDENTIAL_FILE="${CONFIG_DIR}/tunnel.token"
readonly LEGACY_CREDENTIAL_FILE="/etc/cloudflared/tunnel.token"
readonly SERVICE_FILE="/etc/systemd/system/selfhosted-runner-kit-tunnel.service"
readonly SERVICE_NAME="selfhosted-runner-kit-tunnel"

log() { printf '[remote-access] %s\n' "$*"; }
die() { printf '[remote-access] ERROR: %s\n' "$*" >&2; exit 1; }
require_root() { [[ $EUID -eq 0 ]] || die "Run this command with sudo."; }

usage() {
  cat <<'EOF'
Usage: sudo bash scripts/remote-access.sh <command>

Commands:
  install   Run the guided Cloudflare API setup wizard
  setup     Alias for install
  status    Show tunnel service status without displaying credentials
  start     Start the tunnel service
  stop      Stop the tunnel service (keeps configuration)
  restart   Restart the tunnel service
  logs      Show recent tunnel logs
  rotate    Install a newly rotated token copied from Cloudflare (hidden input)
  remove    Delete the managed Cloudflare app, DNS record, tunnel and local service
EOF
}

install_cloudflared() {
  if [[ -x /usr/bin/cloudflared ]]; then
    dpkg-query -S /usr/bin/cloudflared | grep -q '^cloudflared:' || die "/usr/bin/cloudflared is not owned by the Cloudflare APT package. Remove the unmanaged binary and rerun setup."
    /usr/bin/cloudflared --version
    return
  fi
  . /etc/os-release
  [[ "${ID:-}" == debian || "${ID:-}" == ubuntu ]] || die "Debian/Ubuntu only."
  command -v curl >/dev/null 2>&1 || die "curl is required."
  install -d -o root -g root -m 0755 /usr/share/keyrings
  local key_tmp
  key_tmp="$(mktemp /usr/share/keyrings/cloudflare-main.gpg.XXXXXX)"
  if ! curl --fail --silent --show-error --location https://pkg.cloudflare.com/cloudflare-main.gpg -o "$key_tmp"; then
    rm -f "$key_tmp"
    die "Could not download Cloudflare APT signing key."
  fi
  install -o root -g root -m 0644 "$key_tmp" /usr/share/keyrings/cloudflare-main.gpg
  rm -f "$key_tmp"
  printf '%s\n' "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" > /etc/apt/sources.list.d/cloudflared.list
  apt-get update
  apt-get install -y cloudflared
  [[ -x /usr/bin/cloudflared ]] || die "cloudflared package installation did not provide /usr/bin/cloudflared."
  /usr/bin/cloudflared --version
}

cmd_install() {
  require_root
  [[ -t 0 ]] || die "Run this command interactively to enter Cloudflare details and a hidden API token."
  [[ -f "$DIR/compose.yaml" && -f "$DIR/.env" ]] || die "Install the panel first at $DIR."
  [[ ! -e "$SERVICE_FILE" && ! -e "$CONFIG_DIR/state.json" && ! -e "$CREDENTIAL_FILE" && ! -e "$LEGACY_CREDENTIAL_FILE" ]] || die "Remote access or an unmanaged tunnel credential is already present; use status or remove first."

  install_cloudflared
  python3 "$DIR/scripts/remote_access.py" setup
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
  [[ -f "$CONFIG_DIR/state.json" && -f "$CREDENTIAL_FILE" && -f "$SERVICE_FILE" ]] || die "A complete managed tunnel installation is required."
  [[ -x /usr/bin/cloudflared ]] || die "The package-managed cloudflared binary is missing; reinstall it before rotating the token."
  [[ -t 0 ]] || die "Run token rotation interactively so the Cloudflare API token is never echoed."
  python3 "$DIR/scripts/remote_access.py" rotate
}
cmd_remove() {
  require_root
  python3 "$DIR/scripts/remote_access.py" remove
}

command="${1:-}"
case "$command" in
  install|setup) cmd_install ;;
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
