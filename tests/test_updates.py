# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from app.store import Store
from app.updates import (
    FAILED_CHECK_RETRY, HELPER_FILE, HISTORY_FILE, REQUEST_FILE, STATUS_FILE, RateLimited,
    ReleaseCheckError, UpdateError, UpdateManager, fetch_releases, summarize_release,
)
from app.version import DEV_VERSION, InstalledVersion, parse_version

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def release(version, **extra):
    tag = f"v{version}"
    data = {"tag_name": tag, "draft": False, "prerelease": False, "name": f"Release {version}",
            "html_url": f"https://github.com/o/r/releases/tag/{tag}", "published_at": "2026-12-01T10:00:00Z",
            "body": "Changelog", "assets": [{"name": f"selfhosted-runner-kit-{version}.tar.gz"},
                                           {"name": "SHA256SUMS"}]}
    data.update(extra)
    return data


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, bad_json=False):
        self.status_code = status
        self._payload = payload
        self.headers = CaseInsensitiveDict(headers or {})
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


def run_fetch(response, etag=None):
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        if isinstance(response, Exception):
            raise response
        return response

    return calls, lambda: fetch_releases("o/r", "https://api.github.com", etag, get=get, now=NOW)


def test_fetch_returns_releases_and_etag_and_sends_conditional_header():
    calls, call = run_fetch(FakeResponse(payload=[release("1.0.0")], headers={"ETag": 'W/"abc"'}), etag='W/"old"')
    releases, etag, not_modified = call()
    assert releases[0]["tag_name"] == "v1.0.0" and etag == 'W/"abc"' and not not_modified
    assert calls[0]["url"] == "https://api.github.com/repos/o/r/releases"
    assert calls[0]["headers"]["If-None-Match"] == 'W/"old"' and calls[0]["timeout"] == 10
    assert "Authorization" not in calls[0]["headers"]


def test_fetch_not_modified_keeps_the_etag():
    _, call = run_fetch(FakeResponse(status=304), etag='W/"abc"')
    assert call() == (None, 'W/"abc"', True)


