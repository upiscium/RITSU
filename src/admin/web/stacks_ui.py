"""Stack screens: cards, split editor / logs, lifecycle buttons, update, rollback.

Rendering rules: everything is HTML-escaped; ``.env`` values of secret-looking keys
are never rendered (the form carries the mask, which means "unchanged"); logs are
scrubbed of known secret values; a proposal (which holds the new secret values in
memory) lives only server-side, bound to the signing-in user and the stack, single
use and short-lived. The page never echoes a proposed value back.
"""

from __future__ import annotations

import html
import json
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
from src.admin.locks import stack_lock
from src.admin.stacks import ManagedStacks, NotManaged
from src.admin.update import Updater

_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
PROPOSAL_TTL = 600.0


ACTIONS = ("up", "stop", "restart")
LABELS = {"up": "Start", "stop": "Stop", "restart": "Restart"}
DONE = {
    **LABELS,
    "applied": "Saved (run Update to recreate the containers)",
    "rolled-back": "Rolled back",
}
USAGE_TTL = 10.0
# Seconds between two background rounds over all stacks (fresher than USAGE_TTL on purpose).
COLLECT_INTERVAL = 8.0
# A card older than this is not shown stale any more: the request waits for fresh data.
STALE_MAX = 120.0
# The detail page embeds the live log pane (same origin only); everything else stays frame-less.
DETAIL_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-src 'self'; frame-ancestors 'none'; base-uri 'none'"
)
# The tile list runs one same-origin script that fills the tiles in as docker answers.
LIST_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
EMBED_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'; "
        "base-uri 'none'"
    ),
    "X-Frame-Options": "SAMEORIGIN",
}
DARK_BODY = (
    "<style>.wrap{padding:0}body{background:#070916}body::before{display:none}</style>"
)
LOG_REFRESH = "5"

CSS = """<style>
.summary{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.chip{background:var(--surface);border:1px solid var(--accent);color:var(--accent);padding:3px 14px;
font:700 .9rem var(--mincho);letter-spacing:.05em}
.chip.bad{border-color:var(--bad);color:var(--bad)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:14px}
a.card{--edge:var(--accent);position:relative;display:block;background:var(--surface);
border:1px solid var(--edge);padding:14px 16px 30px;text-decoration:none;color:inherit;
clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,0 100%);
box-shadow:inset 0 0 28px rgba(209,18,46,.07)}
a.card::after{content:"";position:absolute;top:-1px;right:-1px;width:var(--cut);height:var(--cut);
background:linear-gradient(to top right,transparent calc(50% - 1px),var(--edge) calc(50% - 1px),
var(--edge) calc(50% + 1px),transparent calc(50% + 1px))}
a.card::before{content:"";position:absolute;left:0;right:0;bottom:0;height:12px;
background:repeating-linear-gradient(-45deg,var(--edge) 0 9px,#05060c 9px 18px)}
a.card:hover{background:rgba(24,18,44,.95)}
a.card[data-state=running]{--edge:var(--ok)}
a.card[data-state=partial],a.card[data-state=starting],a.card[data-state=restarting]{--edge:var(--warn)}
a.card[data-state=unhealthy],a.card[data-state=unavailable]{--edge:var(--bad)}
a.card[data-state=stopped]{--edge:#6c6a82}
a.card[data-state=loading]{--edge:#4a485c;opacity:.7}
.badge.s-loading{background:#1c1b2b;color:#77748f}
.card .name{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;
font:800 1.1rem var(--mincho);letter-spacing:.05em}
.badge.s-running{background:var(--ok-bg);color:var(--ok)}
.badge.s-stopped{background:#1c1b2b;color:#aaa6c0}
.badge.s-partial,.badge.s-starting,.badge.s-restarting{background:var(--warn-bg);color:var(--warn)}
.badge.s-unhealthy,.badge.s-unavailable{background:var(--bad-bg);color:var(--bad)}
.meter{margin:7px 0}
.meter .label{display:flex;justify-content:space-between;font-size:.85rem;color:var(--muted)}
.meter .track{height:10px;background:var(--bar);border:1px solid var(--line);overflow:hidden}
.meter .fill{height:100%;background:repeating-linear-gradient(90deg,var(--accent) 0 6px,transparent 6px 8px)}
.meter .fill.hot{background:repeating-linear-gradient(90deg,var(--bad) 0 6px,transparent 6px 8px)}
.split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start}
.pane{position:relative;background:var(--surface);border:1px solid var(--accent);padding:12px 14px 22px;
clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,0 100%);
box-shadow:inset 0 0 28px rgba(209,18,46,.07)}
.pane::before{content:"";position:absolute;left:0;right:0;bottom:0;height:8px;
background:repeating-linear-gradient(-45deg,var(--accent) 0 9px,#05060c 9px 18px)}
.toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.toolbar form{margin:0;display:inline}
.banner{margin-bottom:10px;font-size:.9rem;padding-top:14px}
.banner.ok{background:var(--ok-bg);color:var(--ok)}
textarea{width:100%;min-height:420px;font:13px/1.4 var(--mono)}
.tabs>input{display:none}
.tabs>label{display:inline-block;padding:5px 16px;border:1px solid var(--accent);border-bottom:none;
cursor:pointer;background:rgba(8,10,22,.7);color:var(--accent);font:700 .9rem var(--mincho);
letter-spacing:.05em;clip-path:polygon(0 0,calc(100% - 9px) 0,100% 9px,100% 100%,0 100%)}
.tabs .tab{display:none;border:1px solid var(--line);padding:10px;margin-top:-1px}
#t-compose:checked~.p-compose,#t-env:checked~.p-env{display:block}
#t-compose:checked~label[for=t-compose],#t-env:checked~label[for=t-env]{background:var(--accent);color:#0a0a10}
table.env{border-collapse:collapse;width:100%}
table.env td{border:0;border-bottom:1px solid var(--line);padding:4px}
table.env input{width:100%}
iframe.logs{width:100%;height:440px;border:1px solid var(--line);background:var(--code)}
pre.log{margin:0;padding:8px;color:#d6dde9;background:var(--code);border:0;
font:12px/1.4 var(--mono);white-space:pre-wrap;word-break:break-all}
ul.versions{padding-left:18px;margin:6px 0}
@media(max-width:900px){.split{grid-template-columns:1fr}}
</style>"""


