"""SQLite store (stdlib). Connections are opened per operation, never cached, so
revocation takes effect on the very next request without a restart."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from src.admin.perms import SharedAccess, file_perms

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
  client_id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS tokens (
  token_id TEXT PRIMARY KEY,
  client_id TEXT NOT NULL REFERENCES clients(client_id),
  secret_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS publications (
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  tool_hash TEXT NOT NULL,
  approved_at TEXT NOT NULL,
  PRIMARY KEY (server, tool)
);
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id TEXT NOT NULL REFERENCES clients(client_id),
  server TEXT NOT NULL,
  tool TEXT NOT NULL,
  effect TEXT NOT NULL CHECK (effect IN ('allow', 'deny')),
  UNIQUE (client_id, server, tool, effect)
);
"""


class StoreUnavailable(Exception):
    pass


class Store:
    """``read_only`` opens the file with SQLite's ``mode=ro``: it never creates the file,
    never touches the schema and cannot write (used by the gateway)."""

    def __init__(
        self,
        path: Path,
        read_only: bool = False,
        shared: SharedAccess | None = None,
    ) -> None:
        self.path = path
        self.read_only = read_only
        if read_only:
            if not path.is_file():
                raise StoreUnavailable("auth database not found")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        mode, gid = file_perms(shared, 0o600)
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, mode))
        if gid is not None:  # readable by the gateway's group (it opens this read-only)
            os.chown(path, -1, gid)
            os.chmod(path, mode)
        with self.connect() as db:
            db.executescript(SCHEMA)
            # The former "kind" column is gone (it was never used for a decision).
            cols = {r["name"] for r in db.execute("PRAGMA table_info(clients)")}
            if "kind" in cols:
                db.execute("ALTER TABLE clients DROP COLUMN kind")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            uri = "file:" + quote(str(self.path)) + "?mode=ro"
            db = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            db = sqlite3.connect(self.path, timeout=5.0)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:  # commit or roll back
                yield db
        finally:
            db.close()
