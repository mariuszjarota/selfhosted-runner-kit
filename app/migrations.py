# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
"""Explicit, versioned SQLite schema migrations tracked with PRAGMA user_version.

Rules for adding a migration: append a new (version, description, function) entry with the
next integer, never edit or reorder an existing one, and execute statements one at a time
with db.execute (executescript would commit the surrounding transaction). Each migration runs
inside its own transaction together with its version bump, so a failure leaves the database
at the previous, consistent version.
"""
from __future__ import annotations

import logging
import sqlite3

log = logging.getLogger(__name__)


class SchemaError(RuntimeError):
    pass


def _baseline(db: sqlite3.Connection) -> None:
    """Schema of every release before the Update Manager; idempotent for existing databases."""
    db.execute("""CREATE TABLE IF NOT EXISTS runners (
      id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL,
      target_url TEXT NOT NULL, github_runner_id INTEGER,
      container_id TEXT NOT NULL, status TEXT NOT NULL,
      created_at TEXT NOT NULL, expires_at TEXT, warned_at TEXT,
      last_error TEXT, health_failures INTEGER NOT NULL DEFAULT 0,
      github_token_enc TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS issue_dedupe (fingerprint TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
    columns = {row[1] for row in db.execute("PRAGMA table_info(runners)")}
    if "github_token_enc" not in columns:
        db.execute("ALTER TABLE runners ADD COLUMN github_token_enc TEXT")


def _update_events(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS update_events (
      id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL,
      outcome TEXT NOT NULL, installed TEXT, latest TEXT, detail TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS update_events_at ON update_events(id DESC)")


MIGRATIONS = (
    (1, "baseline schema", _baseline),
    (2, "update check and request history", _update_events),
)
LATEST_VERSION = MIGRATIONS[-1][0]


def current_version(db: sqlite3.Connection) -> int:
    return int(db.execute("PRAGMA user_version").fetchone()[0])


def migrate(db: sqlite3.Connection) -> list[int]:
    """Apply every pending migration; refuse a database written by a newer release.

    The connection must be in autocommit mode (isolation_level=None) so that the explicit
    transactions below are the only ones. Returns the list of applied versions.
    """
    current = current_version(db)
    if current > LATEST_VERSION:
        raise SchemaError(
            f"Database schema version {current} is newer than this release supports "
            f"({LATEST_VERSION}). Install a newer release or restore a backup taken before "
            "the failed update; the database was not modified.")
    applied = []
    for version, description, apply in MIGRATIONS:
        if version <= current:
            continue
        db.execute("BEGIN IMMEDIATE")
        try:
            apply(db)
            db.execute(f"PRAGMA user_version = {int(version)}")
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        log.info("Applied database migration %s: %s", version, description)
        applied.append(version)
    return applied
