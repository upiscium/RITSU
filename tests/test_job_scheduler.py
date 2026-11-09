"""D2B synthetic-only synchronous scheduler tests; no real clocks or providers."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import src.job_scheduler as scheduler_module
from src.job_scheduler import JobScheduler, TickReport
from src.job_store import JobSpec, JobStore, StoreError, TriggerSpec

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HOUR_US = 3_600_000_000


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def local(
    year: int, month: int, day: int, hour: int, minute: int, zone: str
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(zone))


def us(instant: datetime) -> int:
    delta = instant.astimezone(UTC) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


class FakeClock:
    def __init__(self, instant: object) -> None:
        self.instant = instant
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        return self.instant


@pytest.fixture
def store(tmp_path: Path) -> Iterator[JobStore]:
    with JobStore(tmp_path / "synthetic.sqlite", create=True) as db:
        yield db


def job(store: JobStore, name: str, created: datetime) -> dict[str, Any]:
    return store.create_job(
        JobSpec(
            job_key=f"job:{name}",
            capability_id="mock.inventory.inspect",
            capability_version="1.0.0",
            operation="inspect",
            effect="read",
            scope_label="synthetic",
            resource_id=f"item:{name}",
            arguments_json='{"source":"synthetic"}',
            actor_ref="not-an-authority",
        ),
        now_us=us(created),
    )


def trigger(
    store: JobStore,
    name: str,
    kind: str,
    *,
    created: datetime,
    run_at: datetime | None = None,
    timezone: str = "Asia/Tokyo",
    hhmm: str = "09:00",
    grace_us: int = HOUR_US,
    job_id: str | None = None,
) -> dict[str, Any]:
    target = job_id or str(job(store, name, created)["job_id"])
    return store.create_trigger(
        TriggerSpec(
            trigger_key=f"trigger:{name}",
            job_id=target,
            kind=kind,  # type: ignore[arg-type]
            run_at_us=us(run_at) if run_at is not None else None,
            timezone_name=timezone if kind == "daily" else None,
            local_hhmm=hhmm if kind == "daily" else None,
            misfire_grace_us=grace_us,
        ),
        now_us=us(created),
    )


def slots(store: JobStore, target: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in store._db.execute(  # synthetic fixture inspection, not D2B source
            "SELECT * FROM occurrences WHERE trigger_id=? ORDER BY slot_key",
            (target["trigger_id"],),
        ).fetchall()
    ]


def no_effects(store: JobStore) -> None:
    for table in ("attempts", "attempt_receipts"):
        assert store._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def assert_code(expected: str, operation: Any) -> None:
    with pytest.raises(StoreError) as exc:
        operation()
    assert exc.value.code == expected


def test_one_shot_exact_due_and_duplicate_tick_without_attempts(
    store: JobStore,
) -> None:
    created = utc(2026, 11, 8)
    due = utc(2026, 11, 9)
    target = trigger(store, "once", "one_shot", created=created, run_at=due)
    clock = FakeClock(due)
    scheduler = JobScheduler(store, clock)
    first = scheduler.tick()
    assert first == TickReport(us(due), 1, 1, 0, 0, 0, False, None)
    assert clock.calls == 1
    again = scheduler.tick()
    assert again.triggers_scanned == 1
    assert again.ready_slots == 0
    assert clock.calls == 2
    assert [
        (x["slot_key"], x["state"], x["scheduled_at_us"]) for x in slots(store, target)
    ] == [(f"once:{us(due)}", "ready", us(due))]
    no_effects(store)


def test_one_shot_future_not_materialized_or_cursor_advanced(store: JobStore) -> None:
    due = utc(2026, 11, 9, 10)
    target = trigger(store, "future", "one_shot", created=utc(2026, 11, 8), run_at=due)
    clock = FakeClock(utc(2026, 11, 9, 9))
    scheduler = JobScheduler(store, clock)
    report = scheduler.tick()
    assert report.ready_slots == report.missed_slots == 0
    assert slots(store, target) == []
    assert store.get_trigger(target["trigger_id"])["cursor_key"] is None  # type: ignore[index]
    clock.instant = due
    assert scheduler.tick().ready_slots == 1


@pytest.mark.parametrize(
    ("lateness_us", "state", "reason"),
    [
        (HOUR_US, "ready", None),
        (HOUR_US + 1, "missed", "MISFIRE_TOO_OLD"),
        (0, "ready", None),
    ],
)
def test_one_shot_grace_inclusive_boundary(
    store: JobStore, lateness_us: int, state: str, reason: str | None
) -> None:
    due = utc(2026, 10, 9, 12)
    target = trigger(store, "edge", "one_shot", created=utc(2026, 10, 8), run_at=due)
    clock = FakeClock(due + timedelta(microseconds=lateness_us))
    report = JobScheduler(store, clock).tick()
    assert report.ready_slots == int(state == "ready")
    assert report.missed_slots == int(state == "missed")
    assert [(x["state"], x["reason_code"]) for x in slots(store, target)] == [
        (state, reason)
    ]


def test_one_shot_created_after_scheduled_skips_without_phantom(
    store: JobStore,
) -> None:
    target = trigger(
        store,
        "precreation",
        "one_shot",
        created=utc(2026, 11, 9, 12),
        run_at=utc(2026, 11, 9, 10),
    )
    report = JobScheduler(store, FakeClock(utc(2026, 11, 9, 13))).tick()
    assert (report.precreation_skips, report.ready_slots, report.missed_slots) == (
        1,
        0,
        0,
    )
    assert slots(store, target) == []
    assert store.get_trigger(target["trigger_id"])["cursor_key"] == (  # type: ignore[index]
        f"once:{us(utc(2026, 11, 9, 10))}"
    )
    assert (
        JobScheduler(store, FakeClock(utc(2026, 11, 9, 14))).tick().precreation_skips
        == 0
    )


def test_two_triggers_for_same_job_are_distinct(store: JobStore) -> None:
    created = utc(2026, 11, 8)
    shared = job(store, "shared", created)
    due = utc(2026, 11, 9, 1)
    a = trigger(
        store, "a", "one_shot", created=created, run_at=due, job_id=shared["job_id"]
    )
    b = trigger(
        store, "b", "one_shot", created=created, run_at=due, job_id=shared["job_id"]
    )
    assert JobScheduler(store, FakeClock(due)).tick().ready_slots == 2
    assert slots(store, a)[0]["occurrence_id"] != slots(store, b)[0]["occurrence_id"]
    no_effects(store)


def test_manual_disabled_and_disabled_job_are_excluded(store: JobStore) -> None:
    created, due = utc(2026, 11, 8), utc(2026, 11, 9)
    manual = trigger(store, "manual", "manual", created=created)
    off_trigger = trigger(store, "off-trigger", "one_shot", created=created, run_at=due)
    off_job = trigger(store, "off-job", "one_shot", created=created, run_at=due)
    enabled = trigger(store, "enabled", "one_shot", created=created, run_at=due)
    store._db.execute(
        "UPDATE triggers SET enabled=0 WHERE trigger_id=?", (off_trigger["trigger_id"],)
    )
    store._db.execute("UPDATE jobs SET enabled=0 WHERE job_id=?", (off_job["job_id"],))
    report = JobScheduler(store, FakeClock(due)).tick()
    assert (report.triggers_scanned, report.ready_slots) == (1, 1)
    for candidate in (manual, off_trigger, off_job):
        assert slots(store, candidate) == []
    assert len(slots(store, enabled)) == 1


def test_non_utc_fake_clock_rejected_before_sql_or_mutation(store: JobStore) -> None:
    target = trigger(
        store,
        "clock-guard",
        "one_shot",
        created=utc(2026, 11, 8),
        run_at=utc(2026, 11, 9),
    )
    for bad in (
        utc(2026, 11, 9).replace(tzinfo=None),
        local(2026, 11, 9, 9, 0, "Asia/Tokyo"),
        "2026-11-09",
        None,
        True,
        123,
    ):
        clock = FakeClock(bad)
        assert_code(
            "INVALID_SCHEDULER_CLOCK",
            lambda clock=clock: JobScheduler(store, clock).tick(),
        )
        assert clock.calls == 1
        assert slots(store, target) == []
    no_effects(store)


def test_negative_clock_is_rejected_and_constructor_validated(store: JobStore) -> None:
    clock = FakeClock(utc(1969, 12, 31, 23, 59))
    assert_code(
        "UNSUPPORTED_SCHEDULER_CLOCK", lambda: JobScheduler(store, clock).tick()
    )
    assert_code("INVALID_SCHEDULER", lambda: JobScheduler(store, None))  # type: ignore[arg-type]
    assert_code(
        "INVALID_SCHEDULER",
        lambda: JobScheduler(object(), clock),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("limit", [0, 33, -1, True, "16", None])
def test_trigger_limit_rejected_before_clock(store: JobStore, limit: object) -> None:
    clock = FakeClock(utc(2026, 11, 9))
    assert_code(
        "INVALID_TRIGGER_LIMIT",
        lambda: JobScheduler(store, clock).tick(trigger_limit=limit),  # type: ignore[arg-type]
    )
    assert clock.calls == 0


def test_invalid_pagination_key_rejected_without_effect(store: JobStore) -> None:
    clock = FakeClock(utc(2026, 11, 9))
    assert_code(
        "INVALID_IDENTITY",
        lambda: JobScheduler(store, clock).tick(after_trigger_id=""),
    )
    assert clock.calls == 1


def test_daily_jst_midnight_uses_local_date_not_utc_day(store: JobStore) -> None:
    created = utc(2026, 11, 8, 0)
    target = trigger(
        store,
        "jst-midnight",
        "daily",
        created=created,
        hhmm="00:00",
        grace_us=HOUR_US,
    )
    clock = FakeClock(utc(2026, 11, 8, 14, 59))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().ready_slots == 0
    assert slots(store, target) == []
    clock.instant = utc(2026, 11, 8, 15)
    assert (
        scheduler.tick().ready_slots == 1
    )  # Nov 8 was a precreation skip, not an occurrence
    assert [s["slot_key"] for s in slots(store, target)] == ["2026-11-09"]
    assert [s["state"] for s in slots(store, target)] == ["ready"]
    assert slots(store, target)[0]["scheduled_at_us"] == us(utc(2026, 11, 8, 15))
    assert store.get_trigger(target["trigger_id"])["cursor_key"] == "2026-11-09"  # type: ignore[index]
    no_effects(store)


def test_daily_future_never_advances_unscanned_date(store: JobStore) -> None:
    target = trigger(
        store,
        "future-day",
        "daily",
        created=utc(2026, 11, 8, 15),
        hhmm="09:00",
    )
    clock = FakeClock(utc(2026, 11, 8, 23, 59))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().ready_slots == 0
    assert slots(store, target) == []
    clock.instant = utc(2026, 11, 9)  # 09:00 JST
    assert scheduler.tick().ready_slots == 1
    assert [x["slot_key"] for x in slots(store, target)] == ["2026-11-09"]


def test_daily_created_after_same_day_wall_time_skips_then_ready(
    store: JobStore,
) -> None:
    created = local(2026, 11, 9, 12, 0, "Asia/Tokyo")
    target = trigger(store, "late-create", "daily", created=created)
    clock = FakeClock(local(2026, 11, 9, 13, 0, "Asia/Tokyo").astimezone(UTC))
    scheduler = JobScheduler(store, clock)
    first = scheduler.tick()
    assert first.precreation_skips == 1
    assert slots(store, target) == []
    clock.instant = local(2026, 11, 10, 9, 0, "Asia/Tokyo").astimezone(UTC)
    second = scheduler.tick()
    assert second.ready_slots == 1
    assert [x["slot_key"] for x in slots(store, target)] == ["2026-11-10"]


def test_new_york_spring_gap_anchor_is_missed_not_runnable(store: JobStore) -> None:
    created = utc(2026, 3, 8, 0)
    target = trigger(
        store,
        "spring",
        "daily",
        created=created,
        timezone="America/New_York",
        hhmm="02:30",
    )
    clock = FakeClock(utc(2026, 3, 8, 6, 59))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().missed_slots == 0
    assert slots(store, target) == []
    clock.instant = utc(2026, 3, 8, 7)
    report = scheduler.tick()
    assert report.missed_slots == 1
    assert report.ready_slots == 0
    assert [
        (x["slot_key"], x["state"], x["reason_code"], x["scheduled_at_us"])
        for x in slots(store, target)
    ] == [("2026-03-08", "missed", "NONEXISTENT_LOCAL_TIME", us(utc(2026, 3, 8, 7)))]
    assert scheduler.tick().missed_slots == 0
    no_effects(store)


def test_new_york_fall_fold_zero_appears_once_across_both_folds(
    store: JobStore,
) -> None:
    created = utc(2026, 11, 1, 0)
    target = trigger(
        store,
        "fall",
        "daily",
        created=created,
        timezone="America/New_York",
        hhmm="01:30",
    )
    clock = FakeClock(utc(2026, 11, 1, 5, 30))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().ready_slots == 1
    clock.instant = utc(2026, 11, 1, 6, 30)
    assert scheduler.tick().ready_slots == 0
    assert [(x["slot_key"], x["scheduled_at_us"]) for x in slots(store, target)] == [
        ("2026-11-01", us(utc(2026, 11, 1, 5, 30)))
    ]
    clock.instant = utc(2026, 11, 2, 6, 30)
    assert scheduler.tick().ready_slots == 1
    assert [x["scheduled_at_us"] for x in slots(store, target)] == [
        us(utc(2026, 11, 1, 5, 30)),
        us(utc(2026, 11, 2, 6, 30)),
    ]
    no_effects(store)


def test_daily_custom_misfire_threshold(store: JobStore) -> None:
    created = utc(2026, 11, 8, 0)
    a = trigger(
        store,
        "strict",
        "daily",
        created=created,
        timezone="Etc/UTC",
        grace_us=0,
        hhmm="09:00",
    )
    b = trigger(
        store,
        "flexible",
        "daily",
        created=created,
        timezone="Etc/UTC",
        grace_us=2 * HOUR_US,
        hhmm="09:00",
    )
    report = JobScheduler(store, FakeClock(utc(2026, 11, 8, 10))).tick()
    assert report.ready_slots == 1
    assert report.missed_slots == 1
    assert slots(store, a)[0]["state"] == "missed"
    assert slots(store, b)[0]["state"] == "ready"


def test_70_day_backlog_processed_32_at_a_time_no_skipped_days(store: JobStore) -> None:
    created = local(2026, 1, 1, 8, 0, "Asia/Tokyo")
    target = trigger(store, "backlog", "daily", created=created)
    clock = FakeClock(local(2026, 3, 12, 9, 0, "Asia/Tokyo").astimezone(UTC))
    scheduler = JobScheduler(store, clock)
    first, second, third = scheduler.tick(), scheduler.tick(), scheduler.tick()
    assert (first.batch_cap_hits, second.batch_cap_hits, third.batch_cap_hits) == (
        1,
        1,
        0,
    )
    assert (first.missed_slots, second.missed_slots, third.missed_slots) == (32, 32, 6)
    assert third.ready_slots == 1
    assert len(slots(store, target)) == 71
    assert slots(store, target)[0]["slot_key"] == "2026-01-01"
    assert slots(store, target)[-1]["slot_key"] == "2026-03-12"
    assert scheduler.tick().ready_slots == 0
    assert scheduler.tick().batch_cap_hits == 0
    no_effects(store)


def test_first_daily_tick_weeks_after_creation_starts_from_creation_date(
    store: JobStore,
) -> None:
    target = trigger(
        store,
        "first-late",
        "daily",
        created=local(2026, 10, 12, 15, 0, "Asia/Tokyo"),
    )
    report = JobScheduler(
        store, FakeClock(local(2026, 11, 2, 9, 0, "Asia/Tokyo").astimezone(UTC))
    ).tick()
    assert report.precreation_skips == 1
    keys = [x["slot_key"] for x in slots(store, target)]
    assert keys[0] == "2026-10-13"
    assert keys[-1] == "2026-11-02"
    assert report.ready_slots == 1


def test_page_sentinel_not_executed_and_resume_keyset(store: JobStore) -> None:
    created, due = utc(2026, 11, 8), utc(2026, 11, 9)
    targets = [
        trigger(store, f"page-{index:02d}", "one_shot", created=created, run_at=due)
        for index in range(21)
    ]
    clock = FakeClock(due)
    scheduler = JobScheduler(store, clock)
    first = scheduler.tick(trigger_limit=16)
    assert first.triggers_scanned == first.ready_slots == 16
    assert first.has_more_triggers is True
    assert first.next_after_trigger_id is not None
    assert sum(len(slots(store, t)) for t in targets) == 16
    second = scheduler.tick(
        after_trigger_id=first.next_after_trigger_id, trigger_limit=16
    )
    assert second.triggers_scanned == second.ready_slots == 5
    assert second.has_more_triggers is False
    assert second.next_after_trigger_id is None
    assert sum(len(slots(store, t)) for t in targets) == 21
    assert scheduler.tick(trigger_limit=16).ready_slots == 0
    assert clock.calls == 3


def test_empty_page_report_still_has_one_clock_read(store: JobStore) -> None:
    clock = FakeClock(utc(2026, 11, 9))
    report = JobScheduler(store, clock).tick()
    assert report.triggers_scanned == 0
    assert report.has_more_triggers is False
    assert clock.calls == 1


def test_backwards_clock_never_rewinds_cursor_or_creates_future_slot(
    store: JobStore,
) -> None:
    target = trigger(
        store,
        "rollback",
        "daily",
        created=local(2026, 11, 8, 8, 0, "Asia/Tokyo"),
    )
    clock = FakeClock(local(2026, 11, 9, 9, 0, "Asia/Tokyo").astimezone(UTC))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().ready_slots == 1
    before = store.get_trigger(target["trigger_id"])
    clock.instant = local(2026, 11, 8, 8, 30, "Asia/Tokyo").astimezone(UTC)
    assert scheduler.tick().ready_slots == 0
    assert store.get_trigger(target["trigger_id"]) == before
    assert len(slots(store, target)) == 2  # first day ready/missed, second ready
    clock.instant = local(2026, 11, 10, 8, 59, "Asia/Tokyo").astimezone(UTC)
    assert scheduler.tick().ready_slots == 0
    assert len(slots(store, target)) == 2
    no_effects(store)


def test_restart_reuses_cursor_and_no_duplicate_occurrence(tmp_path: Path) -> None:
    path = tmp_path / "restart.sqlite"
    created = local(2026, 11, 8, 8, 0, "Asia/Tokyo")
    clock = FakeClock(local(2026, 11, 9, 9, 0, "Asia/Tokyo").astimezone(UTC))
    with JobStore(path, create=True) as first:
        target = trigger(first, "restart", "daily", created=created)
        assert JobScheduler(first, clock).tick().ready_slots == 1
        existing = [(x["slot_key"], x["occurrence_id"]) for x in slots(first, target)]
    with JobStore(path) as recovered:
        report = JobScheduler(recovered, clock).tick()
        assert report.ready_slots == report.missed_slots == 0
        assert [
            (x["slot_key"], x["occurrence_id"]) for x in slots(recovered, target)
        ] == existing
        no_effects(recovered)


def test_second_sqlite_connection_wins_first_and_stale_snapshot_aborts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "conflict.sqlite"
    due = utc(2026, 11, 9, 12)
    with JobStore(path, create=True) as first, JobStore(path) as second:
        target = trigger(
            first, "concurrent", "one_shot", created=utc(2026, 11, 8), run_at=due
        )
        competitor = JobScheduler(second, FakeClock(due))
        original = first.apply_schedule_batch
        wins: list[TickReport] = []

        def competing_commit(*args: Any, **kwargs: Any) -> dict[str, Any]:
            wins.append(competitor.tick())
            return original(*args, **kwargs)

        monkeypatch.setattr(first, "apply_schedule_batch", competing_commit)
        assert_code("STALE_TRIGGER", lambda: JobScheduler(first, FakeClock(due)).tick())
        assert wins[0].ready_slots == 1
        assert len(slots(first, target)) == 1
        assert slots(first, target)[0]["state"] == "ready"
        no_effects(first)


def test_later_trigger_error_preserves_earlier_atomic_batch(
    store: JobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    due = utc(2026, 11, 9)
    created = utc(2026, 11, 8)
    targets = [
        trigger(store, f"late-error-{index}", "one_shot", created=created, run_at=due)
        for index in range(2)
    ]
    ordered = sorted(targets, key=lambda t: t["trigger_id"])
    original = store.apply_schedule_batch
    invoked: list[str] = []

    def fail_second(target_id: str, **kwargs: Any) -> dict[str, Any]:
        invoked.append(target_id)
        if target_id == ordered[-1]["trigger_id"]:
            raise StoreError("SYNTHETIC_SECOND_TRIGGER_FAILURE")
        return original(target_id, **kwargs)

    monkeypatch.setattr(store, "apply_schedule_batch", fail_second)
    assert_code(
        "SYNTHETIC_SECOND_TRIGGER_FAILURE",
        lambda: JobScheduler(store, FakeClock(due)).tick(),
    )
    assert invoked == [ordered[0]["trigger_id"], ordered[1]["trigger_id"]]
    assert len(slots(store, ordered[0])) == 1
    assert slots(store, ordered[1]) == []
    no_effects(store)


def test_scheduler_never_calls_an_executor_policy_or_database_mutator_directly() -> (
    None
):
    source = inspect.getsource(scheduler_module)
    assert "import subprocess" not in source
    assert "import requests" not in source
    assert "import socket" not in source
    assert "from src.policy_gate import" not in source
    assert "from src.capability_registry import" not in source
    assert "._db." not in source
    assert "claim_ready(" not in source
    assert "commit_effect_intent(" not in source
    assert "settle_attempt(" not in source


def test_invalid_clock_rejected_without_trigger_discovery(
    store: JobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trigger(
        store,
        "preflight-guard",
        "one_shot",
        created=utc(2026, 11, 8),
        run_at=utc(2026, 11, 9),
    )

    def forbid_query(**_: Any) -> list[dict[str, Any]]:
        raise AssertionError("clock validation must precede SQLite discovery")

    monkeypatch.setattr(store, "list_enabled_triggers", forbid_query)
    clock = FakeClock(utc(2026, 11, 9).replace(tzinfo=None))
    assert_code("INVALID_SCHEDULER_CLOCK", lambda: JobScheduler(store, clock).tick())
    assert clock.calls == 1
    no_effects(store)


def test_clock_before_trigger_creation_never_materializes_or_advances(
    store: JobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created, due = utc(2026, 11, 9, 12), utc(2026, 11, 10, 12)
    target = trigger(store, "created-future", "one_shot", created=created, run_at=due)
    before = store.get_trigger(target["trigger_id"])
    calls = 0

    def forbid_batch(*_: Any, **__: Any) -> None:
        nonlocal calls
        calls += 1
        raise AssertionError("before-creation clock cannot advance a cursor")

    monkeypatch.setattr(store, "apply_schedule_batch", forbid_batch)
    clock = FakeClock(utc(2026, 11, 9, 11))
    assert JobScheduler(store, clock).tick().ready_slots == 0
    assert calls == 0
    assert slots(store, target) == []
    assert store.get_trigger(target["trigger_id"]) == before
    no_effects(store)


def test_whole_day_timezone_gap_fails_closed_with_unchanged_cursor(
    store: JobStore,
) -> None:
    # Pacific/Apia skipped local 2011-12-30 entirely when changing UTC offset.
    created = local(2011, 12, 29, 8, 0, "Pacific/Apia")
    target = trigger(
        store,
        "apia-skip-day",
        "daily",
        created=created,
        timezone="Pacific/Apia",
        hhmm="09:00",
    )
    clock = FakeClock(local(2011, 12, 29, 9, 0, "Pacific/Apia").astimezone(UTC))
    scheduler = JobScheduler(store, clock)
    assert scheduler.tick().ready_slots == 1
    before = store.get_trigger(target["trigger_id"])
    assert before is not None and before["cursor_key"] == "2011-12-29"
    recorded = slots(store, target)

    clock.instant = local(2011, 12, 31, 9, 0, "Pacific/Apia").astimezone(UTC)
    assert_code("UNSUPPORTED_DAILY_GAP", scheduler.tick)
    assert store.get_trigger(target["trigger_id"]) == before
    assert slots(store, target) == recorded
    no_effects(store)
