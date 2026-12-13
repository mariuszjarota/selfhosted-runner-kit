# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from app.host_health import memory_usage_percent, disk_usage_percent


def test_memory_usage_percent(tmp_path):
    source = tmp_path / "meminfo"
    source.write_text("MemTotal: 1000 kB\nMemAvailable: 250 kB\n")
    assert memory_usage_percent(source) == 75.0


def test_disk_usage_percent(tmp_path):
    result = disk_usage_percent(tmp_path)
    assert result is not None
    assert 0 <= result <= 100
