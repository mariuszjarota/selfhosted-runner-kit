#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
DIR="/opt/selfhosted-runner-kit"
OUT="${1:-$PWD/runner-kit-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz}"
[[ $EUID -eq 0 && -d "$DIR" ]] || { echo "Run as root; install directory missing."; exit 1; }
tar -czf "$OUT" -C "$DIR" .env data
chmod 600 "$OUT"
echo "Backup created. Store it off-host in encrypted storage: $OUT"
