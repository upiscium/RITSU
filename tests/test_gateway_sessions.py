"""Gateway sessions expire and are bounded (found via Muse's per-call re-initialization, #26)."""

from __future__ import annotations

from src.gateway.sessions import SessionTable


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def table(
    clock: Clock, idle: float = 100, total: int = 50, per_client: int = 10
) -> SessionTable:
    return SessionTable(
        idle=idle, max_sessions=total, max_per_client=per_client, clock=clock
    )


def test_binding_to_actor_and_server_is_unchanged() -> None:
    clock = Clock()
    t = table(clock)
    sid = t.create("muse", "netbox", "up-1")
    s = t.get(sid, "muse", "netbox")
    assert s is not None and s.upstream_sid == "up-1"
    assert t.get(sid, "other", "netbox") is None  # another client
    assert t.get(sid, "muse", "obsidian") is None  # another server
    assert t.get("nope", "muse", "netbox") is None
    t.delete(sid)
    assert t.get(sid, "muse", "netbox") is None and len(t) == 0
    t.delete(sid)  # deleting twice is harmless


def test_idle_sessions_expire_and_use_keeps_them_alive() -> None:
    clock = Clock()
    t = table(clock, idle=100)
    kept, dropped = t.create("muse", "netbox", None), t.create("muse", "netbox", None)
    clock.t = 90
    assert (
        t.get(kept, "muse", "netbox") is not None
    )  # activity restarts the idle window
    clock.t = 150  # 'dropped' has been idle for 150s, 'kept' for 60s
    assert t.get(dropped, "muse", "netbox") is None
    assert t.get(kept, "muse", "netbox") is not None
    clock.t = 400
    assert t.get(kept, "muse", "netbox") is None


def test_a_client_that_never_deletes_cannot_grow_the_table() -> None:
    """Muse re-initializes on every call and does not send DELETE."""
    clock = Clock()
    t = table(clock, idle=100, total=1000, per_client=20)
    for i in range(5000):
        clock.t = i * 0.01
        t.create("muse", "netbox", None)
    assert len(t) <= 20  # bounded by the per-client cap, however many calls are made
    clock.t += 1000
    t.create("muse", "netbox", None)  # idle ones are purged on the next create
    assert len(t) == 1


def test_one_client_cannot_push_out_another_clients_sessions() -> None:
    clock = Clock()
    t = table(clock, total=1000, per_client=5)
    quiet = [t.create("suzka", "netbox", None) for _ in range(3)]
    for _ in range(100):
        t.create("muse", "netbox", None)
    assert all(t.get(sid, "suzka", "netbox") is not None for sid in quiet)
    assert len(t) == 3 + 5


def test_the_total_cap_evicts_the_least_recently_used() -> None:
    clock = Clock()
    t = table(clock, total=3, per_client=100)
    a = t.create("c1", "s", None)
    b = t.create("c2", "s", None)
    c = t.create("c3", "s", None)
    clock.t = 1
    assert t.get(a, "c1", "s") is not None  # a is now the most recently used
    t.create("c4", "s", None)  # evicts b, the least recently used
    assert t.get(b, "c2", "s") is None
    assert t.get(a, "c1", "s") is not None and t.get(c, "c3", "s") is not None
    assert len(t) == 3


def test_a_mismatched_lookup_does_not_keep_a_session_alive() -> None:
    clock = Clock()
    t = table(clock, idle=100)
    sid = t.create("muse", "netbox", None)
    clock.t = 90
    assert t.get(sid, "other", "netbox") is None  # wrong client: no touch
    clock.t = 150
    assert t.get(sid, "muse", "netbox") is None  # so it expired on schedule
