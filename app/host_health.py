# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from pathlib import Path
import shutil


def memory_usage_percent(meminfo: Path = Path("/proc/meminfo")) -> float | None:
    try:
        values = {}
        for line in meminfo.read_text().splitlines():
            key, raw = line.split(":", 1)
            values[key] = int(raw.strip().split()[0])
        total = values["MemTotal"]
        available = values.get("MemAvailable", values.get("MemFree", 0))
        return round((total - available) * 100 / total, 1) if total else None
    except (OSError, KeyError, ValueError):
        return None


def disk_usage_percent(path: Path) -> float | None:
    try:
        usage = shutil.disk_usage(path)
        return round(usage.used * 100 / usage.total, 1) if usage.total else None
    except OSError:
        return None
