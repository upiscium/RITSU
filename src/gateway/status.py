"""Gateway status file: the gateway writes, the admin plane reads.

The two run as different processes (and users), so the gateway publishes the state
of its upstreams atomically to a small JSON file instead of opening a management
port. It contains counters and error kinds only: no URLs, tokens or request data.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


class StatusWriter:
    def __init__(
        self,
        source: Callable[[], dict[str, dict[str, Any]]],
        path: Path,
        interval: float = 5.0,
        clock: Callable[[], float] = time.time,
        gid: int | None = None,
        mode: int = 0o640,
    ) -> None:
        self._source = source
        self._path = path
        self._interval = interval
        self._clock = clock
        self._gid = gid
        self._mode = mode
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def write_once(self) -> None:
        doc = {"generated_at": self._clock(), "upstreams": self._source()}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=self._path.name + ".")
        try:
            if self._gid is not None:
                os.fchown(fd, -1, self._gid)
            os.fchmod(fd, self._mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            os.replace(tmp, self._path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self._interval):
                try:
                    self.write_once()
                except OSError:
                    pass  # status is best-effort; the admin plane shows it as stale

        self.write_once()
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
