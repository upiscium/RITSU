"""AuthService: accounts, tokens, tool publication (layer 1), client rules (layer 2)."""

from __future__ import annotations

import hmac
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.admin.perms import SharedAccess
from src.mcp_catalog.snapshot import CatalogSnapshot, ToolEntry

from .store import Store
from .tokens import hash_secret, new_token, parse_token

MAX_ACTIVE_TOKENS = 2
WILDCARD = "*"
_CLIENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# Decision reason codes (never contain secrets).
OK = "ok"
UNPUBLISHED = "unpublished"
NO_ALLOW = "no_allow"
DENIED = "denied"
NO_CATALOG = "no_catalog"


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Actor:
    client_id: str
    token_id: str


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str


@dataclass(frozen=True)
class Rule:
    id: int
    client_id: str
    server: str
    tool: str
    effect: str


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class AuthService:
    def __init__(
        self,
        db_path: Path,
        now: Callable[[], str] = _now,
        oplog: Callable[[dict[str, Any]], None] | None = None,
        read_only: bool = False,
        shared: SharedAccess | None = None,
    ) -> None:
        self._store = Store(db_path, read_only, shared)
        self._now = now
        self._oplog = oplog or (lambda event: None)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            with self._store.connect() as db:
                yield db
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc).lower():
                raise AuthError("auth database is read-only") from None
            raise

    def _log(self, event: str, **fields: str) -> None:
        # Operation log: ids and codes only. Token values never reach here.
        self._oplog({"event": event, "at": self._now(), **fields})

    # -- accounts -------------------------------------------------------
    def create_client(self, client_id: str, display_name: str) -> None:
        if not _CLIENT_RE.fullmatch(client_id):
            raise AuthError(f"invalid client_id: {client_id!r}")
        with self._connect() as db:
            if db.execute(
                "SELECT 1 FROM clients WHERE client_id=?", (client_id,)
            ).fetchone():
                raise AuthError(f"client exists: {client_id}")
            db.execute(
                "INSERT INTO clients(client_id, display_name) VALUES (?,?)",
                (client_id, display_name),
            )
        self._log("client_created", client_id=client_id)

    def delete_client(self, client_id: str) -> None:
        """Remove the client with its tokens and rules; its tokens stop working at once."""
        with self._connect() as db:
            if not db.execute(
                "SELECT 1 FROM clients WHERE client_id=?", (client_id,)
            ).fetchone():
                raise AuthError(f"unknown client: {client_id}")
            db.execute("DELETE FROM rules WHERE client_id=?", (client_id,))
            db.execute("DELETE FROM tokens WHERE client_id=?", (client_id,))
            db.execute("DELETE FROM clients WHERE client_id=?", (client_id,))
        self._log("client_deleted", client_id=client_id)

    def set_enabled(self, client_id: str, enabled: bool) -> None:
        with self._connect() as db:
            cur = db.execute(
                "UPDATE clients SET enabled=? WHERE client_id=?",
                (int(enabled), client_id),
            )
            if cur.rowcount == 0:
                raise AuthError(f"unknown client: {client_id}")
        self._log(
            "client_enabled" if enabled else "client_disabled", client_id=client_id
        )

    def list_clients(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            return [
                dict(r) for r in db.execute("SELECT * FROM clients ORDER BY client_id")
            ]

    def list_tokens(self, client_id: str) -> list[dict[str, Any]]:
        """Token metadata only (never the secret or its hash)."""
        with self._connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT token_id, created_at, expires_at, revoked_at FROM tokens "
                    "WHERE client_id=? ORDER BY rowid",  # insertion order
                    (client_id,),
                )
            ]

    # -- tokens ---------------------------------------------------------
    def _active_count(self, db: Any, client_id: str) -> int:
        row = db.execute(
            "SELECT COUNT(*) FROM tokens WHERE client_id=? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (client_id, self._now()),
        ).fetchone()
        return int(row[0])

    def issue_token(
        self, client_id: str, expires_at: str | None = None
    ) -> tuple[str, str]:
        """Return (token_id, plaintext). The plaintext is not stored anywhere."""
        with self._connect() as db:
            if not db.execute(
                "SELECT 1 FROM clients WHERE client_id=?", (client_id,)
            ).fetchone():
                raise AuthError(f"unknown client: {client_id}")
            if self._active_count(db, client_id) >= MAX_ACTIVE_TOKENS:
                raise AuthError(
                    f"{client_id} already has {MAX_ACTIVE_TOKENS} active tokens; revoke one first"
                )
            token_id, plaintext, digest = new_token()
            db.execute(
                "INSERT INTO tokens(token_id, client_id, secret_hash, created_at, expires_at) "
                "VALUES (?,?,?,?,?)",
                (token_id, client_id, digest, self._now(), expires_at),
            )
        self._log("token_issued", client_id=client_id, token_id=token_id)
        return token_id, plaintext

    def revoke_token(self, token_id: str) -> None:
        with self._connect() as db:
            row = db.execute(
                "SELECT client_id FROM tokens WHERE token_id=?", (token_id,)
            ).fetchone()
            if row is None:
                raise AuthError(f"unknown token: {token_id}")
            db.execute(
                "UPDATE tokens SET revoked_at=? WHERE token_id=? AND revoked_at IS NULL",
                (self._now(), token_id),
            )
        self._log("token_revoked", client_id=row["client_id"], token_id=token_id)

    def revoke_all(self, client_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE tokens SET revoked_at=? WHERE client_id=? AND revoked_at IS NULL",
                (self._now(), client_id),
            )
        self._log("tokens_revoked_all", client_id=client_id)

    def authenticate(self, token: str) -> Actor | None:
        """Look the token up in the store on every call (no cache: AC-CL-02)."""
        parsed = parse_token(token)
        if parsed is None:
            return None
        token_id, secret = parsed
        presented = hash_secret(secret)
        try:
            with self._connect() as db:
                row = db.execute(
                    "SELECT t.client_id, t.secret_hash, t.expires_at, t.revoked_at, c.enabled "
                    "FROM tokens t JOIN clients c ON c.client_id = t.client_id "
                    "WHERE t.token_id=?",
                    (token_id,),
                ).fetchone()
        except sqlite3.Error:
            # An unreadable store must never authenticate anyone (fail closed).
            self._log("auth_db_error")
            return None
        stored = row["secret_hash"] if row else hash_secret("")
        match = hmac.compare_digest(presented, stored)
        if row is None or not match:
            return None
        if row["revoked_at"] is not None or not row["enabled"]:
            return None
        if row["expires_at"] is not None and row["expires_at"] <= self._now():
            return None
        return Actor(row["client_id"], token_id)

    # -- layer 1: publication approval (administrator, per server) ------
    def approve_tools(
        self, snapshot: CatalogSnapshot, tools: list[str] | None = None
    ) -> list[str]:
        """Approve tools of the *current* snapshot by name+hash (all if tools is None)."""
        by_name = {t.name: t for t in snapshot.tools}
        names = sorted(by_name) if tools is None else sorted(set(tools))
        for n in names:
            if n not in by_name:
                raise AuthError(f"tool not in catalog: {n}")
        with self._connect() as db:
            for n in names:
                db.execute(
                    "INSERT INTO publications(server, tool, tool_hash, approved_at) "
                    "VALUES (?,?,?,?) ON CONFLICT(server, tool) DO UPDATE SET "
                    "tool_hash=excluded.tool_hash, approved_at=excluded.approved_at",
                    (snapshot.server, n, by_name[n].hash, self._now()),
                )
        self._log("tools_approved", server=snapshot.server, count=str(len(names)))
        return names

    def unpublish(self, server: str, tool: str) -> None:
        with self._connect() as db:
            db.execute(
                "DELETE FROM publications WHERE server=? AND tool=?", (server, tool)
            )
        self._log("tool_unpublished", server=server, tool=tool)

    def _published(self, server: str) -> dict[str, str]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT tool, tool_hash FROM publications WHERE server=?", (server,)
            ).fetchall()
        return {r["tool"]: r["tool_hash"] for r in rows}

    def pending_tools(self, snapshot: CatalogSnapshot) -> list[str]:
        """Tools added or changed since approval (not exposed until re-approved)."""
        pub = self._published(snapshot.server)
        return sorted(t.name for t in snapshot.tools if pub.get(t.name) != t.hash)

    # -- layer 2: per-client allow/deny rules ---------------------------
    def add_rule(
        self,
        client_id: str,
        server: str,
        tool: str,
        effect: str,
        snapshot: CatalogSnapshot | None = None,
    ) -> None:
        if effect not in ("allow", "deny"):
            raise AuthError("effect must be allow or deny")
        if tool != WILDCARD:
            if snapshot is None or snapshot.server != server:
                raise AuthError(
                    "exact tool names must be validated against the server catalog"
                )
            if tool not in {t.name for t in snapshot.tools}:
                raise AuthError(f"tool not in catalog: {tool}")
        with self._connect() as db:
            if not db.execute(
                "SELECT 1 FROM clients WHERE client_id=?", (client_id,)
            ).fetchone():
                raise AuthError(f"unknown client: {client_id}")
            db.execute(
                "INSERT OR IGNORE INTO rules(client_id, server, tool, effect) VALUES (?,?,?,?)",
                (client_id, server, tool, effect),
            )
        self._log(
            "rule_added", client_id=client_id, server=server, tool=tool, effect=effect
        )

    def remove_rule(self, rule_id: int) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM rules WHERE id=?", (rule_id,))
            if cur.rowcount == 0:
                raise AuthError(f"unknown rule: {rule_id}")
        self._log("rule_removed", rule_id=str(rule_id))

    def rules(self, client_id: str | None = None) -> list[Rule]:
        with self._connect() as db:
            q = "SELECT * FROM rules"
            args: tuple[str, ...] = ()
            if client_id:
                q += " WHERE client_id=?"
                args = (client_id,)
            rows = db.execute(q + " ORDER BY id", args).fetchall()
        return [
            Rule(r["id"], r["client_id"], r["server"], r["tool"], r["effect"])
            for r in rows
        ]

    def orphan_rules(self, snapshot: CatalogSnapshot) -> list[Rule]:
        """Rules naming a tool that no longer exists in the catalog (listed, never auto-deleted)."""
        names = {t.name for t in snapshot.tools}
        return [
            r
            for r in self.rules()
            if r.server == snapshot.server
            and r.tool != WILDCARD
            and r.tool not in names
        ]

    # -- decision (called by the gateway) -------------------------------
    def authorize(
        self, actor: Actor, server: str, tool: str, snapshot: CatalogSnapshot | None
    ) -> Decision:
        """Allowed only if published at its current hash AND allowed AND not denied.
        Everything else is denied (fail closed; deny wins)."""
        if snapshot is None or snapshot.server != server:
            return Decision(False, NO_CATALOG)
        current = {t.name: t.hash for t in snapshot.tools}
        if tool not in current or self._published(server).get(tool) != current[tool]:
            return Decision(False, UNPUBLISHED)
        matching = [
            r
            for r in self.rules(actor.client_id)
            if r.server == server and r.tool in (tool, WILDCARD)
        ]
        if any(r.effect == "deny" for r in matching):
            return Decision(False, DENIED)
        if any(r.effect == "allow" for r in matching):
            return Decision(True, OK)
        return Decision(False, NO_ALLOW)

    def visible_tools(
        self, actor: Actor, server: str, snapshot: CatalogSnapshot | None
    ) -> list[ToolEntry]:
        if snapshot is None or snapshot.server != server:
            return []
        return [
            t
            for t in snapshot.tools
            if self.authorize(actor, server, t.name, snapshot).allow
        ]
