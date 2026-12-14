# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Application-side Update Manager: release detection, policy, status and audit history.

The web process never installs anything. It checks GitHub Releases, applies the configured
policy and, on an explicit administrator action (or the opt-in automatic policy), drops a small
request file in the shared data directory. A separate root-owned host updater
(scripts/updater.py, started by a systemd path unit) re-validates that request against the
release server and performs backup, verification, deployment, health checking and rollback.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from app.config import UPDATE_INTERVAL_RANGE, UPDATE_POLICIES
from app.notifications import send_email
from app.version import VersionError, parse_version, select_latest

log = logging.getLogger(__name__)

REQUEST_FILE = "request.json"
STATUS_FILE = "status.json"
HISTORY_FILE = "history.json"
HELPER_FILE = "helper.json"
STALE_STATUS = timedelta(minutes=45)
STALE_REQUEST = timedelta(minutes=10)
FAILED_CHECK_RETRY = timedelta(hours=1)
AUTO_RETRY = timedelta(hours=1)
FAILURE_OUTCOMES = frozenset({"failed", "rolled_back", "rollback_failed"})
HISTORY_FIELDS = ("id", "started_at", "finished_at", "from_version", "to_version", "source",
                  "outcome", "reason", "log")
HELPER_MESSAGE = ("The host update helper is not installed. Run "
                  "'sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py install-helper' on the server.")
MAX_JSON_BYTES = 1_000_000


class UpdateError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class ReleaseCheckError(RuntimeError):
    pass


