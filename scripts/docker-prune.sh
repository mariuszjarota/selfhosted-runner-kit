#!/usr/bin/env bash
# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
set -Eeuo pipefail
exec 9>/run/lock/selfhosted-runner-kit-prune.lock
flock -n 9 || exit 0
/usr/bin/docker system prune --all --force --filter "until=168h"
