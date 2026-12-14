# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import sqlite3

import pytest

from app import migrations
from app.migrations import LATEST_VERSION, SchemaError, current_version, migrate
from app.store import Store, UPDATE_EVENT_LIMIT

LEGACY_SCHEMA = """
CREATE TABLE runners (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL,
  target_url TEXT NOT NULL, github_runner_id INTEGER,
  container_id TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT, warned_at TEXT,
  last_error TEXT, health_failures INTEGER NOT NULL DEFAULT 0{token});
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE issue_dedupe (fingerprint TEXT PRIMARY KEY, created_at TEXT NOT NULL);
INSERT INTO runners(id,name,scope,target_url,container_id,status,created_at)
  VALUES('r1','runner-r1','repo','https://github.com/a/b','cid','online','2026-01-01T00:00:00+00:00');
INSERT INTO settings VALUES('totp_secret','"JBSWY3DPEHPK3PXP"');
"""


def legacy_database(path, *, with_token_column=True):
    db = sqlite3.connect(path)
    db.executescript(LEGACY_SCHEMA.format(token=", github_token_enc TEXT" if with_token_column else ""))
    db.commit()
    db.close()


def autocommit(path):
    return sqlite3.connect(path, isolation_level=None)


def test_fresh_database_reaches_latest_version(tmp_path):
    Store(tmp_path / "fresh.sqlite3")
    db = autocommit(tmp_path / "fresh.sqlite3")
    assert current_version(db) == LATEST_VERSION
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"runners", "settings", "issue_dedupe", "update_events"} <= tables


def test_legacy_database_is_migrated_without_losing_data(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    legacy_database(path)
    store = Store(path)
    assert store.get_runner("r1")["name"] == "runner-r1"
    assert store.setting("totp_secret") == "JBSWY3DPEHPK3PXP"
    assert current_version(autocommit(path)) == LATEST_VERSION


def test_legacy_database_without_token_column_gains_it(tmp_path):
    path = tmp_path / "old.sqlite3"
    legacy_database(path, with_token_column=False)
    store = Store(path)
    assert "github_token_enc" in store.get_runner("r1")


def test_migration_is_idempotent_and_reports_applied_versions(tmp_path):
    db = autocommit(tmp_path / "x.sqlite3")
    assert migrate(db) == [version for version, _, _ in migrations.MIGRATIONS]
    assert migrate(db) == []
    Store(tmp_path / "x.sqlite3")  # reopening an up-to-date database is a no-op
    assert current_version(db) == LATEST_VERSION


def test_database_from_a_newer_release_is_refused_and_left_untouched(tmp_path):
    path = tmp_path / "future.sqlite3"
    legacy_database(path)
    db = autocommit(path)
    db.execute(f"PRAGMA user_version = {LATEST_VERSION + 1}")
    db.close()
    with pytest.raises(SchemaError, match="newer than this release"):
        Store(path)
    check = autocommit(path)
    tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master")}
    assert current_version(check) == LATEST_VERSION + 1
    assert "runners" in tables and "update_events" not in tables
    assert check.execute("SELECT name FROM runners").fetchone()[0] == "runner-r1"
    check.close()


def test_failed_migration_rolls_back_schema_and_version(tmp_path, monkeypatch):
    def broken(db):
        db.execute("CREATE TABLE half_done (id INTEGER)")
        raise sqlite3.OperationalError("simulated failure")

    monkeypatch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS + ((LATEST_VERSION + 1, "broken", broken),))
    monkeypatch.setattr(migrations, "LATEST_VERSION", LATEST_VERSION + 1)
    db = autocommit(tmp_path / "x.sqlite3")
    with pytest.raises(sqlite3.OperationalError):
        migrate(db)
    assert current_version(db) == LATEST_VERSION
    assert "half_done" not in {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
    assert db.in_transaction is False


def test_update_events_are_recorded_newest_first_and_bounded(tmp_path):
    store = Store(tmp_path / "events.sqlite3")
    for index in range(UPDATE_EVENT_LIMIT + 25):
        store.add_update_event("check", "up_to_date", installed="1.0.0", latest="1.0.0", detail=f"n{index}")
    events = store.recent_update_events(limit=500)
    assert len(events) == UPDATE_EVENT_LIMIT
    assert events[0]["detail"] == f"n{UPDATE_EVENT_LIMIT + 24}"
    assert store.recent_update_events(limit=3)[2]["detail"] == f"n{UPDATE_EVENT_LIMIT + 22}"


def test_update_event_detail_is_truncated(tmp_path):
    store = Store(tmp_path / "events.sqlite3")
    store.add_update_event("check", "failed", detail="x" * 5000)
    assert len(store.recent_update_events(1)[0]["detail"]) == 500
