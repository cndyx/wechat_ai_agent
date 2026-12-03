from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS inbox (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', error TEXT);
          CREATE TABLE IF NOT EXISTS sessions (source TEXT PRIMARY KEY, native_id TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS outbox (
            id TEXT PRIMARY KEY, event_id TEXT NOT NULL, route TEXT NOT NULL, text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            due REAL NOT NULL DEFAULT 0, error TEXT);
          CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        with self.db:
            self.db.execute("UPDATE inbox SET status='pending' WHERE status='processing'")
            # A process may have died after the server accepted the message.
            self.db.execute("UPDATE outbox SET status='unknown',error='interrupted_during_send' WHERE status='sending'")

    def ensure_account(self, account: str):
        with self.lock, self.db:
            row = self.db.execute("SELECT value FROM metadata WHERE key='account'").fetchone()
            if row and row[0] != account:
                raise ValueError("A relay state directory cannot be reused for a different account")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('account', ?)", (account,))

    def enqueue(self, event_id: str, source: str, payload: dict):
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO inbox(id,source,payload) VALUES (?,?,?)",
                            (event_id, source, json.dumps(payload, ensure_ascii=False)))

    def next_inbox(self):
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM inbox WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE inbox SET status='processing' WHERE id=?", (row["id"],))
            return dict(row) if row else None

    def finish(self, event: dict, route: str, chunks: list[str], error: str | None = None):
        with self.lock, self.db:
            for index, text in enumerate(chunks):
                self.db.execute("INSERT OR IGNORE INTO outbox(id,event_id,route,text) VALUES (?,?,?,?)",
                                (f"{event['id']}:{index}", event["id"], route, text))
            self.db.execute("UPDATE inbox SET status='done',error=? WHERE id=?", (error, event["id"]))

    def native(self, source: str):
        with self.lock:
            row = self.db.execute("SELECT native_id FROM sessions WHERE source=?", (source,)).fetchone()
            return row[0] if row else None

    def bind(self, source: str, native_id: str):
        with self.lock, self.db:
            self.db.execute("INSERT INTO sessions VALUES (?,?) ON CONFLICT(source) DO UPDATE SET native_id=excluded.native_id", (source, native_id))

    def next_outbox(self):
        with self.lock, self.db:
            now = time.time()
            last = self.db.execute("SELECT value FROM state WHERE key='last_send'").fetchone()
            if last and now - last[0] < 3.2:
                return None
            row = self.db.execute("SELECT * FROM outbox WHERE status='pending' AND due<=? ORDER BY rowid LIMIT 1", (now,)).fetchone()
            if not row:
                return None
            self.db.execute("UPDATE outbox SET status='sending', attempts=attempts+1 WHERE id=?", (row["id"],))
            self.db.execute("INSERT INTO state VALUES ('last_send',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
            result = dict(row)
            result["attempts"] += 1
            return result

    def delivery(self, item: dict, status: str, error: str | None = None):
        with self.lock, self.db:
            self.db.execute("UPDATE outbox SET status=?,error=?,due=? WHERE id=?",
                            (status, error, time.time() + 60, item["id"]))

    def counts(self):
        with self.lock:
            return {table: dict(self.db.execute(f"SELECT status,COUNT(*) FROM {table} GROUP BY status"))
                    for table in ("inbox", "outbox")}

    def close(self):
        self.db.close()