class RateLimited(ReleaseCheckError):
    pass


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_time(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def fetch_releases(repository, api_url, etag=None, get=requests.get, timeout=10, now=None):
    """Return (releases, etag, not_modified). Raises ReleaseCheckError on any failure."""
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "selfhosted-runner-kit-update-manager"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        response = get(f"{api_url}/repos/{repository}/releases", params={"per_page": 100},
                       headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise ReleaseCheckError(f"Could not reach the release server: {str(exc)[:200]}") from exc
    status = response.status_code
    if status == 304:
        return None, etag, True
    if status in (403, 429):
        remaining = response.headers.get("X-RateLimit-Remaining")
        retry_after = response.headers.get("Retry-After")
        if status == 429 or remaining == "0" or retry_after:
            raise RateLimited("GitHub API rate limit reached" + _rate_limit_hint(response.headers, now))
        raise ReleaseCheckError("GitHub denied access to the release list (HTTP 403).")
    if status == 404:
        raise ReleaseCheckError("The release repository was not found or is not public (HTTP 404).")
    if status >= 500:
        raise ReleaseCheckError(f"The release server returned an error (HTTP {status}).")
    if status != 200:
        raise ReleaseCheckError(f"Unexpected response from the release server (HTTP {status}).")
    try:
        payload = response.json()
    except ValueError as exc:
        raise ReleaseCheckError("The release server returned invalid JSON.") from exc
    if not isinstance(payload, list):
        raise ReleaseCheckError("The release server returned an unexpected payload.")
    return payload, response.headers.get("ETag"), False


def _rate_limit_hint(headers, now=None):
    current = now or datetime.now(timezone.utc)
    try:
        if headers.get("Retry-After"):
            return "; retry after " + _iso(current + timedelta(seconds=int(headers["Retry-After"])))
        if headers.get("X-RateLimit-Reset"):
            return "; retry after " + _iso(datetime.fromtimestamp(int(headers["X-RateLimit-Reset"]), timezone.utc))
    except (ValueError, OverflowError, OSError):
        pass
    return "."


def summarize_release(release, version):
    url = release.get("html_url")
    body = release.get("body")
    published = release.get("published_at")
    return {"version": str(version), "tag": release["tag_name"],
            "name": str(release.get("name") or release["tag_name"])[:200],
            "published_at": published if isinstance(published, str) else None,
            "url": url if isinstance(url, str) and url.startswith("https://") else None,
            "notes": body[:2000] if isinstance(body, str) else ""}


class UpdateManager:
    def __init__(self, store, *, repository, api_url, installed, updates_dir,
                 default_policy="manual", default_interval=24, fetch=fetch_releases,
                 notify=send_email, now=None):
        self.store = store
        self.repository = repository
        self.api_url = api_url
        self.installed = installed
        self.dir = Path(updates_dir)
        self.default_policy = default_policy
        self.default_interval = default_interval
        self.fetch = fetch
        self.notify = notify
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()

    # --- configuration -------------------------------------------------------------------
    def policy(self):
        value = self.store.setting("update_policy", self.default_policy)
        return value if value in UPDATE_POLICIES else self.default_policy

    def interval_hours(self):
        value = self.store.setting("update_interval_hours", self.default_interval)
        low, high = UPDATE_INTERVAL_RANGE
        return value if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high \
            else self.default_interval

    def configure(self, policy, interval_hours, confirm_automatic=False):
        low, high = UPDATE_INTERVAL_RANGE
        if policy not in UPDATE_POLICIES:
            raise UpdateError("Unknown update policy.")
        if not low <= interval_hours <= high:
            raise UpdateError(f"The check interval must be between {low} and {high} hours.")
        if policy == "automatic" and self.policy() != "automatic" and not confirm_automatic:
            raise UpdateError("Automatic installation must be confirmed explicitly.")
        self.store.set_setting("update_policy", policy)
        self.store.set_setting("update_interval_hours", interval_hours)
        self.store.add_update_event("settings", policy, installed=str(self.installed),
                                    detail=f"check interval {interval_hours}h")

    # --- release checks ------------------------------------------------------------------
    def _state(self):
        state = self.store.setting("update_state", {})
        return state if isinstance(state, dict) else {}

    def classify(self, state=None):
        state = self._state() if state is None else state
        if not state.get("checked_at"):
            return "unchecked"
        if not state.get("ok"):
            return "check_failed"
        latest = state.get("latest")
        if not latest:
            return "no_releases"
        try:
            return "update_available" if parse_version(latest["version"]) > self.installed.parsed else "up_to_date"
        except (VersionError, KeyError, TypeError):
            return "check_failed"

    def due(self):
        state = self._state()
        checked = _parse_time(state.get("checked_at"))
        if checked is None:
            return True
        wait = timedelta(hours=self.interval_hours())
        if not state.get("ok"):
            wait = min(wait, FAILED_CHECK_RETRY)
        return self.now() - checked >= wait

    def check(self, source="manual"):
        """Query GitHub Releases. Never raises: failures are recorded and reported in the status."""
        with self._lock:
            state = self._state()
            now = self.now()
            try:
                releases, etag, not_modified = self.fetch(self.repository, self.api_url, state.get("etag"))
                if not_modified:
                    # The ETag is only stored together with the result of the last successful
                    # check, so a 304 is answered from exactly that cached result.
                    if not state.get("etag"):
                        raise ReleaseCheckError("The release server reported no change but no result is cached.")
                    latest, skipped = state.get("latest"), state.get("skipped", 0)
                else:
                    release, version, skipped = select_latest(releases)
                    latest = summarize_release(release, version) if release else None
                state = {**state, "checked_at": _iso(now), "ok": True, "error": None, "latest": latest,
                         "etag": etag, "skipped": skipped}
            except ReleaseCheckError as exc:
                state = {**state, "checked_at": _iso(now), "ok": False, "error": str(exc)}
            except Exception:
                log.exception("Unexpected failure while checking for updates")
                state = {**state, "checked_at": _iso(now), "ok": False,
                         "error": "Unexpected error while checking for updates; see the application log."}
            self.store.set_setting("update_state", state)
            classification = self.classify(state)
            latest = (state.get("latest") or {}).get("version")
            detail = f"source={source}" + (f"; {state['error']}" if state.get("error") else "")
            if state.get("ok") and state.get("skipped"):
                detail += f"; {state['skipped']} stable release(s) ignored: missing verifiable artifacts"
            self.store.add_update_event("check", "failed" if classification == "check_failed" else classification,
                                        installed=str(self.installed), latest=latest, detail=detail)
            return self.status()

    # --- host helper files ---------------------------------------------------------------
    def _read_json(self, name):
        path = self.dir / name
        try:
            if path.is_symlink() or path.stat().st_size > MAX_JSON_BYTES:
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def helper_available(self):
        data = self._read_json(HELPER_FILE)
        return isinstance(data, dict) and data.get("schema") == 1

    def host_status(self):
        data = self._read_json(STATUS_FILE)
        if not isinstance(data, dict):
            return None
        updated = _parse_time(data.get("updated_at"))
        running = data.get("state") == "running"
        stale = bool(running and (updated is None or self.now() - updated > STALE_STATUS))
        result = {key: data.get(key) for key in ("state", "phase", "target", "from", "started_at",
                                                 "updated_at", "request_id")}
        return {**result, "running": running and not stale, "stale": stale}

    def history(self, limit=20):
        data = self._read_json(HISTORY_FILE)
        if not isinstance(data, list):
            return []
        entries = [{key: (str(item[key])[:500] if item.get(key) is not None else None) for key in HISTORY_FIELDS}
                   for item in data if isinstance(item, dict)]
        return entries[:limit]

    def pending_request(self):
        data = self._read_json(REQUEST_FILE)
        if not isinstance(data, dict):
            return None
        requested = _parse_time(data.get("requested_at"))
        stale = requested is None or self.now() - requested > STALE_REQUEST
        return {"id": data.get("id"), "version": data.get("version"),
                "requested_at": data.get("requested_at"), "requested_by": data.get("requested_by"),
                "stale": stale}

    # --- requesting an update ------------------------------------------------------------
    def blocked_reason(self, classification=None):
        classification = classification or self.classify()
        if classification != "update_available":
            return "No update is available."
        if not self.helper_available():
            return HELPER_MESSAGE
        host = self.host_status()
        if host and host["running"]:
            return "An update is already running."
        if self.pending_request():
            return "An update request is waiting for the host helper."
        return None

    def request_update(self, version, source="admin"):
        with self._lock:
            if not self.helper_available():
                raise UpdateError(HELPER_MESSAGE, 409)
            host = self.host_status()
            if host and host["running"]:
                raise UpdateError("An update is already running.", 409)
            if self.pending_request():
                raise UpdateError("An update request is already waiting for the host helper.", 409)
            try:
                wanted = parse_version(version, allow_v_prefix=True)
            except VersionError as exc:
                raise UpdateError(str(exc)) from exc
            status = self.check(source="pre-update")
            if status["state"] == "check_failed":
                raise UpdateError("Cannot verify the latest release: " + str(status["error"]), 502)
            if status["state"] != "update_available":
                raise UpdateError("The installation is already up to date.", 409)
            latest = status["latest"]["version"]
            if wanted != parse_version(latest):
                raise UpdateError(f"Release {latest} is now the latest; review it before updating.", 409)
            payload = {"schema": 1, "id": uuid.uuid4().hex, "version": latest,
                       "requested_at": _iso(self.now()), "requested_by": source}
            self._write_request(payload)
            self.store.add_update_event("request", "requested", installed=str(self.installed),
                                        latest=latest, detail=f"source={source}")
            return payload

    def _write_request(self, payload):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f".request.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        try:
            # Hard-linking publishes the complete file atomically and fails if one already exists,
            # so the host helper can never observe a partial request or a double request.
            os.link(tmp, self.dir / REQUEST_FILE)
        except FileExistsError as exc:
            raise UpdateError("An update request is already waiting for the host helper.", 409) from exc
        finally:
            tmp.unlink(missing_ok=True)

    def cancel_request(self):
        try:
            (self.dir / REQUEST_FILE).unlink()
        except FileNotFoundError:
            return False
        self.store.add_update_event("request", "cancelled", installed=str(self.installed))
        return True

    # --- scheduler -----------------------------------------------------------------------
    def tick(self):
        policy = self.policy()
        if policy == "manual":
            return
        if self.due():
            self.check(source="scheduled")
            self._notify_available()
        if policy == "automatic":
            self._auto_install()

    def _notify_available(self):
        state = self._state()
        if self.classify(state) != "update_available":
            return
        latest = state["latest"]
        if state.get("notified_version") == latest["version"]:
            return
        lines = [f"Runner Kit {latest['version']} is available (installed: {self.installed}).",
                 f"Release notes: {latest.get('url') or 'see the GitHub releases page'}", ""]
        if self.policy() == "automatic" and not self.installed.development:
            lines.append("The automatic update policy will install it shortly.")
        else:
            lines.append("Open the dashboard and choose Update now to install it.")
        try:
            self.notify("Runner Kit update available: " + latest["version"], "\n".join(lines))
        except Exception:
            log.exception("Update notification could not be delivered; it will be retried at the next check")
            return
        self.store.set_setting("update_state", {**self._state(), "notified_version": latest["version"]})

    def _auto_install(self):
        if self.installed.development:
            return  # never replace an unreleased development build unattended
        state = self._state()
        classification = self.classify(state)
        if self.blocked_reason(classification):
            return
        latest = state["latest"]["version"]
        if any(item["to_version"] == latest and item["outcome"] in FAILURE_OUTCOMES for item in self.history(50)):
            return  # a failed release is never retried automatically; the administrator decides
        attempt = state.get("auto_attempt") or {}
        attempted = _parse_time(attempt.get("at"))
        if attempt.get("version") == latest and attempted and self.now() - attempted < AUTO_RETRY:
            return
        self.store.set_setting("update_state", {**state, "auto_attempt": {"version": latest, "at": _iso(self.now())}})
        try:
            self.request_update(latest, source="automatic")
        except UpdateError as exc:
            log.warning("Automatic update to %s was not requested: %s", latest, exc)

    # --- status --------------------------------------------------------------------------
    def status(self):
        state = self._state()
        classification = self.classify(state)
        history = self.history()
        return {
            "installed": {"version": str(self.installed), "development": self.installed.development},
            "repository": self.repository,
            "state": classification,
            "latest": state.get("latest"),
            "checked_at": state.get("checked_at"),
            "error": state.get("error"),
            "policy": self.policy(),
            "interval_hours": self.interval_hours(),
            "helper_available": self.helper_available(),
            "blocked_reason": self.blocked_reason(classification),
            "in_progress": self.host_status(),
            "pending_request": self.pending_request(),
            "history": history,
            "checks": self.store.recent_update_events(15),
        }
