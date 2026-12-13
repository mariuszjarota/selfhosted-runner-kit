# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
from app.store import Store


def test_runner_store_roundtrip(tmp_path):
    store = Store(tmp_path / "test.sqlite")
    item = {"id":"abc","name":"runner","scope":"repo","target_url":"https://github.com/a/b",
            "github_runner_id":None,"container_id":"cid","status":"starting",
            "created_at":"2026-01-01T00:00:00+00:00","expires_at":None,"github_token_enc":None}
    store.add_runner(item)
    assert store.get_runner("abc")["name"] == "runner"
    store.update_runner("abc", status="online", unexpected="ignored")
    assert store.get_runner("abc")["status"] == "online"
    store.delete_runner("abc")
    assert store.get_runner("abc") is None
