"""Administrator CLI for the catalog: list / show / preview / refresh.

``preview`` fetches the live upstream answer and shows it against the stored
snapshot without saving or publishing anything. Until the discovery adapter
exists (#24), the upstream URL is taken from the stored snapshot's ``source``.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .labels import Candidate
from .registry import RegistrationError, Registry
from .snapshot import CatalogDiff, CatalogSnapshot


def _print_snapshot(s: CatalogSnapshot) -> None:
    print(f"server={s.server} fetched_at={s.fetched_at} hash={s.hash[:12]}")
    for t in s.tools:
        kind = "read" if not t.effect.is_write else "WRITE"
        first = (t.description.splitlines() or [""])[0][:70]
        print(f"  {t.name:32} {kind:5} {t.hash[:8]}  {first}")
    if s.resources or s.prompts:
        print(
            f"  (resources={len(s.resources)} prompts={len(s.prompts)} -- not exposed in v1)"
        )


def _print_diff(d: CatalogDiff | None) -> None:
    if d is None:
        print("no stored snapshot to compare with")
    elif d.empty:
        print("no difference from the stored snapshot")
    else:
        print(f"added={list(d.added)} removed={list(d.removed)}")
        for name, fields in d.changed:
            print(f"changed: {name} ({', '.join(fields)})")
        if d.other_changed:
            print("server info / capabilities / resources / prompts changed")


def _registry(state_dir: Path, name: str) -> Registry:
    stored = Registry(
        state_dir, resolver=lambda s, v: Candidate(s, v, name, "", "")
    ).get(name)
    source = stored.source if stored else ""
    endpoint = (stored.endpoint if stored else None) or ""

    def resolver(stack: str, service: str) -> Candidate:
        # Interim (no compose access): keep the declared endpoint recorded at registration.
        return Candidate(stack, service, name, endpoint, source)

    return Registry(state_dir, resolver)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ritsu-catalog")
    p.add_argument("--state-dir", default=os.environ.get("RITSU_STATE_DIR", "."))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for c in ("show", "preview", "refresh"):
        sub.add_parser(c).add_argument("server")
    args = p.parse_args(argv)
    state = Path(args.state_dir)
    try:
        if args.cmd == "list":
            for s in Registry(
                state, lambda a, b: Candidate(a, b, "", "", "")
            ).list_catalog():
                print(s.server, len(s.tools), "tools", s.hash[:12])
            return 0
        reg = _registry(state, args.server)
        if args.cmd == "show":
            snap = reg.get(args.server)
            if snap is None:
                raise RegistrationError("not_in_catalog", args.server)
            _print_snapshot(snap)
        elif args.cmd == "preview":
            live, diff = reg.preview(args.server)
            print("== LIVE upstream response (nothing saved, nothing published) ==")
            _print_snapshot(live)
            _print_diff(diff)
        else:
            _print_diff(reg.refresh(args.server))
            print("snapshot updated; new/changed tools stay unpublished until approved")
    except RegistrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
