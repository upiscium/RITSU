"""Tests for the update flow with health check and rollback (#24 PR4)."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

import pytest

from src.admin.editor import ComposeError, StackEditor
from src.admin.locks import StackBusy, stack_lock
from src.admin.stacks import ManagedStacks, NotManaged
from src.admin.update import (
    FAILED,
    FAILED_NO_ROLLBACK,
    OK,
    ROLLBACK_FAILED,
    ROLLED_BACK,
    Updater,
    make_stack_refresher,
)
from src.mcp_catalog.registry import RegistrationError

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
SECRET = "dummy-" + secrets.token_hex(8)


class FakeOps:
    def __init__(self, d: Path) -> None:
        self.d = d
        self.calls: list[tuple[str, Any]] = []
        self.image = {"app": OLD, "db": OLD}
        self.fail: dict[str, str] = {}
        self.new_health: list[str] = ["healthy"]  # consumed one per ps() after update
        self.rollback_health = "healthy"
        self.overrides: list[dict[str, Any]] = []
        self.record = True
        self._phase = "before"  # before | updated | rolledback
        self._probe = 0

    def ps(self, stack: str) -> list[dict[str, Any]]:
        self.calls.append(("ps", None))
        if self._phase == "before":
            health = "healthy"
        elif self._phase == "updated":
            health = self.new_health[min(self._probe, len(self.new_health) - 1)]
            self._probe += 1
        else:
            health = self.rollback_health
        state = "exited" if health == "exited" else "running"
        h = "" if health in ("exited", "none") else health
        return [
            {"Service": s, "Name": f"{stack}-{s}-1", "State": state, "Health": h}
            for s in sorted(self.image)
        ]

    def images(self, stack: str) -> list[dict[str, Any]]:
        self.calls.append(("images", None))
        if not self.record:
            return []
        return [
            {"ContainerName": f"{stack}-{s}-1", "ID": i} for s, i in self.image.items()
        ]

    def _maybe_fail(self, verb: str) -> None:
        if verb in self.fail:
            raise ComposeError(self.fail[verb])

    def pull(self, stack: str, services: list[str] | None = None) -> str:
        self.calls.append(("pull", services))
        self._maybe_fail("pull")
        return ""

    def build(self, stack: str, services: list[str] | None = None) -> str:
        self.calls.append(("build", services))
        self._maybe_fail("build")
        return ""

    def up(
        self,
        stack: str,
        services: list[str] | None = None,
        override_file: str | None = None,
    ) -> str:
        self.calls.append(("up", override_file))
        if override_file is None:
            self._phase, self._probe = "updated", 0
            for s in self.image:
                self.image[s] = NEW
            self._maybe_fail("up")
            return ""
        data = json.loads(Path(override_file).read_text())
        self.overrides.append(data)
        self._phase = "rolledback"
        self._maybe_fail("rollback_up")
        for s, body in data["services"].items():
            self.image[s] = body["image"]
        return ""


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


@pytest.fixture
def env(
    tmp_path: Path,
) -> tuple[Updater, FakeOps, Path, list[dict[str, Any]], list[int]]:
    root = tmp_path / "stacks"
    d = root / "netbox"
    d.mkdir(parents=True)
    (d / "compose.yml").write_text("{}")
    (d / ".env").write_text(f"NAME=x\nAPI_TOKEN={SECRET}\n")
    ops = FakeOps(d)
    events: list[dict[str, Any]] = []
    refreshed: list[int] = []
    results: dict[str, Any] = {"netbox-mcp": None}

    def refresh(stack: str) -> dict[str, Any]:
        refreshed.append(1)
        return dict(results)

    clock = Clock()
    updater = Updater(
        ManagedStacks(root, ["netbox"]),
        ops,
        refresh,
        events.append,
        pending_tools=lambda server: ["new_tool"],
        health_timeout=10,
        health_interval=2,
        clock=clock.now,
        sleep=clock.sleep,
    )
    updater.results = results  # type: ignore[attr-defined]
    return updater, ops, d, events, refreshed


def verbs(ops: FakeOps) -> list[str]:
    return [c[0] for c in ops.calls if c[0] in ("pull", "build", "up")]


def test_successful_update(env: Any) -> None:
    up, ops, d, events, refreshed = env
    res = up.update("netbox", "admin")
    assert res.status == OK and res.steps == (
        "pull",
        "build",
        "up",
        "health",
        "catalog_refresh",
    )
    assert verbs(ops) == ["pull", "build", "up"]
    assert not (d / ".ritsu" / "override.yml").exists()
    assert refreshed == [1]
    assert res.catalog["netbox-mcp"] == {
        "status": "first_snapshot",
        "unpublished_tools": ["new_tool"],
    }
    assert [e["event"] for e in events] == ["update_started", "update_succeeded"]
    assert events[0]["services"] == ["app", "db"] and events[1]["actor"] == "admin"


# AC-AD-04
def test_unhealthy_update_rolls_back_to_the_previous_images(env: Any) -> None:
    up, ops, d, events, refreshed = env
    ops.new_health = ["unhealthy"]
    res = up.update("netbox", "admin")
    assert res.status == ROLLED_BACK and res.reason == "unhealthy"
    assert res.pinned == ("app", "db")
    assert verbs(ops) == ["pull", "build", "up", "up"]
    assert ops.overrides == [
        {"services": {"app": {"image": OLD}, "db": {"image": OLD}}}
    ]
    assert ops.image == {"app": OLD, "db": OLD}  # old images are running again
    assert not (d / ".ritsu" / "override.yml").exists()  # override removed afterwards
    assert refreshed == [1]  # catalog resynced with the restored containers
    ev = [e for e in events if e["event"] == "update_rolled_back"]
    assert ev and ev[0]["reason"] == "unhealthy" and ev[0]["result"] == ROLLED_BACK


def test_up_failure_also_rolls_back(env: Any) -> None:
    up, ops, _, events, _ = env
    ops.fail["up"] = "container failed to start"
    res = up.update("netbox", "admin")
    assert res.status == ROLLED_BACK and res.reason == "up_failed"
    assert "container failed" in res.message
    assert any(
        e["reason"] == "up_failed" for e in events if e["event"] == "update_rolled_back"
    )


def test_failed_rollback_is_reported(env: Any) -> None:
    up, ops, d, events, _ = env
    ops.new_health = ["unhealthy"]
    ops.rollback_health = "unhealthy"
    res = up.update("netbox", "admin")
    assert res.status == ROLLBACK_FAILED
    assert any(e["event"] == "update_rollback_failed" for e in events)
    assert not (d / ".ritsu" / "override.yml").exists()
    ops.new_health, ops.fail = ["unhealthy"], {"rollback_up": "cannot start"}
    ops._phase = "before"
    assert up.update("netbox", "admin").status == ROLLBACK_FAILED


def test_pull_or_build_failure_changes_nothing(env: Any) -> None:
    up, ops, d, _events, _ = env
    for verb in ("pull", "build"):
        ops.calls.clear()
        ops.fail = {verb: "registry unreachable"}
        res = up.update("netbox", "admin")
        assert res.status == FAILED and res.reason == f"{verb}_failed"
        assert "up" not in verbs(ops)  # containers were never touched
    assert not (d / ".ritsu" / "override.yml").exists()
    assert ops.image == {"app": OLD, "db": OLD}


def test_no_recorded_images_means_no_rollback_possible(env: Any) -> None:
    up, ops, _, events, _ = env
    ops.record = False
    ops.new_health = ["unhealthy"]
    res = up.update("netbox", "admin")
    assert res.status == FAILED_NO_ROLLBACK and res.pinned == ()
    assert verbs(ops) == ["pull", "build", "up"]  # no second `up`
    assert any(e["event"] == "update_failed" for e in events)


def test_health_waits_for_starting_containers_and_times_out(env: Any) -> None:
    up, ops, _, _, _ = env
    ops.new_health = ["starting", "starting", "healthy"]
    assert up.update("netbox", "admin").status == OK
    ops.new_health = ["starting"]  # never becomes healthy within the timeout
    ops._phase = "before"
    res = up.update("netbox", "admin")
    assert res.status == ROLLED_BACK and res.reason == "health_timeout"
    ops.new_health = ["exited"]
    ops._phase = "before"
    assert up.update("netbox", "admin").reason == "unhealthy"


def test_catalog_refresh_failure_triggers_rollback(env: Any) -> None:
    up, _ops, _, _events, refreshed = env
    up.results["netbox-mcp"] = RegistrationError("protocol_error", "bad response")  # type: ignore[attr-defined]
    res = up.update("netbox", "admin")
    assert res.status == ROLLED_BACK and res.reason == "refresh_failed"
    assert "netbox-mcp" in res.message
    assert refreshed == [1, 1]  # once for the check, once to resync after the rollback


def test_secrets_never_reach_audit_or_messages(env: Any) -> None:
    up, ops, _, events, _ = env
    ops.fail["pull"] = f"unauthorized: token {SECRET} rejected"
    res = up.update("netbox", "admin")
    assert SECRET not in res.message and "••••" in res.message
    assert SECRET not in json.dumps(events)


def test_update_is_exclusive_with_editing_and_only_for_managed_stacks(env: Any) -> None:
    up, ops, d, _, _ = env
    with stack_lock(d), pytest.raises(StackBusy):
        up.update("netbox", "admin")
    assert ops.calls == []
    with pytest.raises(NotManaged):
        up.update("other", "admin")
    # the editor uses the same lock, so an edit cannot start mid-update
    editor = StackEditor(ManagedStacks(d.parent, ["netbox"]), runner=None)  # type: ignore[arg-type]
    with stack_lock(d), pytest.raises(StackBusy):
        editor.apply(  # type: ignore[arg-type]
            type("P", (), {"ok": True, "stack": "netbox"})(), "admin"
        )


def test_stack_refresher_only_touches_servers_of_that_stack(tmp_path: Path) -> None:
    class FakeRegistry:
        def __init__(self) -> None:
            self.refreshed: list[str] = []

        def registrations(self) -> dict[str, dict[str, str]]:
            return {
                "a": {"stack": "netbox", "service": "x"},
                "b": {"stack": "other", "service": "y"},
                "c": {"stack": "netbox", "service": "z"},
            }

        def refresh(self, name: str) -> None:
            self.refreshed.append(name)
            if name == "c":
                raise RegistrationError("timeout")

    reg = FakeRegistry()
    out = make_stack_refresher(reg)("netbox")  # type: ignore[arg-type]
    assert reg.refreshed == ["a", "c"]
    assert out["a"] is None and isinstance(out["c"], RegistrationError)


def test_a_container_that_crashes_right_after_start_is_not_reported_healthy(
    env: Any,
) -> None:
    """Found on the acceptance VM: the first poll saw `running` with an empty Health
    (no healthcheck state yet), the container exited a moment later, and the update was
    reported successful."""
    up, ops, _, events, _ = env
    ops.new_health = ["healthy", "exited"]  # looks fine once, then the process dies
    res = up.update("netbox", "admin")
    assert res.status == ROLLED_BACK and res.reason == "unhealthy"
    assert any(e["event"] == "update_rolled_back" for e in events)


def test_success_needs_consecutive_good_polls_and_starting_resets_the_count(
    env: Any,
) -> None:
    up, ops, _, _, _ = env
    ops.new_health = ["healthy", "starting", "healthy", "healthy", "healthy"]
    polls_before = sum(1 for c in ops.calls if c[0] == "ps")
    assert up.update("netbox", "admin").status == OK
    health_polls = (
        sum(1 for c in ops.calls if c[0] == "ps") - polls_before - 1
    )  # -1: image record
    assert health_polls == 5  # the "starting" in the middle restarted the streak of 3


def test_restarting_and_removing_states_are_failures_not_waiting(env: Any) -> None:
    from src.admin.update import _BAD_STATES

    assert {"exited", "dead", "restarting", "removing"} <= set(_BAD_STATES)
