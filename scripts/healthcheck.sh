#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
cd /opt/selfhosted-runner-kit
docker compose ps
curl -fsS http://127.0.0.1:8080/healthz >/dev/null
docker ps --filter label=selfhosted-runner-kit=true --format 'table {{.Names}}\t{{.Status}}'
