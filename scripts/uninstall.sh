#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
DIR="/opt/selfhosted-runner-kit"
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
read -rp "Remove panel and managed runners? [y/N] " answer
[[ "$answer" == [yY] ]] || exit 0
if [[ -f /etc/cloudflared/selfhosted-runner-kit/state.json ]]; then
  read -rp "Also remove the Cloudflare Access app, DNS record and tunnel? [y/N] " remove_cloud
  if [[ "$remove_cloud" == [yY] ]]; then
    python3 "$DIR/scripts/remote_access.py" remove
  else
    systemctl disable --now selfhosted-runner-kit-tunnel.service 2>/dev/null || true
    rm -f /etc/systemd/system/selfhosted-runner-kit-tunnel.service /etc/cloudflared/selfhosted-runner-kit/tunnel.token
    echo "Cloudflare resources were retained. State remains at /etc/cloudflared/selfhosted-runner-kit/state.json; after reinstalling, run: sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh remove"
    systemctl daemon-reload
  fi
elif [[ -f /etc/systemd/system/selfhosted-runner-kit-tunnel.service || -f /etc/cloudflared/selfhosted-runner-kit/tunnel.token || -f /etc/cloudflared/tunnel.token ]]; then
  systemctl disable --now selfhosted-runner-kit-tunnel.service 2>/dev/null || true
  rm -f /etc/systemd/system/selfhosted-runner-kit-tunnel.service /etc/cloudflared/selfhosted-runner-kit/tunnel.token /etc/cloudflared/tunnel.token
  rmdir /etc/cloudflared/selfhosted-runner-kit 2>/dev/null || true
  systemctl daemon-reload
  echo "Legacy token-only Cloudflare resources were not tracked; delete the old tunnel, hostname route, DNS record and Access app manually in Cloudflare."
fi
systemctl disable --now selfhosted-runner-kit-prune.timer selfhosted-runner-kit-update.path 2>/dev/null || true
rm -f /etc/systemd/system/selfhosted-runner-kit-prune.service /etc/systemd/system/selfhosted-runner-kit-prune.timer
rm -f /etc/systemd/system/selfhosted-runner-kit-update.service /etc/systemd/system/selfhosted-runner-kit-update.path
systemctl daemon-reload
if [[ -d "$DIR" ]]; then
 cd "$DIR"; docker compose down --remove-orphans || true
 docker ps -aq --filter label=selfhosted-runner-kit=true | xargs -r docker rm -f
 read -rp "Delete configuration and database? [y/N] " data
 if [[ "$data" == [yY] ]]; then rm -rf "$DIR" /var/lib/selfhosted-runner-kit; else rm -f "$DIR/.env"; fi
fi
echo "Docker itself and swap were left installed."