@pytest.mark.parametrize("response,message", [
    (FakeResponse(403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1797249600"}), "rate limit"),
    (FakeResponse(429, headers={"Retry-After": "120"}), "rate limit"),
])
def test_fetch_reports_rate_limits_with_retry_time(response, message):
    _, call = run_fetch(response)
    with pytest.raises(RateLimited, match=message) as excinfo:
        call()
    assert "retry after" in str(excinfo.value)


def test_fetch_retry_after_hint_is_relative_to_now():
    _, call = run_fetch(FakeResponse(429, headers={"Retry-After": "120"}))
    with pytest.raises(RateLimited) as excinfo:
        call()
    assert "2026-12-14T12:02:00+00:00" in str(excinfo.value)


@pytest.mark.parametrize("response,message", [
    (FakeResponse(403), "denied access"),
    (FakeResponse(404), "not found"),
    (FakeResponse(500), "HTTP 500"),
    (FakeResponse(502), "HTTP 502"),
    (FakeResponse(418), "Unexpected response"),
    (FakeResponse(200, bad_json=True), "invalid JSON"),
    (FakeResponse(200, payload={"message": "object"}), "unexpected payload"),
    (requests.ConnectionError("network down"), "Could not reach"),
    (requests.Timeout("slow"), "Could not reach"),
])
def test_fetch_failures_become_release_check_errors(response, message):
    _, call = run_fetch(response)
    with pytest.raises(ReleaseCheckError, match=message) as excinfo:
        call()
    assert not isinstance(excinfo.value, RateLimited)


def test_summary_only_keeps_https_urls_and_bounded_text():
    parsed = parse_version("1.2.3")
    summary = summarize_release(release("1.2.3", html_url="javascript:alert(1)", body="x" * 5000), parsed)
    assert summary["url"] is None and len(summary["notes"]) == 2000 and summary["version"] == "1.2.3"
    assert summarize_release(release("1.2.3", body=None, published_at=5), parsed)["notes"] == ""
    assert summarize_release(release("1.2.3"), parsed)["url"].startswith("https://github.com/")


class Clock:
    def __init__(self):
        self.value = NOW

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value += timedelta(**kwargs)


class Fetch:
    """Scripted release server: each call consumes the next response (or repeats the last)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, repository, api_url, etag=None):
        self.calls.append(etag)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def ok(*releases, etag='W/"1"'):
    return list(releases), etag, False


def build(tmp_path, installed="1.0.0", policy="manual", responses=(), helper=False):
    store = Store(tmp_path / "db.sqlite3")
    clock = Clock()
    fetch = Fetch(*(responses or [ok(release("1.0.0"))]))
    sent = []
    notify = lambda subject, body: sent.append((subject, body)) or True  # noqa: E731
    version = InstalledVersion(installed, parse_version(installed), installed == DEV_VERSION)
    manager = UpdateManager(store, repository="o/r", api_url="https://api.github.com", installed=version,
                            updates_dir=tmp_path / "updates", default_policy=policy, fetch=fetch,
                            notify=notify, now=clock)
    if helper:
        write(tmp_path, HELPER_FILE, {"schema": 1})
    return manager, store, clock, fetch, sent


def write(tmp_path, name, data):
    directory = tmp_path / "updates"
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(json.dumps(data))


def test_states_follow_semver_comparison(tmp_path):
    manager, *_ = build(tmp_path)
    assert manager.status()["state"] == "unchecked"
    manager.fetch = Fetch(ok(release("1.0.0")))
    assert manager.check()["state"] == "up_to_date"
    manager.fetch = Fetch(ok(release("1.1.0"), release("1.0.5"), release("2.0.0-rc.1", prerelease=True)))
    status = manager.check()
    assert status["state"] == "update_available" and status["latest"]["version"] == "1.1.0"
    assert status["latest"]["published_at"] == "2026-12-01T10:00:00Z" and status["latest"]["url"]
    manager.installed = InstalledVersion("1.2.0", parse_version("1.2.0"), False)
    assert manager.status()["state"] == "up_to_date"          # installed is newer than latest stable


def test_prerelease_install_is_offered_its_own_stable_release(tmp_path):
    manager, *_ = build(tmp_path, installed="1.1.0-rc.1", responses=[ok(release("1.1.0"))])
    assert manager.check()["state"] == "update_available"


def test_no_releases_and_unverifiable_releases(tmp_path):
    manager, *_ = build(tmp_path, responses=[ok()])
    assert manager.check()["state"] == "no_releases"
    manager.fetch = Fetch(ok(release("9.9.9", assets=[]), release("0.9.0", draft=True)))
    assert manager.check()["state"] == "no_releases"
    assert "ignored" in manager.store.recent_update_events(1)[0]["detail"]


def test_development_build_is_offered_any_release_but_flagged(tmp_path):
    manager, *_ = build(tmp_path, installed=DEV_VERSION, responses=[ok(release("0.1.0"))])
    status = manager.check()
    assert status["state"] == "update_available" and status["installed"]["development"] is True


def test_failed_check_keeps_the_last_known_release_and_never_raises(tmp_path):
    manager, store, *_ = build(tmp_path, responses=[ok(release("1.1.0")), ReleaseCheckError("GitHub is down")])
    assert manager.check()["state"] == "update_available"
    status = manager.check()
    assert status["state"] == "check_failed" and status["error"] == "GitHub is down"
    assert status["latest"]["version"] == "1.1.0"
    assert store.recent_update_events(1)[0]["outcome"] == "failed"
    assert manager.blocked_reason("check_failed") == "No update is available."


def test_unexpected_exceptions_are_contained(tmp_path):
    manager, *_ = build(tmp_path, responses=[RuntimeError("bug with /secret/path")])
    status = manager.check()
    assert status["state"] == "check_failed" and "secret" not in status["error"]


def test_etag_is_reused_and_a_304_answers_from_the_cached_result(tmp_path):
    manager, _, _, fetch, _ = build(tmp_path, responses=[ok(release("1.1.0"), etag='W/"x"'), (None, 'W/"x"', True)])
    manager.check()
    status = manager.check()
    assert fetch.calls == [None, 'W/"x"'] and status["state"] == "update_available"


def test_304_after_a_failed_check_still_uses_the_last_successful_result(tmp_path):
    manager, *_ = build(tmp_path, responses=[ok(release("1.1.0"), etag="e"), ReleaseCheckError("blip"), (None, "e", True)])
    manager.check()
    assert manager.check()["state"] == "check_failed"
    assert manager.check()["state"] == "update_available"


def test_304_without_a_cached_result_is_a_failure(tmp_path):
    manager, *_ = build(tmp_path, responses=[(None, None, True)])
    assert manager.check()["state"] == "check_failed"


def test_checks_are_scheduled_by_interval_and_failed_checks_retry_sooner(tmp_path):
    manager, store, clock, *_ = build(tmp_path, responses=[ok(release("1.0.0"))])
    assert manager.due()
    manager.check()
    assert not manager.due()
    clock.advance(hours=23, minutes=59)
    assert not manager.due()
    clock.advance(minutes=1)
    assert manager.due()
    manager.fetch = Fetch(ReleaseCheckError("down"))
    manager.check()
    clock.advance(minutes=59)
    assert not manager.due()
    clock.advance(minutes=1)
    assert manager.due() and FAILED_CHECK_RETRY == timedelta(hours=1)


def test_manual_policy_never_checks_or_requests_automatically(tmp_path):
    manager, store, clock, fetch, sent = build(tmp_path, policy="manual", helper=True,
                                               responses=[ok(release("2.0.0"))])
    for _ in range(3):
        clock.advance(days=3)
        manager.tick()
    assert fetch.calls == [] and sent == [] and not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_notify_policy_checks_and_notifies_once_per_release_but_never_installs(tmp_path):
    manager, store, clock, fetch, sent = build(tmp_path, policy="notify", helper=True,
                                               responses=[ok(release("1.1.0"))])
    manager.tick()
    assert len(fetch.calls) == 1 and len(sent) == 1 and "1.1.0" in sent[0][0]
    assert "https://github.com/o/r/releases/tag/v1.1.0" in sent[0][1] and "Update now" in sent[0][1]
    clock.advance(hours=25)
    manager.tick()
    assert len(fetch.calls) == 2 and len(sent) == 1         # same release: no second email
    manager.fetch = Fetch(ok(release("1.2.0")))
    clock.advance(hours=25)
    manager.tick()
    assert len(sent) == 2 and "1.2.0" in sent[1][0]
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_notification_failure_is_retried_at_the_next_check_not_lost(tmp_path):
    manager, store, clock, _, _ = build(tmp_path, policy="notify", responses=[ok(release("1.1.0"))])
    attempts = []

    def flaky(subject, body):
        attempts.append(subject)
        if len(attempts) == 1:
            raise OSError("smtp down")
        return True

    manager.notify = flaky
    manager.tick()
    assert manager._state().get("notified_version") is None
    clock.advance(hours=25)
    manager.tick()
    assert len(attempts) == 2 and manager._state()["notified_version"] == "1.1.0"


def test_unconfigured_smtp_does_not_cause_repeated_attempts(tmp_path):
    manager, store, clock, _, _ = build(tmp_path, policy="notify", responses=[ok(release("1.1.0"))])
    calls = []
    manager.notify = lambda subject, body: calls.append(subject) and False  # send_email returns False
    manager.tick()
    clock.advance(hours=25)
    manager.tick()
    assert len(calls) == 1


def test_automatic_policy_requests_the_update_once(tmp_path):
    manager, store, clock, _, sent = build(tmp_path, policy="automatic", helper=True,
                                           responses=[ok(release("1.1.0"))])
    manager.tick()
    request = json.loads((tmp_path / "updates" / REQUEST_FILE).read_text())
    assert request["version"] == "1.1.0" and request["requested_by"] == "automatic"
    assert "automatic update policy" in sent[0][1]
    manager.tick()                                            # pending request blocks a second one
    assert len([e for e in store.recent_update_events(50) if e["kind"] == "request"]) == 1


def test_automatic_policy_requires_the_helper(tmp_path):
    manager, *_ = build(tmp_path, policy="automatic", helper=False, responses=[ok(release("1.1.0"))])
    manager.tick()
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_automatic_policy_never_replaces_a_development_build(tmp_path):
    manager, *_ = build(tmp_path, policy="automatic", installed=DEV_VERSION, helper=True,
                        responses=[ok(release("1.1.0"))])
    manager.tick()
    assert manager.status()["state"] == "update_available"
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


@pytest.mark.parametrize("outcome", ["failed", "rolled_back", "rollback_failed"])
def test_automatic_policy_does_not_retry_a_release_that_already_failed(tmp_path, outcome):
    manager, *_ = build(tmp_path, policy="automatic", helper=True, responses=[ok(release("1.1.0"))])
    write(tmp_path, HISTORY_FILE, [{"id": "a", "to_version": "1.1.0", "outcome": outcome}])
    manager.tick()
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_automatic_policy_installs_a_newer_release_after_a_failed_one(tmp_path):
    manager, *_ = build(tmp_path, policy="automatic", helper=True, responses=[ok(release("1.2.0"))])
    write(tmp_path, HISTORY_FILE, [{"id": "a", "to_version": "1.1.0", "outcome": "rolled_back"}])
    manager.tick()
    assert json.loads((tmp_path / "updates" / REQUEST_FILE).read_text())["version"] == "1.2.0"


def test_automatic_policy_is_blocked_while_an_update_runs_and_resumes_when_stale(tmp_path):
    manager, store, clock, *_ = build(tmp_path, policy="automatic", helper=True, responses=[ok(release("1.1.0"))])
    write(tmp_path, STATUS_FILE, {"state": "running", "phase": "building", "updated_at": clock().isoformat()})
    manager.tick()
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()
    clock.advance(hours=1)
    manager.tick()
    assert (tmp_path / "updates" / REQUEST_FILE).exists()


def test_automatic_policy_does_not_hammer_the_server_after_a_refused_request(tmp_path):
    manager, store, clock, fetch, _ = build(tmp_path, policy="automatic", helper=True,
                                            responses=[ok(release("1.1.0"))])
    manager.fetch = Fetch(ok(release("1.1.0")))
    original = manager.request_update
    attempts = []

    def refuse(version, source="admin"):
        attempts.append(version)
        raise UpdateError("nope", 409)

    manager.request_update = refuse
    manager.tick()
    manager.tick()
    manager.tick()
    assert attempts == ["1.1.0"]
    clock.advance(minutes=61)
    manager.tick()
    assert attempts == ["1.1.0", "1.1.0"]
    manager.request_update = original


def test_configure_validates_and_requires_confirmation_for_automatic(tmp_path):
    manager, store, *_ = build(tmp_path)
    with pytest.raises(UpdateError, match="Unknown"):
        manager.configure("yolo", 24)
    for bad in (0, 721, -1):
        with pytest.raises(UpdateError, match="between"):
            manager.configure("notify", bad)
    with pytest.raises(UpdateError, match="confirmed"):
        manager.configure("automatic", 24)
    assert manager.policy() == "manual"
    manager.configure("automatic", 12, confirm_automatic=True)
    assert (manager.policy(), manager.interval_hours()) == ("automatic", 12)
    manager.configure("automatic", 6)                         # already opted in: no second confirmation
    manager.configure("notify", 6)
    assert manager.policy() == "notify" and store.recent_update_events(1)[0]["kind"] == "settings"


def test_corrupt_settings_fall_back_to_defaults(tmp_path):
    manager, store, *_ = build(tmp_path, policy="notify")
    store.set_setting("update_policy", "bogus")
    store.set_setting("update_interval_hours", "soon")
    store.set_setting("update_state", ["not", "a", "dict"])
    assert (manager.policy(), manager.interval_hours(), manager.status()["state"]) == ("notify", 24, "unchecked")
    store.set_setting("update_state", {"checked_at": NOW.isoformat(), "ok": True, "latest": {"version": "junk"}})
    assert manager.status()["state"] == "check_failed"


def update_ready(tmp_path, **kwargs):
    return build(tmp_path, helper=True, responses=[ok(release("1.1.0"))], **kwargs)


def test_request_update_writes_a_complete_request_and_records_it(tmp_path):
    manager, store, *_ = update_ready(tmp_path)
    payload = manager.request_update("v1.1.0")
    saved = json.loads((tmp_path / "updates" / REQUEST_FILE).read_text())
    assert saved == payload and saved["version"] == "1.1.0" and saved["requested_by"] == "admin"
    assert saved["schema"] == 1 and len(saved["id"]) == 32
    assert [p.name for p in (tmp_path / "updates").iterdir() if p.name.endswith(".tmp")] == []
    assert store.recent_update_events(1)[0]["kind"] == "request"
    assert manager.status()["pending_request"]["version"] == "1.1.0"
    assert manager.status()["blocked_reason"] == "An update request is waiting for the host helper."


def test_request_update_rejects_every_unsafe_situation(tmp_path):
    manager, *_ = build(tmp_path, helper=False, responses=[ok(release("1.1.0"))])
    with pytest.raises(UpdateError, match="helper is not installed") as helper_error:
        manager.request_update("1.1.0")
    assert helper_error.value.status == 409

    manager, _, clock, *_ = update_ready(tmp_path / "a")
    with pytest.raises(UpdateError, match="Invalid version"):
        manager.request_update("latest")
    with pytest.raises(UpdateError, match="now the latest"):
        manager.request_update("1.0.9")
    write(tmp_path / "a", STATUS_FILE, {"state": "running", "updated_at": clock().isoformat()})
    with pytest.raises(UpdateError, match="already running"):
        manager.request_update("1.1.0")


def test_request_update_fails_when_the_release_cannot_be_verified(tmp_path):
    manager, *_ = build(tmp_path, helper=True, responses=[ReleaseCheckError("GitHub is down")])
    with pytest.raises(UpdateError, match="Cannot verify the latest release: GitHub is down") as excinfo:
        manager.request_update("1.1.0")
    assert excinfo.value.status == 502
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()


def test_request_update_when_already_current(tmp_path):
    manager, *_ = build(tmp_path, helper=True, responses=[ok(release("1.0.0"))])
    with pytest.raises(UpdateError, match="up to date"):
        manager.request_update("1.0.0")


def test_request_uses_a_fresh_check_instead_of_stale_state(tmp_path):
    manager, store, clock, fetch, _ = build(tmp_path, helper=True,
                                            responses=[ok(release("1.1.0")), ok(release("1.2.0"))])
    manager.check()
    with pytest.raises(UpdateError, match="1.2.0 is now the latest"):
        manager.request_update("1.1.0")


def test_double_request_is_refused_and_cancel_clears_it(tmp_path):
    manager, store, *_ = update_ready(tmp_path)
    manager.request_update("1.1.0")
    with pytest.raises(UpdateError, match="already waiting"):
        manager.request_update("1.1.0")
    assert manager.cancel_request() is True and manager.cancel_request() is False
    assert not (tmp_path / "updates" / REQUEST_FILE).exists()
    assert manager.request_update("1.1.0")["version"] == "1.1.0"


def test_exclusive_publish_race_is_reported_as_conflict(tmp_path):
    manager, *_ = update_ready(tmp_path)
    (tmp_path / "updates").mkdir(exist_ok=True)
    (tmp_path / "updates" / REQUEST_FILE).write_text("{}")
    with pytest.raises(UpdateError, match="already waiting"):
        manager._write_request({"id": "x"})
    assert [p.name for p in (tmp_path / "updates").iterdir() if p.name.endswith(".tmp")] == []


def test_stale_running_status_does_not_block_and_is_flagged(tmp_path):
    manager, _, clock, *_ = update_ready(tmp_path)
    write(tmp_path, STATUS_FILE, {"state": "running", "phase": "building", "target": "1.1.0",
                                  "updated_at": (clock() - timedelta(hours=2)).isoformat()})
    host = manager.host_status()
    assert host["stale"] is True and host["running"] is False
    assert manager.request_update("1.1.0")["version"] == "1.1.0"


def test_pending_request_older_than_ten_minutes_is_flagged_stale(tmp_path):
    manager, _, clock, *_ = update_ready(tmp_path)
    write(tmp_path, REQUEST_FILE, {"id": "r", "version": "1.1.0",
                                   "requested_at": (clock() - timedelta(minutes=30)).isoformat()})
    assert manager.pending_request()["stale"] is True


def test_history_is_sanitised_and_bounded(tmp_path):
    manager, *_ = build(tmp_path)
    entries = [{"id": str(i), "to_version": "1.1.0", "outcome": "success", "reason": "r" * 900,
                "secret_field": "must not leak"} for i in range(30)] + ["junk", 5, None]
    write(tmp_path, HISTORY_FILE, entries)
    history = manager.history(limit=20)
    assert len(history) == 20 and "secret_field" not in history[0] and len(history[0]["reason"]) == 500
    write(tmp_path, HISTORY_FILE, {"not": "a list"})
    assert manager.history() == []


def test_helper_files_are_ignored_when_unsafe(tmp_path):
    manager, *_ = build(tmp_path)
    updates = tmp_path / "updates"
    updates.mkdir()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"schema": 1}))
    (updates / HELPER_FILE).symlink_to(target)
    assert manager.helper_available() is False                # symlinks are never followed
    (updates / HELPER_FILE).unlink()
    (updates / HELPER_FILE).write_text("{broken")
    assert manager.helper_available() is False
    (updates / HELPER_FILE).write_text(json.dumps({"schema": 2}))
    assert manager.helper_available() is False
    (updates / HELPER_FILE).write_text(" " * 1_100_000 + json.dumps({"schema": 1}))
    assert manager.helper_available() is False                # oversized files are ignored
    (updates / HELPER_FILE).write_text(json.dumps({"schema": 1}))
    assert manager.helper_available() is True


def test_status_document_has_everything_the_dashboard_needs(tmp_path):
    manager, *_ = update_ready(tmp_path)
    status = manager.check()
    assert set(status) == {"installed", "repository", "state", "latest", "checked_at", "error", "policy",
                           "interval_hours", "helper_available", "blocked_reason", "in_progress",
                           "pending_request", "history", "checks"}
    assert status["blocked_reason"] is None and status["helper_available"] is True
    assert status["checks"][0]["kind"] == "check" and status["repository"] == "o/r"
