"""Stack screens: status, logs, compose/.env editing, update, rollback.

Rendering rules: everything is HTML-escaped; ``.env`` values of secret-looking keys
are never rendered (the form carries the mask, which means "unchanged"); logs are
scrubbed of known secret values; a proposal (which holds the new secret values in
memory) lives only server-side, bound to the signing-in user and the stack, single
use and short-lived. The page never echoes a proposed value back.
"""

from __future__ import annotations

import html
import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.admin import envfile
from src.admin.editor import (
    ComposeError,
    InvalidProposal,
    Proposal,
    StackBusy,
    StackEditor,
    StaleProposal,
)
from src.admin.stacks import ManagedStacks, NotManaged
from src.admin.update import Updater

_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
PROPOSAL_TTL = 600.0


class StackOps(Protocol):
    def ps(self, stack: str) -> list[dict[str, Any]]: ...
    def logs(self, stack: str, service: str | None = None, tail: int = 200) -> str: ...


@dataclass(frozen=True)
class Response:
    status: int
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


class StacksUI:
    def __init__(
        self,
        stacks: ManagedStacks,
        editor: StackEditor,
        updater: Updater,
        ops: StackOps,
        clock: Callable[[], float],
    ) -> None:
        self._stacks = stacks
        self._editor = editor
        self._updater = updater
        self._ops = ops
        self._clock = clock
        self._pending: dict[str, tuple[Proposal, str, float]] = {}
        self._lock = threading.Lock()

    @property
    def max_form_bytes(self) -> int:
        return 512 * 1024

    # ---- helpers --------------------------------------------------------
    @staticmethod
    def _page(title: str, body: str) -> Response:
        return Response(200, f"<h1>{_e(title)}</h1>{body}")

    @staticmethod
    def _csrf(token: str) -> str:
        return f"<input type=hidden name=csrf value='{_e(token)}'>"

    def _secrets(self, stack: str) -> set[str]:
        env_path = self._stacks.path(stack) / ".env"
        if not env_path.exists():
            return set()
        try:
            return envfile.secret_values(envfile.parse_env(env_path.read_text()))
        except envfile.EnvError:
            return set()

    def _status_table(self, stack: str) -> str:
        try:
            rows = self._ops.ps(stack)
        except ComposeError as exc:
            return f"<p>status unavailable: {_e(exc)}</p>"
        if not rows:
            return "<p>no containers</p>"
        head = "<tr><th>service</th><th>state</th><th>health</th></tr>"
        body = "".join(
            f"<tr><td>{_e(r.get('Service', '?'))}</td><td>{_e(r.get('State', '?'))}</td>"
            f"<td>{_e(r.get('Health') or '-')}</td></tr>"
            for r in rows
        )
        return f"<table border=1>{head}{body}</table>"

    # ---- entry point ------------------------------------------------------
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
        if parts[0] != "stacks" or len(parts) not in (1, 2, 3):
            return Response(404, "<p>not found</p>")
        if len(parts) == 1:
            return self._list() if method == "GET" else Response(405)
        stack = parts[1]
        try:
            self._stacks.path(stack)
        except NotManaged:
            return Response(404, "<p>not found</p>")
        action = parts[2] if len(parts) == 3 else ""
        routes: dict[tuple[str, str], Callable[[], Response]] = {
            ("GET", ""): lambda: self._detail(stack, csrf),
            ("GET", "logs"): lambda: self._logs(stack, query),
            ("POST", "propose"): lambda: self._propose(stack, form, user, csrf),
            ("POST", "apply"): lambda: self._apply(stack, form, user),
            ("POST", "rollback"): lambda: self._rollback(stack, form, user),
            ("POST", "update"): lambda: self._update(stack, user),
        }
        route = routes.get((method, action))
        return route() if route else Response(404, "<p>not found</p>")

    # ---- screens ----------------------------------------------------------
    def _list(self) -> Response:
        items = "".join(
            f"<li><a href='/stacks/{_e(n)}'>{_e(n)}</a></li>"
            for n in self._stacks.list()
        )
        return self._page(
            "Managed stacks", f"<ul>{items}</ul><p><a href='/'>home</a></p>"
        )

    def _detail(self, stack: str, csrf: str) -> Response:
        view = self._editor.view(stack)
        env_rows = "".join(
            f"<tr><td>{_e(k)}</td><td><input name='env:{_e(k)}' value='{_e(v)}'> "
            f"<label><input type=checkbox name='del:{_e(k)}' value=1> delete</label></td></tr>"
            for k, v in view.env_masked
        )
        versions = "".join(
            f"<li>{_e(v)} <form method=post action='/stacks/{_e(stack)}/rollback' style='display:inline'>"
            f"{self._csrf(csrf)}<input type=hidden name=version value='{_e(v)}'>"
            "<button>Roll back to this</button></form></li>"
            for v in reversed(self._editor.versions(stack))
        )
        body = (
            f"<p><a href='/stacks'>stacks</a> | <a href='/stacks/{_e(stack)}/logs'>logs</a></p>"
            f"<h2>Status</h2>{self._status_table(stack)}"
            f"<h2>Edit</h2><form method=post action='/stacks/{_e(stack)}/propose'>"
            f"{self._csrf(csrf)}"
            f"<p>compose file</p><textarea name=compose_text rows=24 cols=100>{_e(view.compose_text)}</textarea>"
            "<p>.env (secret values are masked; leave the mask to keep a value)</p>"
            f"<table border=1>{env_rows}</table>"
            "<p>add: <input name=new_key placeholder=KEY> <input name=new_value placeholder=value></p>"
            "<button>Validate and preview</button></form>"
            f"<h2>Update</h2><form method=post action='/stacks/{_e(stack)}/update'>"
            f"{self._csrf(csrf)}<button>Pull, rebuild and restart (rolls back on failure)</button></form>"
            f"<h2>Versions</h2><ul>{versions or '<li>none</li>'}</ul>"
        )
        return self._page(f"Stack {stack}", body)

    def _logs(self, stack: str, query: dict[str, str]) -> Response:
        service = query.get("service") or None
        if service is not None and not _SERVICE_RE.fullmatch(service):
            return Response(400, "<p>invalid service</p>")
        try:
            tail = int(query.get("tail", "200"))
        except ValueError:
            return Response(400, "<p>invalid tail</p>")
        if not 1 <= tail <= 1000:
            return Response(400, "<p>invalid tail</p>")
        try:
            text = self._ops.logs(stack, service, tail)
        except ComposeError as exc:
            return self._page(f"Logs {stack}", f"<p>unavailable: {_e(exc)}</p>")
        text = envfile.scrub(text, self._secrets(stack), limit=1_000_000)
        return self._page(
            f"Logs {stack}",
            f"<p><a href='/stacks/{_e(stack)}'>back</a></p><pre>{_e(text)}</pre>",
        )

    # ---- editing ------------------------------------------------------------
    def _propose(
        self, stack: str, form: dict[str, str], user: str, csrf: str
    ) -> Response:
        edits: dict[str, str | None] = {}
        for name, value in form.items():
            if name.startswith("env:"):
                key = name[4:]
                edits[key] = None if form.get(f"del:{key}") else value
        new_key = form.get("new_key", "").strip()
        if new_key:
            edits[new_key] = form.get("new_value", "")
        compose = form.get("compose_text")
        compose = compose.replace("\r\n", "\n") if compose is not None else None
        proposal = self._editor.propose(stack, compose_text=compose, env_edits=edits)
        changes = (
            f"<p>compose file changed: {'yes' if proposal.compose_changed else 'no'}</p>"
            f"<p>.env keys changed (names only): {_e(', '.join(proposal.changes.keys) or 'none')}</p>"
        )
        if not proposal.ok:
            errors = "".join(f"<li>{_e(m)}</li>" for m in proposal.errors)
            return self._page(
                "Not applied",
                f"<p>Validation failed. Nothing was changed.</p><ul>{errors}</ul>{changes}"
                f"<p><a href='/stacks/{_e(stack)}'>back</a></p>",
            )
        pid = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
            self._pending[pid] = (proposal, user, now + PROPOSAL_TTL)
        return self._page(
            "Validated: ready to apply",
            f"{changes}<form method=post action='/stacks/{_e(stack)}/apply'>{self._csrf(csrf)}"
            f"<input type=hidden name=proposal value='{_e(pid)}'>"
            "<button>Apply (the previous version is kept for rollback)</button></form>"
            f"<p><a href='/stacks/{_e(stack)}'>cancel</a></p>",
        )

    def _apply(self, stack: str, form: dict[str, str], user: str) -> Response:
        pid = form.get("proposal", "")
        with self._lock:
            entry = self._pending.pop(pid, None)  # single use
        if entry is None or entry[1] != user or entry[2] <= self._clock():
            return Response(400, "<p>unknown or expired proposal; validate again</p>")
        proposal = entry[0]
        if proposal.stack != stack:
            return Response(400, "<p>proposal does not belong to this stack</p>")
        try:
            version = self._editor.apply(proposal, user)
        except StaleProposal:
            return Response(
                409, "<p>the files changed since validation; validate again</p>"
            )
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        except InvalidProposal as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        return self._page(
            "Applied",
            f"<p>Saved. Previous version kept as {_e(version)}. "
            "Run Update to recreate the containers.</p>"
            f"<p><a href='/stacks/{_e(stack)}'>back</a></p>",
        )

    def _rollback(self, stack: str, form: dict[str, str], user: str) -> Response:
        try:
            new_version = self._editor.rollback(stack, form.get("version", ""), user)
        except InvalidProposal as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        return self._page(
            "Rolled back",
            f"<p>Restored. The state before the rollback was kept as {_e(new_version)}.</p>"
            f"<p><a href='/stacks/{_e(stack)}'>back</a></p>",
        )

    # ---- update ---------------------------------------------------------------
    def _update(self, stack: str, user: str) -> Response:
        try:
            result = self._updater.update(stack, user)
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        rows = [
            f"<li>status: <b>{_e(result.status)}</b></li>",
            f"<li>steps: {_e(', '.join(result.steps) or '-')}</li>",
        ]
        if result.reason:
            rows.append(f"<li>reason: {_e(result.reason)}</li>")
        if result.pinned:
            rows.append(
                f"<li>restored previous images for: {_e(', '.join(result.pinned))}</li>"
            )
        if result.message:
            rows.append(f"<li>detail: {_e(result.message)}</li>")
        catalog = "".join(
            f"<li>{_e(name)}: {_e(self._summary(s))}</li>"
            for name, s in result.catalog.items()
        )
        return self._page(
            f"Update {stack}",
            f"<ul>{''.join(rows)}</ul><h2>Catalog after update</h2><ul>{catalog or '<li>-</li>'}</ul>"
            f"<p><a href='/stacks/{_e(stack)}'>back</a></p>",
        )

    @staticmethod
    def _summary(s: dict[str, Any]) -> str:
        parts = [str(s.get("status", "?"))]
        for key in ("added", "removed", "changed", "unpublished_tools"):
            if s.get(key):
                parts.append(f"{key}: {', '.join(map(str, s[key]))}")
        if s.get("reason"):
            parts.append(f"reason: {s['reason']}")
        return "; ".join(parts)
