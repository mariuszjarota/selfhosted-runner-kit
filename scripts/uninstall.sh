#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
DIR="/opt/selfhosted-runner-kit"
[[ $EUID -eq 0 ]] || { echo "Run as root."; exit 1; }
read -rp "Remove panel and managed runners? [y/N] " answer
[[ "$answer" == [yY] ]] || exit 0
if [[ -d "$DIR" ]]; then
 cd "$DIR"; docker compose down --remove-orphans || true
 docker ps -aq --filter label=selfhosted-runner-kit=true | xargs -r docker rm -f
 read -rp "Delete configuration and database? [y/N] " data
 if [[ "$data" == [yY] ]]; then rm -rf "$DIR"; else rm -f "$DIR/.env"; fi
fi
echo "Docker and swap were left untouched."
