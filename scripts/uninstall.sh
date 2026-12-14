#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
DIR="/opt/selfhosted-runner-kit"
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
read -rp "Remove panel and managed runners? [y/N] " answer
[[ "$answer" == [yY] ]] || exit 0
if [[ -f /etc/systemd/system/selfhosted-runner-kit-tunnel.service ]]; then
  systemctl disable --now selfhosted-runner-kit-tunnel.service 2>/dev/null || true
  rm -f /etc/systemd/system/selfhosted-runner-kit-tunnel.service
  rm -f /etc/cloudflared/tunnel.token
  rmdir /etc/cloudflared 2>/dev/null || true
  systemctl daemon-reload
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
