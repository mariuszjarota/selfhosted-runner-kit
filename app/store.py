# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.migrations import migrate

UPDATE_EVENT_LIMIT = 200


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def init(self):
        # Autocommit connection: migrations manage their own explicit transactions.
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            migrate(db)
        finally:
            db.close()

    def add_runner(self, item):
        with self.connect() as db:
            db.execute("""INSERT INTO runners
            (id,name,scope,target_url,github_runner_id,container_id,status,created_at,expires_at,github_token_enc)
            VALUES (:id,:name,:scope,:target_url,:github_runner_id,:container_id,:status,:created_at,:expires_at,:github_token_enc)""", item)

    def list_runners(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM runners ORDER BY created_at DESC")]

    def get_runner(self, runner_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM runners WHERE id=?", (runner_id,)).fetchone()
            return dict(row) if row else None

    def update_runner(self, runner_id, **fields):
        allowed = {"status", "expires_at", "warned_at", "last_error", "health_failures", "github_runner_id"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if updates:
            sql = ", ".join(f"{key}=?" for key in updates)
            with self.connect() as db:
                db.execute(f"UPDATE runners SET {sql} WHERE id=?", (*updates.values(), runner_id))

    def delete_runner(self, runner_id):
        with self.connect() as db:
            db.execute("DELETE FROM runners WHERE id=?", (runner_id,))

    def setting(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row["value"]) if row else default

    def set_setting(self, key, value):
        with self.connect() as db:
            db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, json.dumps(value)))

    def add_update_event(self, kind, outcome, installed=None, latest=None, detail=None):
        with self.connect() as db:
            db.execute("INSERT INTO update_events(at,kind,outcome,installed,latest,detail) VALUES(?,?,?,?,?,?)",
                       (datetime.now(timezone.utc).isoformat(), kind, outcome, installed, latest,
                        None if detail is None else str(detail)[:500]))
            db.execute("DELETE FROM update_events WHERE id <= "
                       "(SELECT MAX(id) FROM update_events) - ?", (UPDATE_EVENT_LIMIT,))

    def recent_update_events(self, limit=20):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT at,kind,outcome,installed,latest,detail FROM update_events ORDER BY id DESC LIMIT ?",
                (int(limit),))]

    def issue_seen(self, fingerprint, hours=24):
        with self.connect() as db:
            row = db.execute("SELECT created_at FROM issue_dedupe WHERE fingerprint=?", (fingerprint,)).fetchone()
            if row:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"])
                if age.total_seconds() < hours * 3600:
                    return True
            db.execute("INSERT OR REPLACE INTO issue_dedupe VALUES(?,?)",
                       (fingerprint, datetime.now(timezone.utc).isoformat()))
            return False
