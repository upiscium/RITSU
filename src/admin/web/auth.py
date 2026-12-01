"""Administrator authentication: scrypt passwords, server-side sessions, throttling.

These credentials are separate from client tokens (#23). Passwords are never
logged, echoed or placed on a command line.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MIN_PASSWORD_LENGTH = 12
_MAX_N = 2**20
_DUMMY_SALT = b"\x00" * 16


class CredentialError(Exception):
    pass


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * 1024 * 1024, dklen=32
    )


def hash_password(password: str, n: int = 2**15, r: int = 8, p: int = 1) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${n}${r}${p}${salt.hex()}${_scrypt(password, salt, n, r, p).hex()}"


def verify_hash(stored: str, password: str) -> bool:
    try:
        scheme, n_s, r_s, p_s, salt_h, hash_h = stored.split("$")
        n, r, p = int(n_s), int(r_s), int(p_s)
        if (
            scheme != "scrypt"
            or not 2 <= n <= _MAX_N
            or n & (n - 1)
            or not 1 <= r <= 32
        ):
            return False
        if not 1 <= p <= 16:
            return False
        expected = bytes.fromhex(hash_h)
        actual = _scrypt(password, bytes.fromhex(salt_h), n, r, p)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


class CredentialStore:
    """JSON file ``{user: hash}``, owner-only. Refuses to load a readable-by-others file."""

    def __init__(self, path: Path, scrypt_n: int = 2**15) -> None:
        self._path = path
        self._n = scrypt_n

    def _load(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        mode = stat.S_IMODE(self._path.stat().st_mode)
        if mode & 0o077:
            raise CredentialError(
                "credentials file must not be accessible by group/others"
            )
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()}

    def set_password(self, user: str, password: str) -> None:
        if len(password) < MIN_PASSWORD_LENGTH:
            raise CredentialError(
                f"password must be at least {MIN_PASSWORD_LENGTH} characters"
            )
        users = self._load()
        users[user] = hash_password(password, self._n)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(users, f)
        os.replace(tmp, self._path)

    def verify(self, user: str, password: str) -> bool:
        stored = self._load().get(user)
        if (
            stored is None
        ):  # same work as a real check, so timing does not reveal the user
            verify_hash(hash_password("dummy-password", self._n), password)
            return False
        return verify_hash(stored, password)


class Throttle:
    """Sliding-window failure limiter, applied per source IP and per account."""

    def __init__(
        self,
        clock: Callable[[], float],
        max_failures: int = 5,
        window: float = 900.0,
        max_keys: int = 10_000,
    ) -> None:
        self._clock = clock
        self._max = max_failures
        self._window = window
        self._max_keys = max_keys
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(kind: str, value: str) -> str:
        return kind + ":" + hashlib.sha256(value[:128].encode()).hexdigest()

    def _prune(self, key: str) -> list[float]:
        now = self._clock()
        recent = [t for t in self._fails.get(key, []) if now - t < self._window]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        return recent

    def retry_after(self, keys: list[str]) -> int:
        """Seconds until the next attempt is allowed (0 if allowed)."""
        with self._lock:
            wait = 0.0
            for k in keys:
                recent = self._prune(k)
                if len(recent) >= self._max:
                    wait = max(wait, self._window - (self._clock() - recent[0]))
            return int(wait) + 1 if wait > 0 else 0

    def failure(self, keys: list[str]) -> None:
        with self._lock:
            for k in keys:
                self._fails.setdefault(k, []).append(self._clock())
            while len(self._fails) > self._max_keys:
                self._fails.pop(next(iter(self._fails)))

    def success(self, keys: list[str]) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


@dataclass
class Session:
    user: str
    csrf: str
    ip: str
    created: float
    last_seen: float


class SessionStore:
    def __init__(
        self,
        clock: Callable[[], float],
        idle: float = 1800.0,
        absolute: float = 28800.0,
    ) -> None:
        self._clock = clock
        self._idle = idle
        self._abs = absolute
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, user: str, ip: str) -> tuple[str, Session]:
        sid = secrets.token_urlsafe(32)
        now = self._clock()
        s = Session(user, secrets.token_urlsafe(24), ip, now, now)
        with self._lock:
            self._sessions[sid] = s
        return sid, s

    def get(self, sid: str, ip: str) -> Session | None:
        now = self._clock()
        with self._lock:
            s = self._sessions.get(sid)
            if s is None:
                return None
            expired = now - s.last_seen > self._idle or now - s.created > self._abs
            if expired or s.ip != ip:  # bound to the address that logged in
                if expired:
                    self._sessions.pop(sid, None)
                return None
            s.last_seen = now
            return s

    def delete(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)
