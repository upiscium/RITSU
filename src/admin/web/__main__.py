"""``serve`` the admin web, or ``set-password`` (read from stdin or a prompt, never argv)."""

from __future__ import annotations

import argparse
import getpass
import sys
import threading
from pathlib import Path

from src.admin.audit import AuditLog
from src.admin.stacks import ManagedStacks

from .auth import CredentialError, CredentialStore
from .config import load_config
from .server import AdminWeb
from .wiring import build_catalog_ui, build_stacks_ui


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-admin-web")
    p.add_argument("--config", required=True, type=Path)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sp = sub.add_parser("set-password")
    sp.add_argument("user")
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    creds = CredentialStore(cfg.credentials_file, cfg.scrypt_n)
    if args.cmd == "set-password":
        password = (
            sys.stdin.readline().rstrip("\n")
            if not sys.stdin.isatty()
            else getpass.getpass()
        )
        try:
            creds.set_password(args.user, password)
        except CredentialError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    audit = AuditLog(cfg.audit_dir)
    stacks = (
        ManagedStacks(cfg.stacks_root, cfg.managed_stacks) if cfg.stacks_root else None
    )
    stacks_ui = build_stacks_ui(cfg, audit)
    if stacks_ui is not None:
        stacks_ui.start_collector()  # tiles are answered from this, never from docker directly
    web = AdminWeb(
        cfg,
        creds,
        audit,
        stacks=stacks.list if stacks else list,
        ui=stacks_ui,
        catalog_ui=build_catalog_ui(cfg, audit),
    )
    servers = web.make_servers()
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
