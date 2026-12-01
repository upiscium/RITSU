"""Gateway-issued MCP sessions, bound to (actor, server). The upstream session id
is never exposed to clients, so one client cannot replay another's session.

Sessions expire when idle and the table is bounded, so a client that opens a new
session for every call (and never sends DELETE) cannot grow the gateway without
limit. A dropped session answers 404 and the client simply initializes again.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Session:
    client_id: str
    server: str
    upstream_sid: str | None


class SessionTable:
    def __init__(
        self,
        idle: float = 1800.0,
        max_sessions: int = 10_000,
        max_per_client: int = 1_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle = idle
        self._max = max_sessions
        self._max_per_client = max_per_client
        self._clock = clock
        self._lock = threading.Lock()
        # Ordered from least to most recently used.
        self._sessions: OrderedDict[str, tuple[Session, float]] = OrderedDict()
        self._count: dict[str, int] = {}

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def _drop(self, sid: str) -> None:
        entry = self._sessions.pop(sid, None)
        if entry is not None:
            cid = entry[0].client_id
            self._count[cid] -= 1
            if not self._count[cid]:
                del self._count[cid]

    def _purge_idle(self, now: float) -> None:
        while self._sessions:
            sid, (_, seen) = next(iter(self._sessions.items()))
            if now - seen <= self._idle:
                break  # least recently used is still fresh, so all are
            self._drop(sid)

    def create(self, client_id: str, server: str, upstream_sid: str | None) -> str:
        sid = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            self._purge_idle(now)
            if self._count.get(client_id, 0) >= self._max_per_client:
                # One client cannot push out the sessions of the others.
                oldest = next(
                    k
                    for k, (s, _) in self._sessions.items()
                    if s.client_id == client_id
                )
                self._drop(oldest)
            while len(self._sessions) >= self._max:
                self._drop(next(iter(self._sessions)))
            self._sessions[sid] = (Session(client_id, server, upstream_sid), now)
            self._count[client_id] = self._count.get(client_id, 0) + 1
        return sid

    def get(self, sid: str, client_id: str, server: str) -> Session | None:
        now = self._clock()
        with self._lock:
            entry = self._sessions.get(sid)
            if entry is None:
                return None
            session, seen = entry
            if now - seen > self._idle:
                self._drop(sid)
                return None
            if session.client_id != client_id or session.server != server:
                return None
            self._sessions[sid] = (session, now)
            self._sessions.move_to_end(sid)
            return session

    def delete(self, sid: str) -> None:
        with self._lock:
            self._drop(sid)
