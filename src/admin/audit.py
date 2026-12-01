"""Admin audit log (JSON Lines, owner-only). Only whitelisted fields can be written,
so passwords, tokens and .env values cannot end up here."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

FIELDS = frozenset(
    {
        "ts",
        "event",
        "stack",
        "services",
        "version",
        "actor",
        "changed_keys",
        "result",
        "reason",
        "user",
        "source_ip",
        "server",
        "tool",
        "client_id",
        "token_id",
        "effect",
        "count",
        "rule_id",
    }
)


class AuditError(Exception):
    pass


class AuditLog:
    def __init__(
        self,
        directory: Path,
        retention_days: int = 365,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dir = directory
        self._retention = retention_days
        self._now = now
        self._lock = threading.Lock()
        self._pruned = ""
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def __call__(self, record: dict[str, Any]) -> None:
        self.write(record)

    def write(self, record: dict[str, Any]) -> None:
        extra = set(record) - FIELDS
        if extra:
            raise ValueError(f"fields not allowed in admin audit: {sorted(extra)}")
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        line = json.dumps(
            {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), **record}, sort_keys=True
        )
        try:
            with self._lock:
                if day != self._pruned:
                    cutoff = (now - timedelta(days=self._retention)).strftime(
                        "%Y-%m-%d"
                    )
                    for p in self._dir.glob("admin-*.jsonl"):
                        if p.stem[len("admin-") :] < cutoff:
                            p.unlink(missing_ok=True)
                    self._pruned = day
                fd = os.open(
                    self._dir / f"admin-{day}.jsonl",
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                    0o600,
                )
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError as exc:
            raise AuditError(str(exc)) from exc
