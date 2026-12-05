"""Access log (JSON Lines). Only whitelisted fields can be written, so tool
arguments, results, tokens and Authorization headers cannot end up in the log."""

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
        "request_id",
        "phase",
        "client_id",
        "token_id",
        "server",
        "method",
        "tool",
        "source_ip",
        "https",
        "identity",
        "outcome",
        "http_status",
        "duration_ms",
    }
)


class AccessLogError(Exception):
    pass


class AccessLog:
    def __init__(
        self,
        directory: Path,
        retention_days: int = 90,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dir = directory
        self._retention = retention_days
        self._now = now
        self._lock = threading.Lock()
        self._pruned_day = ""
        directory.mkdir(parents=True, exist_ok=True)

    def write(self, record: dict[str, Any]) -> None:
        extra = set(record) - FIELDS
        if extra:
            raise ValueError(f"fields not allowed in access log: {sorted(extra)}")
        now = self._now()
        day = now.strftime("%Y-%m-%d")
        line = json.dumps(
            {"ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), **record}, sort_keys=True
        )
        try:
            with self._lock:
                self._prune(now, day)
                fd = os.open(
                    self._dir / f"access-{day}.jsonl",
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                    0o600,
                )
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError as exc:
            raise AccessLogError(str(exc)) from exc

    def _prune(self, now: datetime, day: str) -> None:
        if day == self._pruned_day:
            return
        cutoff = (now - timedelta(days=self._retention)).strftime("%Y-%m-%d")
        for p in self._dir.glob("access-*.jsonl"):
            if p.stem[len("access-") :] < cutoff:
                p.unlink(missing_ok=True)
        self._pruned_day = day
