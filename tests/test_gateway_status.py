"""Gateway status file: written by the gateway, read by the admin plane (#25 §0-5)."""

from __future__ import annotations

import grp
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from src.admin.gateway_status import read_gateway_status
from src.gateway import __main__ as gateway_main
from src.gateway.server import Gateway
from src.gateway.status import StatusWriter
from src.gateway.upstream import Upstreams

GROUP = grp.getgrgid(os.getgid()).gr_name
GID = os.getgid()


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_write_once_is_atomic_complete_and_shared_by_group(tmp_path: Path) -> None:
    ups = Upstreams(limit=2)
    ups.acquire("netbox")
    ups.record("netbox", ok=False, kind="timeout")
    ups.record("obsidian", ok=True)
    path = tmp_path / "run" / "status.json"
    StatusWriter(ups.status, path, clock=lambda: 1234.5, gid=GID).write_once()
    doc = json.loads(path.read_text())
    assert doc["generated_at"] == 1234.5
    assert doc["upstreams"]["netbox"]["in_flight"] == 1
    assert doc["upstreams"]["netbox"]["last_error_kind"] == "timeout"
    assert doc["upstreams"]["netbox"]["consecutive_failures"] == 1
    assert doc["upstreams"]["obsidian"]["last_ok"] is not None
    assert mode(path) == 0o640 and path.stat().st_gid == GID
    assert [p.name for p in path.parent.iterdir()] == [
        "status.json"
    ]  # no temp leftovers


def test_status_contains_counters_and_kinds_only(tmp_path: Path) -> None:
    ups = Upstreams(limit=2)
    ups.record("netbox", ok=False, kind="unreachable")
    path = tmp_path / "status.json"
    StatusWriter(ups.status, path).write_once()
    text = path.read_text()
    assert set(json.loads(text)["upstreams"]["netbox"]) == {
        "in_flight",
        "last_ok",
        "last_error",
        "last_error_kind",
        "consecutive_failures",
    }
    assert "http" not in text and "token" not in text.lower()


def test_the_writer_refreshes_periodically_and_stops(tmp_path: Path) -> None:
    ups = Upstreams(limit=2)
    path = tmp_path / "status.json"
    writer = StatusWriter(ups.status, path, interval=0.05)
    writer.start()
    try:
        first = json.loads(path.read_text())[
            "generated_at"
        ]  # written immediately on start
        ups.record("netbox", ok=False, kind="timeout")
        deadline = time.time() + 5
        doc: dict[str, Any] = {}
        while time.time() < deadline:
            doc = json.loads(path.read_text())
            if "netbox" in doc["upstreams"]:
                break
            time.sleep(0.05)
        assert doc["upstreams"]["netbox"]["consecutive_failures"] == 1
        assert doc["generated_at"] > first
    finally:
        writer.stop()
    stopped = path.read_text()
    time.sleep(0.2)
    assert path.read_text() == stopped  # no more writes after stop()


def test_a_write_failure_does_not_stop_the_writer(tmp_path: Path) -> None:
    ups = Upstreams(limit=2)
    target = tmp_path / "d" / "status.json"
    writer = StatusWriter(ups.status, target, interval=0.05)
    writer.start()
    try:
        (tmp_path / "d" / "status.json").unlink()
        (tmp_path / "d").rename(tmp_path / "moved")  # writes now fail
        (tmp_path / "d").write_text("not a directory")
        time.sleep(0.3)
        (tmp_path / "d").unlink()
        (tmp_path / "d").mkdir()  # the problem goes away
        deadline = time.time() + 5
        while time.time() < deadline and not target.exists():
            time.sleep(0.05)
        assert target.exists()  # the thread survived the failures and recovered
    finally:
        writer.stop()


def test_reader_states(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    assert read_gateway_status(path, now=100).state == "unavailable"  # not written yet
    path.write_text(
        json.dumps(
            {
                "generated_at": 100.0,
                "upstreams": {
                    "netbox": {
                        "in_flight": 0,
                        "last_ok": 99.0,
                        "last_error": None,
                        "last_error_kind": None,
                        "consecutive_failures": 0,
                        "secret": "must-not-pass",
                        "url": "http://internal/",
                    },
                    "bad": "not a dict",
                },
            }
        )
    )
    ok = read_gateway_status(path, now=110, max_age=30)
    assert ok.state == "ok" and ok.generated_at == 100.0
    assert set(ok.upstreams) == {"netbox"}  # malformed entries dropped
    assert (
        "secret" not in ok.upstreams["netbox"] and "url" not in ok.upstreams["netbox"]
    )
    assert read_gateway_status(path, now=131, max_age=30).state == "stale"
    for bad in (
        "not json",
        "[]",
        '{"generated_at": "x", "upstreams": {}}',
        '{"upstreams": {}}',
        '{"generated_at": 1, "upstreams": []}',
        '{"generated_at": true, "upstreams": {}}',
    ):
        path.write_text(bad)
        assert read_gateway_status(path, now=1).state == "unavailable", bad


def test_gateway_entry_point_publishes_status_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.client_auth.service import AuthService

    AuthService(tmp_path / "auth.sqlite3")
    status = tmp_path / "run" / "status.json"
    cfg = tmp_path / "gw.toml"
    cfg.write_text(
        f"""[gateway]
allowed_hosts = ["gw.test"]
state_dir = "{tmp_path}"
auth_db = "{tmp_path / "auth.sqlite3"}"
access_log_dir = "{tmp_path / "log"}"
bind = "127.0.0.1"
port = 0
status_file = "{status}"
status_interval = 60
status_group = "{GROUP}"
"""
    )

    expect_published = {"value": True}

    class Dummy:
        server_address = ("127.0.0.1", 0)

        def serve_forever(self) -> None:
            # when configured, the file is published before the gateway starts serving
            assert status.exists() == expect_published["value"]
            raise KeyboardInterrupt

    monkeypatch.setattr(Gateway, "make_server", lambda self: Dummy())
    assert gateway_main.main(["--config", str(cfg)]) == 0
    assert json.loads(status.read_text())["upstreams"] == {}
    assert mode(status) == 0o640 and status.stat().st_gid == GID
    # not configured: no file is written
    other = tmp_path / "plain.toml"
    other.write_text(cfg.read_text().replace(f'status_file = "{status}"', ""))
    status.unlink()
    expect_published["value"] = False
    assert gateway_main.main(["--config", str(other)]) == 0
    assert not status.exists()
