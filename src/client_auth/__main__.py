"""Minimal admin CLI. Tokens are printed once, at issue time, to stdout."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from src.mcp_catalog.snapshot import CatalogSnapshot

from .service import AuthError, AuthService


def _snapshot(state_dir: Path, server: str) -> CatalogSnapshot:
    path = state_dir / "catalog.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if server not in data:
        raise AuthError(f"server not in catalog: {server}")
    return CatalogSnapshot.from_dict(data[server])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-auth")
    p.add_argument(
        "--db", default=os.environ.get("RITSU_AUTH_DB", "ritsu-auth.sqlite3")
    )
    p.add_argument("--state-dir", default=os.environ.get("RITSU_STATE_DIR", "."))
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("client-add")
    c.add_argument("client_id")
    c.add_argument("--name", required=True)
    c.add_argument("--kind", required=True)
    sub.add_parser("client-list")
    t = sub.add_parser("token-issue")
    t.add_argument("client_id")
    t.add_argument("--expires-at")
    r = sub.add_parser("token-revoke")
    r.add_argument("token_id")
    a = sub.add_parser("publish")
    a.add_argument("server")
    a.add_argument("--tool", action="append")
    pe = sub.add_parser("pending")
    pe.add_argument("server")
    ra = sub.add_parser("rule-add")
    ra.add_argument("client_id")
    ra.add_argument("server")
    ra.add_argument("tool", help="exact tool name or *")
    ra.add_argument("effect", choices=["allow", "deny"])
    rr = sub.add_parser("rule-remove")
    rr.add_argument("rule_id", type=int)
    sub.add_parser("rules")
    o = sub.add_parser("orphans")
    o.add_argument("server")
    args = p.parse_args(argv)

    svc = AuthService(Path(args.db))
    state = Path(args.state_dir)
    try:
        if args.cmd == "client-add":
            svc.create_client(args.client_id, args.name, args.kind)
        elif args.cmd == "client-list":
            for row in svc.list_clients():
                print(
                    row["client_id"],
                    row["kind"],
                    "enabled" if row["enabled"] else "disabled",
                )
        elif args.cmd == "token-issue":
            token_id, plaintext = svc.issue_token(args.client_id, args.expires_at)
            print(f"token_id: {token_id}", file=sys.stderr)
            print(plaintext)  # shown once; not stored
        elif args.cmd == "token-revoke":
            svc.revoke_token(args.token_id)
        elif args.cmd == "publish":
            names = svc.approve_tools(_snapshot(state, args.server), args.tool)
            print("approved:", ", ".join(names))
        elif args.cmd == "pending":
            print("\n".join(svc.pending_tools(_snapshot(state, args.server))))
        elif args.cmd == "rule-add":
            snap = None if args.tool == "*" else _snapshot(state, args.server)
            svc.add_rule(args.client_id, args.server, args.tool, args.effect, snap)
        elif args.cmd == "rule-remove":
            svc.remove_rule(args.rule_id)
        elif args.cmd == "rules":
            for rule in svc.rules():
                print(rule.id, rule.client_id, rule.server, rule.tool, rule.effect)
        elif args.cmd == "orphans":
            for rule in svc.orphan_rules(_snapshot(state, args.server)):
                print(rule.id, rule.client_id, rule.server, rule.tool, rule.effect)
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
