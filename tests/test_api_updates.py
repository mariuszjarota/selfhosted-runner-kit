# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import asyncio
import json
import logging

import httpx
import pytest

import app.main as main
from app.config import settings
from app.security import new_session
from app.store import Store
from app.updates import HELPER_FILE, REQUEST_FILE, UpdateManager
from app.version import InstalledVersion, parse_version


def release(version):
    return {"tag_name": f"v{version}", "draft": False, "prerelease": False, "name": version,
            "html_url": f"https://github.com/o/r/releases/tag/v{version}", "published_at": "2026-12-01T00:00:00Z",
            "body": "notes", "assets": [{"name": f"selfhosted-runner-kit-{version}.tar.gz"}, {"name": "SHA256SUMS"}]}


class FakeDocker:
    def info(self):
        return {"MemTotal": 1048576 * 1024, "Containers": 0, "ServerVersion": "29.0"}


class FakeManager:
    client = FakeDocker()


class TestClient:
    """Minimal synchronous client over httpx's ASGI transport (no lifespan, no real Docker)."""

    __test__ = False

    def __init__(self, session=None):
        self.cookies = {"skr_session": session} if session else {}

    def request(self, method, path, **kwargs):
        async def call():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                                         cookies=self.cookies) as client:
                return await client.request(method, path, **kwargs)
        return asyncio.run(call())

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)


@pytest.fixture
def api(tmp_path, monkeypatch):
    store = Store(tmp_path / "api.sqlite3")
    state = {"releases": [release("1.1.0")]}
    manager = UpdateManager(
        store, repository="o/r", api_url="https://api.github.com", updates_dir=tmp_path / "updates",
        installed=InstalledVersion("1.0.0", parse_version("1.0.0"), False),
        fetch=lambda repository, api_url, etag=None: (state["releases"], None, False),
        notify=lambda subject, body: True)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "updates", manager)
    monkeypatch.setattr(main, "manager", FakeManager())
    monkeypatch.setattr(main, "installed", manager.installed)
    return TestClient(new_session(settings.session_secret)), manager, tmp_path, state


ENDPOINTS = [("get", "/api/updates", None), ("post", "/api/updates/check", None),
             ("post", "/api/updates/settings", {"policy": "manual", "interval_hours": "24"}),
             ("post", "/api/updates/apply", {"version": "1.1.0"}), ("delete", "/api/updates/request", None)]


@pytest.mark.parametrize("method,path,data", ENDPOINTS)
def test_update_endpoints_require_authentication(api, method, path, data):
    client, manager, tmp_path, _ = api
    anonymous = TestClient()
    forged = TestClient(new_session("x" * 48))
    for visitor in (anonymous, forged):
        assert getattr(visitor, method)(path, **({"data": data} if data else {})).status_code == 401
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_status_exposes_the_installed_version(api):
    client, *_ = api
    assert client.get("/api/status").json()["version"] == "1.0.0"


def test_check_then_status_reports_the_available_release(api):
    client, *_ = api
    assert client.get("/api/updates").json()["state"] == "unchecked"
    checked = client.post("/api/updates/check").json()
    assert checked["state"] == "update_available" and checked["latest"]["version"] == "1.1.0"
    assert client.get("/api/updates").json()["latest"]["url"].startswith("https://github.com/")


def test_settings_endpoint_validates_input_and_requires_explicit_automatic_opt_in(api):
    client, manager, *_ = api
    assert client.post("/api/updates/settings", data={"policy": "nope", "interval_hours": "24"}).status_code == 400
    assert client.post("/api/updates/settings", data={"policy": "notify", "interval_hours": "0"}).status_code == 400
    refused = client.post("/api/updates/settings", data={"policy": "automatic", "interval_hours": "24"})
    assert refused.status_code == 400 and "confirmed" in refused.json()["error"] and manager.policy() == "manual"
    accepted = client.post("/api/updates/settings",
                           data={"policy": "automatic", "interval_hours": "12", "confirm_automatic": "true"})
    assert accepted.status_code == 200 and accepted.json()["policy"] == "automatic"
    assert accepted.json()["interval_hours"] == 12
    assert client.post("/api/updates/settings", data={"policy": "notify"}).status_code == 422


def test_apply_requires_the_host_helper(api):
    client, manager, tmp_path, _ = api
    response = client.post("/api/updates/apply", data={"version": "1.1.0"})
    assert response.status_code == 409 and "helper" in response.json()["error"]
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_apply_queues_one_request_for_the_helper_and_reports_conflicts(api):
    client, manager, tmp_path, state = api
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / HELPER_FILE).write_text(json.dumps({"schema": 1}))
    response = client.post("/api/updates/apply", data={"version": "1.1.0"})
    assert response.status_code == 202
    assert response.json()["pending_request"]["version"] == "1.1.0"
    request = json.loads((tmp_path / "updates" / REQUEST_FILE).read_text())
    assert request["version"] == "1.1.0" and request["requested_by"] == "admin"
    assert client.post("/api/updates/apply", data={"version": "1.1.0"}).status_code == 409
    assert client.delete("/api/updates/request").json() == {"cancelled": True}
    assert client.delete("/api/updates/request").json() == {"cancelled": False}


def test_apply_rejects_versions_that_are_not_the_verified_latest(api):
    client, manager, tmp_path, state = api
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / HELPER_FILE).write_text(json.dumps({"schema": 1}))
    assert client.post("/api/updates/apply", data={"version": "9.9.9"}).status_code == 409
    assert client.post("/api/updates/apply", data={"version": "../../etc"}).status_code == 400
    state["releases"] = []
    assert client.post("/api/updates/apply", data={"version": "1.1.0"}).status_code == 409
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_scheduler_survives_update_manager_failures(monkeypatch, caplog):
    calls = {"runner": 0, "update": 0}

    class Runners:
        def tick(self):
            calls["runner"] += 1

    class Updates:
        def tick(self):
            calls["update"] += 1
            raise RuntimeError("release server exploded")

    monkeypatch.setattr(main, "manager", Runners())
    monkeypatch.setattr(main, "updates", Updates())

    async def run():
        task = asyncio.create_task(main.scheduler())
        await asyncio.sleep(0.2)
        still_running = not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return still_running

    with caplog.at_level(logging.ERROR):
        assert asyncio.run(run()) is True
    assert calls == {"runner": 1, "update": 1}
    assert "Update manager iteration failed" in caplog.text
