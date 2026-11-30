"""Gateway-issued MCP sessions, bound to (actor, server). The upstream session id
is never exposed to clients, so one client cannot replay another's session."""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Session:
    client_id: str
    server: str
    upstream_sid: str | None


class SessionTable:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}

    def create(self, client_id: str, server: str, upstream_sid: str | None) -> str:
        sid = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[sid] = Session(client_id, server, upstream_sid)
        return sid

    def get(self, sid: str, client_id: str, server: str) -> Session | None:
        with self._lock:
            s = self._sessions.get(sid)
        if s is None or s.client_id != client_id or s.server != server:
            return None
        return s

    def delete(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)
