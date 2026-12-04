"""Catalog, client and status screens (#24 PR6b).

Publication is a deliberate two-step act: new or changed tools are fetched into the
catalog but stay unpublished until an administrator approves them by name (and Hash).
``preview`` shows the upstream's live answer without saving or publishing anything.
Tokens are shown exactly once, right after issue; nothing here ever renders a stored
token or hash. All output is HTML-escaped.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.admin.discovery import Discovery
from src.admin.gateway_status import read_gateway_status
from src.client_auth.service import AuthError, AuthService
from src.mcp_catalog.registry import RegistrationError, Registry
from src.mcp_catalog.snapshot import CatalogDiff, CatalogSnapshot

from .stacks_ui import Response

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_EXPIRY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_ACTIONS_SERVER = {"preview", "refresh", "approve", "unpublish"}
_ACTIONS_CLIENT = {"token", "revoke", "enable", "disable", "rule-add", "rule-remove"}


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _first_line(text: str, limit: int = 160) -> str:
    line = (text.splitlines() or [""])[0]
    return line[:limit] + ("…" if len(line) > limit else "")


class CatalogUI:
    def __init__(
        self,
        discovery: Discovery,
        registry: Registry,
        auth: AuthService,
        status_file: Path | None,
        clock: Callable[[], float],
        audit: Callable[[dict[str, Any]], None],
    ) -> None:
        self._discovery = discovery
        self._registry = registry
        self._auth = auth
        self._status_file = status_file
        self._clock = clock
        self._audit = audit

    @property
    def max_form_bytes(self) -> int:
        return 64 * 1024

    # ---- helpers --------------------------------------------------------
    @staticmethod
    def _page(title: str, body: str) -> Response:
        return Response(200, f"<h1>{_e(title)}</h1>{body}")

    @staticmethod
    def _csrf(token: str) -> str:
        return f"<input type=hidden name=csrf value='{_e(token)}'>"

    def _log(self, user: str, event: str, **fields: Any) -> None:
        self._audit({"event": event, "actor": user, **fields})

    def _is_registered(self, server: str) -> bool:
        return (
            bool(_NAME_RE.fullmatch(server))
            and server in self._registry.registrations()
        )

    def _snapshot(self, server: str) -> CatalogSnapshot | None:
        return self._registry.get(server) if self._is_registered(server) else None

    def _missing(
        self, server: str, method: str, rest: list[str], user: str, csrf: str
    ) -> Response:
        if rest[1:] == ["refresh"] and method == "POST":
            return self._refresh(server, user)
        if len(rest) == 1 and method == "GET":
            return self._page(
                f"Server {server}",
                f"{self._nav()}<p><b>The catalog for this server is missing</b> (it is a cache "
                "and can be rebuilt). Fetch it again from the registered upstream. Approvals "
                "and client rules are kept elsewhere and apply again once the catalog is back, "
                "as long as the tools have not changed.</p>"
                f"<form method=post action='/catalog/{_e(server)}/refresh'>{self._csrf(csrf)}"
                "<button>Rebuild the catalog</button></form>",
            )
        return Response(409, "<p>the catalog is missing: rebuild it first</p>")

    def _client_exists(self, client_id: str) -> bool:
        return bool(_NAME_RE.fullmatch(client_id)) and any(
            c["client_id"] == client_id for c in self._auth.list_clients()
        )

    @staticmethod
    def _nav() -> str:
        return (
            "<p><a href='/'>home</a> | <a href='/catalog'>catalog</a> | "
            "<a href='/clients'>clients</a> | <a href='/status'>status</a></p>"
        )

    # ---- entry point ----------------------------------------------------
    def handle(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        form: dict[str, str],
        user: str,
        csrf: str,
    ) -> Response:
        parts = path.strip("/").split("/")
        head, rest = parts[0], parts[1:]
        if head == "status" and not rest:
            return self._status() if method == "GET" else Response(405)
        if head == "catalog":
            return self._catalog(method, rest, form, user, csrf)
        if head == "clients":
            return self._clients(method, rest, form, user, csrf)
        return Response(404, "<p>not found</p>")

    # ---- catalog --------------------------------------------------------
    def _catalog(
        self, method: str, rest: list[str], form: dict[str, str], user: str, csrf: str
    ) -> Response:
        if not rest:
            return self._catalog_home(csrf) if method == "GET" else Response(405)
        if rest == ["register"]:
            return self._register(form, user) if method == "POST" else Response(405)
        server = rest[0]
        if not self._is_registered(server):
            return Response(404, "<p>not found</p>")
        snap = self._registry.get(server)
        if snap is None:
            # The catalog is a cache and can be lost (found on the acceptance VM: after
            # catalog.json was deleted there was no way back in the UI). A registered server
            # without a snapshot can be rebuilt by fetching it again; nothing else applies.
            return self._missing(server, method, rest, user, csrf)
        if len(rest) == 1:
            return (
                self._server(server, snap, csrf) if method == "GET" else Response(405)
            )
        action = rest[1]
        if len(rest) != 2 or action not in _ACTIONS_SERVER or method != "POST":
            return Response(404, "<p>not found</p>")
        if action == "preview":
            return self._preview(server, snap)
        if action == "refresh":
            return self._refresh(server, user)
        if action == "approve":
            return self._approve(server, snap, form, user)
        return self._unpublish(server, form, user)

    def _catalog_home(self, csrf: str) -> Response:
        found, errors = self._discovery.list_all()
        rows = []
        for c in found:
            cand = c.candidate
            action = ""
            if c.state == "unregistered":
                action = (
                    "<form method=post action='/catalog/register'>"
                    f"{self._csrf(csrf)}<input type=hidden name=stack value='{_e(c.stack)}'>"
                    f"<input type=hidden name=service value='{_e(c.service)}'>"
                    "<button>Register</button></form>"
                )
            rows.append(
                f"<tr><td>{_e(c.stack)}</td><td>{_e(c.service)}</td>"
                f"<td>{_e(cand.name if cand else '-')}</td><td>{_e(c.state)}</td>"
                f"<td>{_e(c.reason)}</td><td>{action}</td></tr>"
            )
        cand_table = (
            "<table border=1><tr><th>stack</th><th>service</th><th>name</th><th>state</th>"
            f"<th>reason</th><th></th></tr>{''.join(rows)}</table>"
            if rows
            else "<p>no candidates</p>"
        )
        errs = "".join(f"<li>{_e(e.stack)}: {_e(e.reason)}</li>" for e in errors)
        servers = []
        for name in sorted(self._registry.registrations()):
            s = self._registry.get(name)
            if s is None:  # registered, but the (rebuildable) catalog entry is gone
                servers.append(
                    f"<tr><td><a href='/catalog/{_e(name)}'>{_e(name)}</a></td>"
                    "<td colspan=3><b>catalog missing</b></td><td>"
                    f"<form method=post action='/catalog/{_e(name)}/refresh'>{self._csrf(csrf)}"
                    "<button>Rebuild</button></form></td></tr>"
                )
                continue
            pending = self._auth.pending_tools(s)
            servers.append(
                f"<tr><td><a href='/catalog/{_e(s.server)}'>{_e(s.server)}</a></td>"
                f"<td>{len(s.tools)}</td><td>{len(pending)}</td>"
                f"<td>{_e(s.hash[:12])}</td><td>{_e(s.fetched_at)}</td></tr>"
            )
        reg_table = (
            "<table border=1><tr><th>server</th><th>tools</th><th>awaiting approval</th>"
            f"<th>hash</th><th>fetched</th></tr>{''.join(servers)}</table>"
            if servers
            else "<p>none registered</p>"
        )
        body = (
            f"{self._nav()}<h2>Registration candidates</h2>{cand_table}"
            + (f"<h3>Stack errors</h3><ul>{errs}</ul>" if errs else "")
            + f"<h2>Registered servers</h2>{reg_table}"
        )
        return self._page("Catalog", body)

    def _register(self, form: dict[str, str], user: str) -> Response:
        stack, service = form.get("stack", ""), form.get("service", "")
        try:
            snap = self._discovery.register(stack, service)
        except RegistrationError as exc:
            return Response(
                400, f"<p>not registered: {_e(exc.reason)} {_e(exc.detail)}</p>"
            )
        self._log(user, "server_registered", server=snap.server, stack=stack)
        return self._page(
            "Registered",
            f"<p>{_e(snap.server)} registered with {len(snap.tools)} tools. They are not "
            f"published until you approve them.</p><p><a href='/catalog/{_e(snap.server)}'>"
            "review the tools</a></p>",
        )

    def _server(self, server: str, snap: CatalogSnapshot, csrf: str) -> Response:
        pending = set(self._auth.pending_tools(snap))
        rows = []
        for t in snap.tools:
            kind = (
                "read-only (declared)"
                if not t.effect.is_write
                else "WRITE (or undeclared)"
            )
            if t.name in pending:
                state = "awaiting approval"
                # The approve form sits outside the table (forms cannot nest: the checkbox
                # belongs to it through the form attribute).
                action = (
                    f"<label><input type=checkbox form=approve name='tool:{_e(t.name)}' "
                    "value=1> approve</label>"
                )
            else:
                state = "published"
                action = (
                    f"<form method=post action='/catalog/{_e(server)}/unpublish' style='display:inline'>"
                    f"{self._csrf(csrf)}<input type=hidden name=tool value='{_e(t.name)}'>"
                    "<button>Unpublish</button></form>"
                )
            rows.append(
                f"<tr><td>{_e(t.name)}</td><td>{_e(kind)}</td><td>{_e(state)}</td>"
                f"<td>{_e(t.hash[:8])}</td><td>{_e(_first_line(t.description))}</td>"
                f"<td>{action}</td></tr>"
            )
        base = f"/catalog/{_e(server)}"
        body = (
            f"{self._nav()}<p>fetched {_e(snap.fetched_at)} from the registered upstream; "
            f"catalog hash {_e(snap.hash[:12])}</p>"
            f"<form method=post action='{base}/preview' style='display:inline'>{self._csrf(csrf)}"
            "<button>Preview the live upstream answer (saves nothing)</button></form> "
            f"<form method=post action='{base}/refresh' style='display:inline'>{self._csrf(csrf)}"
            "<button>Refresh the catalog (new/changed tools stay unpublished)</button></form>"
            f"<form id=approve method=post action='{base}/approve'>{self._csrf(csrf)}</form>"
            "<table border=1><tr><th>tool</th><th>effect</th><th>state</th><th>hash</th>"
            f"<th>description</th><th></th></tr>{''.join(rows)}</table>"
            "<button form=approve>Approve the selected tools</button>"
        )
        return self._page(f"Server {server}", body)

    def _preview(self, server: str, stored: CatalogSnapshot) -> Response:
        try:
            live, diff = self._registry.preview(server)
        except RegistrationError as exc:
            return Response(
                502,
                f"<p>the upstream did not answer: {_e(exc.reason)} {_e(exc.detail)}</p>",
            )
        old = {t.name: t.hash for t in stored.tools}
        rows = []
        for t in live.tools:
            mark = (
                "new"
                if t.name not in old
                else ("changed" if old[t.name] != t.hash else "unchanged")
            )
            kind = (
                "read-only (declared)"
                if not t.effect.is_write
                else "WRITE (or undeclared)"
            )
            rows.append(
                f"<tr><td>{_e(t.name)}</td><td>{_e(mark)}</td><td>{_e(kind)}</td>"
                f"<td>{_e(_first_line(t.description, 400))}</td></tr>"
            )
        gone = [n for n in old if n not in {t.name for t in live.tools}]
        body = (
            f"{self._nav()}<p><b>Live upstream answer. Nothing was saved and nothing was "
            "published.</b> Run Refresh to bring these into the catalog, then approve what "
            "you want exposed.</p>"
            f"<p>{_e(self._diff_text(diff))}</p>"
            "<table border=1><tr><th>tool</th><th>vs. catalog</th><th>effect</th>"
            f"<th>description</th></tr>{''.join(rows)}</table>"
            + (f"<p>no longer offered: {_e(', '.join(gone))}</p>" if gone else "")
            + f"<p><a href='/catalog/{_e(server)}'>back</a></p>"
        )
        return self._page(f"Preview {server}", body)

    @staticmethod
    def _diff_text(diff: CatalogDiff | None) -> str:
        if diff is None:
            return "no stored snapshot to compare with"
        if diff.empty:
            return "no difference from the stored catalog"
        parts = []
        if diff.added:
            parts.append(f"added: {', '.join(diff.added)}")
        if diff.removed:
            parts.append(f"removed: {', '.join(diff.removed)}")
        if diff.changed:
            parts.append(
                "changed: " + ", ".join(f"{n} ({'/'.join(f)})" for n, f in diff.changed)
            )
        if diff.other_changed:
            parts.append("server info/capabilities changed")
        return "; ".join(parts)

    def _refresh(self, server: str, user: str) -> Response:
        try:
            diff = self._registry.refresh(server)
        except RegistrationError as exc:
            return Response(
                502,
                f"<p>not refreshed (the catalog is unchanged): {_e(exc.reason)} {_e(exc.detail)}</p>",
            )
        self._log(user, "catalog_refreshed", server=server)
        what = (
            "the catalog was rebuilt from the upstream"
            if diff is None
            else self._diff_text(diff)
        )
        return self._page(
            "Refreshed",
            f"<p>{_e(what)}.</p><p>New or changed tools stay unpublished "
            f"until approved.</p><p><a href='/catalog/{_e(server)}'>review</a></p>",
        )

    def _approve(
        self, server: str, snap: CatalogSnapshot, form: dict[str, str], user: str
    ) -> Response:
        names = sorted(k[5:] for k in form if k.startswith("tool:"))
        if not names:
            return Response(400, "<p>select at least one tool</p>")
        try:
            done = self._auth.approve_tools(snap, names)
        except AuthError as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        self._log(user, "tools_approved", server=server, count=len(done))
        return self._page(
            "Approved",
            f"<p>{len(done)} tool(s) published at their current definition. They reach a "
            "client only if a rule allows that client.</p>"
            f"<p><a href='/catalog/{_e(server)}'>back</a></p>",
        )

    def _unpublish(self, server: str, form: dict[str, str], user: str) -> Response:
        tool = form.get("tool", "")
        self._auth.unpublish(server, tool)
        self._log(user, "tool_unpublished", server=server, tool=tool)
        return self._page(
            "Unpublished",
            f"<p>{_e(tool)} is no longer exposed.</p><p><a href='/catalog/{_e(server)}'>back</a></p>",
        )

    # ---- clients --------------------------------------------------------
    def _clients(
        self, method: str, rest: list[str], form: dict[str, str], user: str, csrf: str
    ) -> Response:
        if not rest:
            return self._clients_home(csrf) if method == "GET" else Response(405)
        if rest == ["create"]:
            return self._create(form, user) if method == "POST" else Response(405)
        cid = rest[0]
        if not self._client_exists(cid):
            return Response(404, "<p>not found</p>")
        if len(rest) == 1:
            return self._client(cid, csrf) if method == "GET" else Response(405)
        action = rest[1]
        if len(rest) != 2 or action not in _ACTIONS_CLIENT or method != "POST":
            return Response(404, "<p>not found</p>")
        handler = {
            "token": self._issue_token,
            "revoke": self._revoke_token,
            "enable": lambda c, f, u: self._set_enabled(c, True, u),
            "disable": lambda c, f, u: self._set_enabled(c, False, u),
            "rule-add": self._rule_add,
            "rule-remove": self._rule_remove,
        }[action]
        return handler(cid, form, user)

    def _clients_home(self, csrf: str) -> Response:
        rows = "".join(
            f"<tr><td><a href='/clients/{_e(c['client_id'])}'>{_e(c['client_id'])}</a></td>"
            f"<td>{_e(c['display_name'])}</td><td>{_e(c['kind'])}</td>"
            f"<td>{'enabled' if c['enabled'] else 'disabled'}</td></tr>"
            for c in self._auth.list_clients()
        )
        body = (
            f"{self._nav()}<table border=1><tr><th>id</th><th>name</th><th>kind</th>"
            f"<th>state</th></tr>{rows}</table><h2>New client</h2>"
            f"<form method=post action='/clients/create'>{self._csrf(csrf)}"
            "id <input name=client_id> name <input name=name> kind <input name=kind> "
            "<button>Create</button></form>"
        )
        return self._page("Clients", body)

    def _create(self, form: dict[str, str], user: str) -> Response:
        cid = form.get("client_id", "")
        try:
            self._auth.create_client(
                cid, form.get("name", "")[:80], form.get("kind", "")[:40]
            )
        except AuthError as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        self._log(user, "client_created", client_id=cid)
        return self._page(
            "Client created", f"<p><a href='/clients/{_e(cid)}'>{_e(cid)}</a></p>"
        )

    def _client(self, cid: str, csrf: str) -> Response:
        info = next(c for c in self._auth.list_clients() if c["client_id"] == cid)
        base = f"/clients/{_e(cid)}"
        tokens = "".join(
            f"<tr><td>{_e(t['token_id'])}</td><td>{_e(t['created_at'])}</td>"
            f"<td>{_e(t['expires_at'] or '-')}</td>"
            f"<td>{'revoked ' + _e(t['revoked_at']) if t['revoked_at'] else 'active'}</td><td>"
            + (
                ""
                if t["revoked_at"]
                else f"<form method=post action='{base}/revoke'>{self._csrf(csrf)}"
                f"<input type=hidden name=token_id value='{_e(t['token_id'])}'>"
                "<button>Revoke</button></form>"
            )
            + "</td></tr>"
            for t in self._auth.list_tokens(cid)
        )
        rules = "".join(
            f"<tr><td>{r.id}</td><td>{_e(r.server)}</td><td>{_e(r.tool)}</td><td>{_e(r.effect)}</td>"
            f"<td><form method=post action='{base}/rule-remove'>{self._csrf(csrf)}"
            f"<input type=hidden name=rule_id value='{r.id}'><button>Remove</button></form></td></tr>"
            for r in self._auth.rules(cid)
        )
        servers = "".join(
            f"<option>{_e(s)}</option>" for s in sorted(self._registry.registrations())
        )
        toggle = "disable" if info["enabled"] else "enable"
        body = (
            f"{self._nav()}<p>{_e(info['display_name'])} ({_e(info['kind'])}) - "
            f"{'enabled' if info['enabled'] else 'DISABLED'} "
            f"<form method=post action='{base}/{toggle}' style='display:inline'>{self._csrf(csrf)}"
            f"<button>{toggle.capitalize()}</button></form></p>"
            f"<h2>Tokens</h2><table border=1><tr><th>id</th><th>created</th><th>expires</th>"
            f"<th>state</th><th></th></tr>{tokens}</table>"
            f"<form method=post action='{base}/token'>{self._csrf(csrf)}"
            "expires (optional, YYYY-MM-DDTHH:MM:SSZ) <input name=expires_at> "
            "<button>Issue a token (shown once)</button></form>"
            f"<h2>Rules (default: denied)</h2><table border=1><tr><th>id</th><th>server</th>"
            f"<th>tool</th><th>effect</th><th></th></tr>{rules}</table>"
            f"<form method=post action='{base}/rule-add'>{self._csrf(csrf)}"
            f"server <select name=server>{servers}</select> tool (name or *) <input name=tool> "
            "<select name=effect><option>allow</option><option>deny</option></select> "
            "<button>Add rule</button></form>"
        )
        return self._page(f"Client {cid}", body)

    def _issue_token(self, cid: str, form: dict[str, str], user: str) -> Response:
        expires = form.get("expires_at", "").strip() or None
        if expires is not None and not _EXPIRY_RE.fullmatch(expires):
            return Response(400, "<p>invalid expiry format</p>")
        try:
            token_id, token = self._auth.issue_token(cid, expires)
        except AuthError as exc:
            return Response(409, f"<p>{_e(exc)}</p>")
        self._log(
            user, "token_issued", client_id=cid, token_id=token_id
        )  # never the token
        return self._page(
            "Token issued",
            "<p><b>Copy this token now. It is shown only once and cannot be recovered.</b></p>"
            f"<pre>{_e(token)}</pre><p>token id: {_e(token_id)}</p>"
            f"<p><a href='/clients/{_e(cid)}'>back</a></p>",
        )

    def _revoke_token(self, cid: str, form: dict[str, str], user: str) -> Response:
        token_id = form.get("token_id", "")
        if token_id not in {t["token_id"] for t in self._auth.list_tokens(cid)}:
            return Response(404, "<p>not found</p>")
        self._auth.revoke_token(token_id)
        self._log(user, "token_revoked", client_id=cid, token_id=token_id)
        return self._page(
            "Token revoked",
            f"<p>{_e(token_id)} no longer works (effective immediately).</p>"
            f"<p><a href='/clients/{_e(cid)}'>back</a></p>",
        )

    def _set_enabled(self, cid: str, enabled: bool, user: str) -> Response:
        self._auth.set_enabled(cid, enabled)
        self._log(
            user, "client_enabled" if enabled else "client_disabled", client_id=cid
        )
        return self._page(
            "Updated",
            f"<p>{_e(cid)} is now {'enabled' if enabled else 'disabled'}.</p>"
            f"<p><a href='/clients/{_e(cid)}'>back</a></p>",
        )

    def _rule_add(self, cid: str, form: dict[str, str], user: str) -> Response:
        server, tool, effect = (
            form.get("server", ""),
            form.get("tool", "").strip(),
            form.get("effect", ""),
        )
        snap = self._snapshot(server)
        if snap is None:
            return Response(400, "<p>unknown server</p>")
        try:
            self._auth.add_rule(cid, server, tool, effect, snap)
        except AuthError as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        self._log(
            user, "rule_added", client_id=cid, server=server, tool=tool, effect=effect
        )
        return self._page("Rule added", f"<p><a href='/clients/{_e(cid)}'>back</a></p>")

    def _rule_remove(self, cid: str, form: dict[str, str], user: str) -> Response:
        try:
            rule_id = int(form.get("rule_id", ""))
        except ValueError:
            return Response(400, "<p>invalid rule</p>")
        if rule_id not in {r.id for r in self._auth.rules(cid)}:
            return Response(
                404, "<p>not found</p>"
            )  # a rule of another client is not reachable here
        self._auth.remove_rule(rule_id)
        self._log(user, "rule_removed", client_id=cid, rule_id=rule_id)
        return self._page(
            "Rule removed", f"<p><a href='/clients/{_e(cid)}'>back</a></p>"
        )

    # ---- gateway status -------------------------------------------------
    def _status(self) -> Response:
        if self._status_file is None:
            return self._page(
                "Gateway status", f"{self._nav()}<p>no status file is configured</p>"
            )
        now = self._clock()
        st = read_gateway_status(self._status_file, now)
        if st.state == "unavailable":
            return self._page(
                "Gateway status",
                f"{self._nav()}<p>unavailable (no readable status from the gateway)</p>",
            )
        rows = []
        for name, u in sorted(st.upstreams.items()):

            def age(key: str, u: dict[str, Any] = u) -> str:
                v = u.get(key)
                return "-" if v is None else f"{int(now - v)}s ago"

            rows.append(
                f"<tr><td>{_e(name)}</td><td>{_e(u.get('in_flight'))}</td>"
                f"<td>{_e(u.get('consecutive_failures'))}</td><td>{_e(u.get('last_error_kind') or '-')}</td>"
                f"<td>{_e(age('last_ok'))}</td><td>{_e(age('last_error'))}</td></tr>"
            )
        banner = (
            ""
            if st.state == "ok"
            else "<p><b>STALE: the gateway has not reported recently.</b></p>"
        )
        return self._page(
            "Gateway status",
            f"{self._nav()}{banner}<table border=1><tr><th>upstream</th><th>in flight</th>"
            f"<th>consecutive failures</th><th>last error</th><th>last ok</th><th>last error at</th></tr>"
            f"{''.join(rows)}</table>",
        )