class StackOps(Protocol):
    def ps(self, stack: str) -> list[dict[str, Any]]: ...
    def stats(self, stack: str) -> list[dict[str, Any]]: ...
    def logs(self, stack: str, service: str | None = None, tail: int = 200) -> str: ...
    def stop(self, stack: str, services: list[str] | None = None) -> str: ...
    def restart(self, stack: str, services: list[str] | None = None) -> str: ...
    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str: ...


_UNITS = {
    "b": 1,
    "kb": 1000,
    "kib": 1024,
    "mb": 1000**2,
    "mib": 1024**2,
    "gb": 1000**3,
    "gib": 1024**3,
}


def _percent(value: str) -> float:
    try:
        return float(value.strip().rstrip("%"))
    except ValueError:
        return 0.0


def _used_bytes(usage: str) -> float:
    """``"45.2MiB / 15.6GiB"`` -> bytes used (0 when unparseable)."""
    m = re.match(r"\s*([0-9.]+)\s*([A-Za-z]+)", usage)
    if not m or m.group(2).lower() not in _UNITS:
        return 0.0
    try:
        return float(m.group(1)) * _UNITS[m.group(2).lower()]
    except ValueError:
        return 0.0


def _human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


def summarize(rows: list[dict[str, Any]]) -> tuple[str, str]:
    """(label, css class) for the whole stack from ``compose ps`` rows."""
    if not rows:
        return "stopped", "stopped"
    states = [str(r.get("State", "")) for r in rows]
    health = [str(r.get("Health") or "") for r in rows]
    if "restarting" in states:
        return "restarting", "restarting"
    if all(s == "running" for s in states):
        if "unhealthy" in health:
            return "unhealthy", "unhealthy"
        if "starting" in health:
            return "starting", "starting"
        return "running", "running"
    if "running" in states:
        return "partial", "partial"
    return "stopped", "stopped"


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
        audit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._stacks = stacks
        self._editor = editor
        self._updater = updater
        self._ops = ops
        self._clock = clock
        self._audit = audit or (lambda event: None)
        self._pending: dict[str, tuple[Proposal, str, float]] = {}
        self._lock = threading.Lock()
        # Card data per stack: (taken at, label, css, usage). docker stats alone takes ~2 s.
        self._cards: dict[
            str, tuple[float, str, str, tuple[float, float, str] | None]
        ] = {}
        # Stacks whose card is being refreshed in the background (one worker per stack).
        self._refreshing: dict[str, threading.Thread] = {}
        # Bumped when an operation drops a card, so a refresh that began before it is discarded.
        self._epoch: dict[str, int] = {}

    @property
    def max_form_bytes(self) -> int:
        return 512 * 1024

    # ---- helpers --------------------------------------------------------
    @staticmethod
    def _page(title: str, body: str, headers: dict[str, str] | None = None) -> Response:
        return Response(
            200,
            f"{CSS}<h1>{_e(title)}</h1>{body}",
            headers or {},
        )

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

    def _state(self, stack: str) -> tuple[str, str, list[dict[str, Any]]]:
        try:
            rows = self._ops.ps(stack)
        except ComposeError:
            return "unavailable", "unavailable", []
        label, css = summarize(rows)
        return label, css, rows

    def _usage(self, stack: str) -> tuple[float, float, str] | None:
        """(cpu %, memory %, memory text) of a running stack; None when unknown."""
        try:
            stats = self._ops.stats(stack)
        except ComposeError:
            return None
        if not stats:
            return None
        cpu = sum(_percent(str(s.get("CPUPerc", ""))) for s in stats)
        ram = sum(_used_bytes(str(s.get("MemUsage", ""))) for s in stats)
        mem_pct = sum(_percent(str(s.get("MemPerc", ""))) for s in stats)
        return cpu, mem_pct, _human(ram)

    def _card_data(
        self, name: str
    ) -> tuple[float, str, str, tuple[float, float, str] | None]:
        label, css, _ = self._state(name)
        usage = self._usage(name) if css not in ("stopped", "unavailable") else None
        return self._clock(), label, css, usage

    def _card(
        self, name: str
    ) -> tuple[float, str, str, tuple[float, float, str] | None]:
        """Card data, served at once from the last answer (docker stats alone takes about 2 s).

        Fresh within USAGE_TTL. Older (but within STALE_MAX) it is still returned right away
        while one background worker asks docker again, so a tile never waits on docker once
        the stack has been seen. Only a stack with no usable answer waits for docker."""
        now = self._clock()
        with self._lock:
            hit = self._cards.get(name)
        if hit is not None:
            age = now - hit[0]
            if age <= USAGE_TTL:
                return hit
            if age <= STALE_MAX:
                self._refresh_in_background(name)
                return hit
        data = self._card_data(name)
        with self._lock:
            self._cards[name] = data
        return data

    def _refresh_in_background(self, name: str) -> None:
        with self._lock:
            running = self._refreshing.get(name)
            if running is not None and running.is_alive():
                return
            worker = threading.Thread(
                target=self._refresh, args=(name,), name=f"card-{name}", daemon=True
            )
            self._refreshing[name] = worker
        worker.start()

    def _refresh(self, name: str) -> None:
        with self._lock:
            epoch = self._epoch.get(name, 0)
        data = self._card_data(name)  # docker errors are already folded into the card
        with self._lock:
            # A lifecycle operation drops the card; do not bring a pre-operation answer back.
            if self._epoch.get(name, 0) == epoch:
                self._cards[name] = data

    def _drop_card(self, name: str) -> None:
        with self._lock:
            self._cards.pop(name, None)
            self._epoch[name] = self._epoch.get(name, 0) + 1

    def collect_once(self) -> None:
        """Ask docker about every managed stack now (in parallel) and wait for the answers."""
        for name in self._stacks.list():
            self._refresh_in_background(name)
        self.wait_for_refreshes()

    def start_collector(
        self, interval: float = COLLECT_INTERVAL, stop: threading.Event | None = None
    ) -> threading.Thread:
        """Keep every card fresh in the background, so a tile never waits on docker.

        One round at a time: the next one starts ``interval`` seconds after the last one
        finished, so a slow docker cannot pile rounds up."""
        stop = stop or threading.Event()

        def loop() -> None:
            while not stop.is_set():
                self.collect_once()
                stop.wait(interval)

        worker = threading.Thread(target=loop, name="card-collector", daemon=True)
        worker.start()
        return worker

    def wait_for_refreshes(self) -> None:
        """Block until the background refreshes started so far are done (tests, shutdown)."""
        with self._lock:
            workers = list(self._refreshing.values())
        for worker in workers:
            worker.join()

    @staticmethod
    def _meter(
        label: str, text: str, percent: float, hot_at: float = 85.0, key: str = ""
    ) -> str:
        width = max(0.0, min(100.0, percent))
        hot = " hot" if percent >= hot_at else ""
        return (
            f"<div class=meter data-k='{_e(key)}'><div class=label><span>{_e(label)}</span><span>{_e(text)}</span></div>"
            f"<div class=track role=progressbar aria-label='{_e(label)}' aria-valuemin=0 "
            f"aria-valuemax=100 aria-valuenow={width:.0f}>"
            f"<div class='fill{hot}' style='width:{width:.1f}%'></div></div></div>"
        )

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
            ("GET", ""): lambda: self._detail(stack, csrf, query),
            ("GET", "logs"): lambda: self._logs(stack, query),
            ("GET", "card"): lambda: self._card_json(stack),
            ("POST", "action"): lambda: self._action(stack, form, user),
            ("POST", "propose"): lambda: self._propose(stack, form, user, csrf),
            ("POST", "apply"): lambda: self._apply(stack, form, user),
            ("POST", "rollback"): lambda: self._rollback(stack, form, user),
            ("POST", "update"): lambda: self._update(stack, user),
        }
        route = routes.get((method, action))
        return route() if route else Response(404, "<p>not found</p>")

    # ---- screens ----------------------------------------------------------
    def _list(self) -> Response:
        """Answer at once with grey tiles; the script fills each one in when its data arrives."""
        names = self._stacks.list()
        cards = []
        for name in names:
            meters = self._meter("CPU", "-", 0, key="cpu") + self._meter(
                "RAM", "-", 0, key="ram"
            )
            cards.append(
                f"<a class=card data-state=loading data-stack='{_e(name)}' "
                f"href='/stacks/{_e(name)}'>"
                f"<div class=name><span>{_e(name)}</span>"
                f"<span class='badge s-loading'>loading</span></div>{meters}</a>"
            )
        chips = (
            f"<div class=summary><span class=chip>{len(names)} stacks</span>"
            "<span class=chip id=chip-running>… running</span>"
            "<span class=chip id=chip-stopped>… stopped</span>"
            "<span class=chip id=chip-attention>… need attention</span></div>"
        )
        body = (
            f"{chips}<div class=cards>{''.join(cards) or '<p>no managed stacks</p>'}</div>"
            "<noscript><p class=muted>Turn on scripts to see the state and the load.</p></noscript>"
            "<script src='/assets/stacks.js'></script>"
        )
        return self._page("Managed stacks", body, {"Content-Security-Policy": LIST_CSP})

    def _card_json(self, stack: str) -> Response:
        _, label, css, usage = self._card(stack)
        cpu = ram = None
        if usage:
            cpu_pct, mem_pct, ram_text = usage
            cpu = {"text": f"{cpu_pct:.1f}%", "pct": cpu_pct}
            ram = {"text": f"{ram_text} ({mem_pct:.1f}%)", "pct": mem_pct}
        return Response(
            200,
            json.dumps({"label": label, "css": css, "cpu": cpu, "ram": ram}),
            {"Content-Type": "application/json; charset=utf-8"},
        )

    def _toolbar(self, stack: str, csrf: str, label: str, css: str) -> str:
        def button(op: str, text: str, cls: str = "") -> str:
            return (
                f"<form method=post action='/stacks/{_e(stack)}/action'>{self._csrf(csrf)}"
                f"<input type=hidden name=op value='{op}'>"
                f"<button class='{cls}'>{text}</button></form>"
            )

        return (
            "<div class=toolbar>"
            f"<span class='badge s-{_e(css)}'>{_e(label)}</span>"
            f"{button('up', 'Start', 'primary')}{button('stop', 'Stop')}"
            f"{button('restart', 'Restart')}"
            f"<form method=post action='/stacks/{_e(stack)}/update'>{self._csrf(csrf)}"
            "<button title='Pull, rebuild and restart (rolls back on failure)'>Update</button></form>"
            "</div>"
        )

    def _detail(self, stack: str, csrf: str, query: dict[str, str]) -> Response:
        view = self._editor.view(stack)
        label, css, _ = self._state(stack)
        env_rows = "".join(
            f"<tr><td>{_e(k)}</td><td><input name='env:{_e(k)}' value='{_e(v)}'></td>"
            f"<td><label><input type=checkbox name='del:{_e(k)}' value=1> delete</label></td></tr>"
            for k, v in view.env_masked
        )
        versions = "".join(
            f"<li>{_e(v)} <form method=post action='/stacks/{_e(stack)}/rollback' style='display:inline'>"
            f"{self._csrf(csrf)}<input type=hidden name=version value='{_e(v)}'>"
            "<button>Roll back to this</button></form></li>"
            for v in reversed(self._editor.versions(stack))
        )
        done = query.get("done", "")
        banner = (
            f"<div class='banner ok'>{_e(DONE[done])}: done</div>"
            if done in DONE
            else ""
        )
        editor = (
            f"<form method=post action='/stacks/{_e(stack)}/propose'>{self._csrf(csrf)}"
            "<div class=tabs>"
            "<input type=radio name=tab id=t-compose checked><label for=t-compose>compose.yml</label>"
            "<input type=radio name=tab id=t-env><label for=t-env>.env</label>"
            f"<div class='tab p-compose'><textarea name=compose_text spellcheck=false>{_e(view.compose_text)}</textarea></div>"
            "<div class='tab p-env'>"
            "<p>Secret values are masked: leave the mask to keep a value.</p>"
            f"<table class=env>{env_rows}</table>"
            "<p>add: <input name=new_key placeholder=KEY> <input name=new_value placeholder=value></p>"
            "</div></div>"
            "<p><button class=primary>Validate and preview</button></p></form>"
        )
        logs = f"<iframe class=logs title=logs src='/stacks/{_e(stack)}/logs?embed=1'></iframe>"
        body = (
            f"{banner}"
            "<div class=split>"
            f"<div class=pane>{self._toolbar(stack, csrf, label, css)}{editor}</div>"
            f"<div class=pane><b>Logs</b> (newest first, refreshes every {LOG_REFRESH} s)"
            f"{logs}<h3>Versions</h3><ul class=versions>{versions or '<li>none</li>'}</ul></div>"
            "</div>"
        )
        return self._page(
            f"Stack {stack}", body, {"Content-Security-Policy": DETAIL_CSP}
        )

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
        embed = query.get("embed") == "1"
        try:
            text = self._ops.logs(stack, service, tail)
        except ComposeError as exc:
            if embed:
                return Response(
                    200,
                    f"{CSS}{DARK_BODY}<pre class=log>unavailable: {_e(exc)}</pre>",
                    {**EMBED_HEADERS, "Refresh": LOG_REFRESH},
                )
            return self._page(f"Logs {stack}", f"<p>unavailable: {_e(exc)}</p>")
        text = envfile.scrub(text, self._secrets(stack), limit=1_000_000)
        if embed:
            newest_first = "\n".join(reversed(text.splitlines()))
            return Response(
                200,
                f"{CSS}{DARK_BODY}<pre class=log>{_e(newest_first)}</pre>",
                {**EMBED_HEADERS, "Refresh": LOG_REFRESH},
            )
        return self._page(
            f"Logs {stack}",
            f"<p><a href='/stacks/{_e(stack)}'>back</a></p><pre>{_e(text)}</pre>",
        )

    # ---- lifecycle ----------------------------------------------------------
    def _action(self, stack: str, form: dict[str, str], user: str) -> Response:
        op = form.get("op", "")
        if op not in ACTIONS:
            return Response(400, "<p>unknown action</p>")
        try:
            with stack_lock(self._stacks.path(stack)):
                getattr(self._ops, op)(stack)
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        except ComposeError as exc:
            self._audit(
                {
                    "event": "stack_action",
                    "stack": stack,
                    "actor": user,
                    "result": f"{op}:failed",
                }
            )
            msg = envfile.scrub(str(exc), self._secrets(stack), limit=2000)
            return self._page(
                f"{op} failed",
                f"<p>{_e(msg)}</p><p><a href='/stacks/{_e(stack)}'>back</a></p>",
            )
        self._drop_card(stack)
        self._audit(
            {
                "event": "stack_action",
                "stack": stack,
                "actor": user,
                "result": f"{op}:ok",
            }
        )
        return Response(303, "", {"Location": f"/stacks/{stack}?done={op}"})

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
        del version  # it shows up in the Versions list of the detail page
        return Response(303, "", {"Location": f"/stacks/{stack}?done=applied"})

    def _rollback(self, stack: str, form: dict[str, str], user: str) -> Response:
        try:
            new_version = self._editor.rollback(stack, form.get("version", ""), user)
        except InvalidProposal as exc:
            return Response(400, f"<p>{_e(exc)}</p>")
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        del new_version  # the state before the rollback is listed under Versions
        return Response(303, "", {"Location": f"/stacks/{stack}?done=rolled-back"})

    # ---- update ---------------------------------------------------------------
    def _update(self, stack: str, user: str) -> Response:
        try:
            result = self._updater.update(stack, user)
        except StackBusy:
            return Response(409, "<p>another operation is running on this stack</p>")
        self._drop_card(stack)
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
