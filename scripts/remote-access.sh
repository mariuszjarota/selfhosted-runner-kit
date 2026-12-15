#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail

readonly DIR="/opt/selfhosted-runner-kit"
readonly CONFIG_DIR="/etc/cloudflared"
readonly CREDENTIAL_FILE="${CONFIG_DIR}/tunnel.token"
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
  [[ ! -e "$SERVICE_FILE" && ! -e "$CONFIG_DIR/selfhosted-runner-kit.json" ]] || die "Remote access is already configured; use status or remove first."

  local backup
  backup="$(mktemp)"
  cp -p "$DIR/.env" "$backup"
  local completed=0
  rollback() {
    if [[ "$completed" != 1 ]]; then
      cp -p "$backup" "$DIR/.env"
      (cd "$DIR" && docker compose up -d --force-recreate panel) || true
    fi
    rm -f "$backup"
  }
  trap rollback EXIT

  if grep -q '^COOKIE_SECURE=' "$DIR/.env"; then
    sed -i 's/^COOKIE_SECURE=.*/COOKIE_SECURE=true/' "$DIR/.env"
  else
    printf '\nCOOKIE_SECURE=true\n' >> "$DIR/.env"
  fi
  (cd "$DIR" && docker compose up -d --force-recreate panel)
  install_cloudflared
  python3 "$DIR/scripts/remote_access.py" setup
  completed=1
  rm -f "$backup"
  trap - EXIT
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
  [[ -t 0 ]] || die "Run token rotation interactively so credentials are not exposed."
  local token confirm tmp backup
  printf '%s' "Rotate the tunnel token in Cloudflare first, then paste the new token (input hidden): "
  IFS= read -r -s token || die "Could not read tunnel token."
  printf '\n'
  [[ -n "$token" && "$token" != *[$'\r\n ']* ]] || die "Token is empty or contains whitespace."
  printf '%s' "Confirm the new token (input hidden): "
  IFS= read -r -s confirm || die "Could not read token confirmation."
  printf '\n'
  [[ "$token" == "$confirm" ]] || die "Tokens do not match."
  backup="$(mktemp "${CONFIG_DIR}/.previous-token.XXXXXX")"
  chmod 0600 "$backup"
  cp --preserve=mode,ownership "$CREDENTIAL_FILE" "$backup"
  tmp="$(mktemp "${CONFIG_DIR}/.token.XXXXXX")"
  printf '%s' "$token" > "$tmp"
  chmod 0600 "$tmp"
  chown root:root "$tmp"
  unset token confirm
  mv -f "$tmp" "$CREDENTIAL_FILE"
  if ! systemctl restart "$SERVICE_NAME" || ! systemctl is-active --quiet "$SERVICE_NAME"; then
    install -o root -g root -m 0600 "$backup" "$CREDENTIAL_FILE"
    systemctl restart "$SERVICE_NAME" || true
    rm -f "$backup"
    die "New token failed to start the tunnel; previous local credential restored. Inspect journalctl -u $SERVICE_NAME."
  fi
  rm -f "$backup"
  log "Connector restarted. Verify the tunnel is healthy in Cloudflare."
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
