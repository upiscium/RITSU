"""D1 synthetic-only SQLite Store tests; no scheduler, Provider or live I/O."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest

from src.job_store import (
    GuardedMockIntentSnapshot,
    JobSpec,
    JobStore,
    OccurrenceSpec,
    ScanDecision,
    StoreError,
    TriggerKind,
    TriggerSpec,
    _record_fingerprint,
)

NOW = 1_800_000_000_000_000
SHA = "a" * 64


def mock_job(**changes: object) -> JobSpec:
    source: dict[str, Any] = {
        "job_key": "job:demo:one",
        "capability_id": "inventory.inspect",
        "capability_version": "1.0.0",
        "operation": "inspect",
        "effect": "read",
        "scope_label": "inventory:demo",
        "resource_id": "A",
        "arguments_json": '{"item":"A"}',
        "actor_ref": "mock-actor-only-not-auth",
        "max_attempts": 3,
    }
    source.update(changes)
    return JobSpec(**source)  # type: ignore[arg-type]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[JobStore]:
    with JobStore(tmp_path / "ritsu.sqlite", create=True) as store:
        yield store


def must_get_occurrence(db: JobStore, occurrence_id: str) -> dict[str, Any]:
    row = db.get_occurrence(occurrence_id)
    assert row is not None
    return row


def fixture_occurrence(
    db: JobStore,
    *,
    job: JobSpec | None = None,
    trigger_key: str = "manual:one",
    slot: str = "request:1",
    scheduled_at_us: int = NOW,
    deadline_at_us: int | None = None,
) -> dict[str, Any]:
    j = db.create_job(job or mock_job(), now_us=NOW)
    t = db.create_trigger(
        TriggerSpec(trigger_key, str(j["job_id"]), "manual"), now_us=NOW
    )
    return db.materialize_occurrence(
        OccurrenceSpec(str(t["trigger_id"]), 1, slot, scheduled_at_us, deadline_at_us),
        now_us=NOW,
    )


def ready(db: JobStore, occurrence: dict[str, Any], at_us: int = NOW) -> dict[str, Any]:
    return db.move_pre_effect(
        str(occurrence["occurrence_id"]),
        expected_version=int(occurrence["row_version"]),
        next_state="ready",
        at_us=at_us,
    )


def claim(
    db: JobStore,
    occurrence: dict[str, Any],
    *,
    at_us: int = NOW,
    lease_duration: int = 10_000_000,
) -> dict[str, Any]:
    return db.claim_ready(
        str(occurrence["occurrence_id"]),
        expected_version=int(occurrence["row_version"]),
        worker_id="worker:mock",
        at_us=at_us,
        lease_until_us=at_us + lease_duration,
    )


def intent(
    db: JobStore,
    attempt: dict[str, Any],
    at_us: int = NOW + 1,
) -> dict[str, Any]:
    return db.commit_effect_intent(
        str(attempt["attempt_id"]),
        lease_epoch=int(attempt["lease_epoch"]),
        at_us=at_us,
        request_digest=SHA,
    )


def settle(
    db: JobStore,
    attempt: dict[str, Any],
    *,
    outcome: str,
    at_us: int = NOW + 2,
    reason: str = "MOCK_RESULT",
    retry_at_us: int | None = None,
) -> dict[str, Any]:
    return db.settle_attempt(
        str(attempt["attempt_id"]),
        lease_epoch=int(attempt["lease_epoch"]),
        at_us=at_us,
        outcome=outcome,  # type: ignore[arg-type]
        reason_code=reason,
        retry_at_us=retry_at_us,
    )


def assert_code(code: str, call: object) -> None:
    assert callable(call)
    with pytest.raises(StoreError) as exc:
        call()
    assert exc.value.code == code


def test_private_database_bootstrap_and_migration_receipt(db: JobStore) -> None:
    assert db.path.is_file()
    assert db.path.stat().st_mode & 0o077 == 0
    with sqlite3.connect(db.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        v, checksum, at = connection.execute(
            "SELECT version,checksum,applied_at_us FROM schema_migrations"
        ).fetchone()
        assert (v, at) == (1, 0)
        assert len(checksum) == 64
    assert db.get_job("absent") is None


def test_reopen_database_without_schema_rewrite(tmp_path: Path) -> None:
    path = tmp_path / "ritsu.sqlite"
    with JobStore(path, create=True) as store:
        assert store.create_job(mock_job(), now_us=NOW)["job_key"] == "job:demo:one"
        before = store._db.execute("SELECT checksum FROM schema_migrations").fetchone()[
            0
        ]
    with JobStore(path) as store:
        assert (
            store._db.execute("SELECT checksum FROM schema_migrations").fetchone()[0]
            == before
        )
        assert store._db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert store._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_store_is_missing_by_default(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite"
    assert_code("DATABASE_MISSING", lambda: JobStore(path))
    assert not path.exists()


@pytest.mark.parametrize(
    "path_kind",
    ["relative", "file_symlink", "directory", "public_mode", "parent_symlink"],
)
def test_rejects_unsafe_database_paths(
    tmp_path: Path,
    path_kind: str,
) -> None:
    existing = tmp_path / "existing.sqlite"
    existing.touch(mode=0o600)
    match path_kind:
        case "relative":
            source = Path("relative.sqlite")
        case "file_symlink":
            source = tmp_path / "linked.sqlite"
            source.symlink_to(existing)
        case "directory":
            source = tmp_path / "directory.sqlite"
            source.mkdir()
        case "public_mode":
            source = existing
            source.chmod(0o644)
        case _:
            linked_parent = tmp_path / "alias"
            linked_parent.symlink_to(tmp_path)
            source = linked_parent / "new.sqlite"
    expected = (
        "UNSAFE_DATABASE_MODE" if path_kind == "public_mode" else "UNSAFE_DATABASE_PATH"
    )
    assert_code(expected, lambda: JobStore(source, create=True))


def test_future_schema_refused_without_downgrade(tmp_path: Path) -> None:
    path = tmp_path / "future.sqlite"
    with JobStore(path, create=True):
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=700")
    assert_code("INCOMPATIBLE_SCHEMA", lambda: JobStore(path))
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 700


def test_partial_schema_refused_not_auto_repaired(tmp_path: Path) -> None:
    path = tmp_path / "partial.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE jobs(id TEXT)")
    path.chmod(0o600)
    assert_code("PARTIAL_SCHEMA", lambda: JobStore(path))
    with sqlite3.connect(path) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='jobs'"
            ).fetchone()[0]
            == 1
        )
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0


def test_migration_checksum_drift_refused(tmp_path: Path) -> None:
    path = tmp_path / "bad-checksum.sqlite"
    with JobStore(path, create=True):
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE schema_migrations SET checksum=?", ("b" * 64,))
    assert_code("MIGRATION_HISTORY_DRIFT", lambda: JobStore(path))


def test_schema_structure_drift_refused(tmp_path: Path) -> None:
    path = tmp_path / "drift.sqlite"
    with JobStore(path, create=True):
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unreviewed_surprise(v TEXT)")
    assert_code("SCHEMA_DRIFT", lambda: JobStore(path))


def test_unsafe_metadata_and_noncanonical_json_rejected() -> None:
    valid = mock_job()
    assert valid.fingerprint == mock_job().fingerprint
    bad_json = (
        '{"item": "A"}',
        '{"item":"A","item":"B"}',
        '{"item":NaN}',
        '{"item":Infinity}',
        "[]",
        '{"item":"A"}  ',
        '{"item":"A","nested":{"x":"z","x":"a"}}',
        '{"item":"' + ("x" * 17000) + '"}',
    )
    for value in bad_json:
        assert_code(
            "INVALID_ARGUMENTS", lambda value=value: mock_job(arguments_json=value)
        )
    assert_code("INVALID_IDENTITY", lambda: mock_job(job_key=" "))
    assert_code("INVALID_IDENTITY", lambda: mock_job(actor_ref="x" * 129))
    assert_code("INVALID_ATTEMPT_BUDGET", lambda: mock_job(max_attempts=0))
    assert_code("INVALID_ATTEMPT_BUDGET", lambda: mock_job(max_attempts=True))
    assert_code("INVALID_ATTEMPT_BUDGET", lambda: mock_job(max_attempts=11))


def test_job_submission_idempotent_exact_and_conflict(db: JobStore) -> None:
    original = db.create_job(mock_job(), now_us=NOW)
    assert db.create_job(mock_job(), now_us=NOW + 100)["job_id"] == original["job_id"]
    assert db.get_job(str(original["job_id"])) == original
    assert_code(
        "IDEMPOTENCY_CONFLICT",
        lambda: db.create_job(mock_job(resource_id="B"), now_us=NOW),
    )
    assert_code(
        "IDEMPOTENCY_CONFLICT",
        lambda: db.create_job(mock_job(capability_version="2.0.0"), now_us=NOW),
    )
    assert_code(
        "IDEMPOTENCY_CONFLICT",
        lambda: db.create_job(mock_job(arguments_json='{"item":"B"}'), now_us=NOW),
    )
    assert db.get_job(str(original["job_id"])) == original


def test_same_action_different_submission_key_creates_new_blueprint(
    db: JobStore,
) -> None:
    first = db.create_job(mock_job(), now_us=NOW)
    second = db.create_job(mock_job(job_key="job:demo:two"), now_us=NOW)
    assert first["job_id"] != second["job_id"]
    assert first["fingerprint"] == second["fingerprint"]


@pytest.mark.parametrize(
    ("kind", "run", "tz", "hhmm"),
    [
        ("one_shot", None, None, None),
        ("one_shot", NOW, "Asia/Tokyo", None),
        ("daily", None, None, "09:00"),
        ("daily", NOW, "Asia/Tokyo", "09:00"),
        ("daily", None, "Asia/Tokyo", "24:00"),
        ("daily", None, "Not/AnIanaZone", "09:00"),
        ("manual", NOW, None, None),
        ("event", None, None, None),
    ],
)
def test_invalid_trigger_shapes(
    kind: str,
    run: int | None,
    tz: str | None,
    hhmm: str | None,
) -> None:
    with pytest.raises(StoreError):
        TriggerSpec(
            "invalid",
            "job-id",
            cast(TriggerKind, kind),
            run_at_us=run,
            timezone_name=tz,
            local_hhmm=hhmm,
        )  # type: ignore[arg-type]


def test_trigger_daily_zone_and_exact_idempotency(db: JobStore) -> None:
    job = db.create_job(mock_job(), now_us=NOW)
    for zone in ("Asia/Tokyo", "America/New_York"):
        spec = TriggerSpec(
            "daily:" + zone,
            str(job["job_id"]),
            "daily",
            timezone_name=zone,
            local_hhmm="09:30",
        )
        original = db.create_trigger(spec, now_us=NOW)
        assert original["timezone_name"] == zone
        assert original["local_hhmm"] == "09:30"
        assert (
            db.create_trigger(spec, now_us=NOW + 1)["trigger_id"]
            == original["trigger_id"]
        )
        assert_code(
            "IDEMPOTENCY_CONFLICT",
            lambda zone=zone, spec=spec: db.create_trigger(
                TriggerSpec(
                    spec.trigger_key,
                    str(job["job_id"]),
                    "daily",
                    timezone_name=zone,
                    local_hhmm="09:31",
                ),
                now_us=NOW,
            ),
        )


def test_one_shot_trigger_records_utc_timestamp(db: JobStore) -> None:
    job = db.create_job(mock_job(), now_us=NOW)
    t = db.create_trigger(
        TriggerSpec("once", str(job["job_id"]), "one_shot", run_at_us=NOW + 5),
        now_us=NOW,
    )
    assert t["kind"] == "one_shot"
    assert t["run_at_us"] == NOW + 5


def test_occurrence_dedup_exact_slot_and_drift_denied(db: JobStore) -> None:
    one = fixture_occurrence(db)
    j = db.get_job(str(one["job_id"]))
    t = db.get_trigger(str(one["trigger_id"]))
    assert j and t
    same = db.materialize_occurrence(
        OccurrenceSpec(str(t["trigger_id"]), 1, "request:1", NOW), now_us=NOW + 10
    )
    assert same["occurrence_id"] == one["occurrence_id"]
    assert same["row_version"] == one["row_version"]
    assert_code(
        "IDEMPOTENCY_CONFLICT",
        lambda: db.materialize_occurrence(
            OccurrenceSpec(str(t["trigger_id"]), 1, "request:1", NOW + 1), now_us=NOW
        ),
    )
    other = db.materialize_occurrence(
        OccurrenceSpec(str(t["trigger_id"]), 1, "request:2", NOW), now_us=NOW
    )
    assert other["occurrence_id"] != one["occurrence_id"]


def test_generation_mismatch_refuses_slot(db: JobStore) -> None:
    o = fixture_occurrence(db)
    assert_code(
        "GENERATION_MISMATCH",
        lambda: db.materialize_occurrence(
            OccurrenceSpec(str(o["trigger_id"]), 2, "date-2", NOW), now_us=NOW
        ),
    )


def test_unknown_trigger_rejected(db: JobStore) -> None:
    assert_code(
        "TRIGGER_UNAVAILABLE",
        lambda: db.materialize_occurrence(
            OccurrenceSpec("unknown", 1, "slot", NOW), now_us=NOW
        ),
    )


def test_pre_effect_state_machine_rejects_not_due_and_illegal_edges(
    db: JobStore,
) -> None:
    original = fixture_occurrence(db, scheduled_at_us=NOW + 100)
    oid = str(original["occurrence_id"])
    assert_code("NOT_DUE", lambda: ready(db, original))
    assert_code(
        "ILLEGAL_TRANSITION",
        lambda: db.move_pre_effect(
            oid, expected_version=0, next_state="succeeded", at_us=NOW + 100
        ),
    )
    current = ready(db, original, at_us=NOW + 100)
    assert current["state"] == "ready"
    assert_code("STALE_OCCURRENCE", lambda: ready(db, original, at_us=NOW + 100))
    assert_code(
        "ILLEGAL_TRANSITION",
        lambda: db.move_pre_effect(
            oid,
            expected_version=int(current["row_version"]),
            next_state="succeeded",
            at_us=NOW + 100,
        ),
    )


@pytest.mark.parametrize("target", ["cancelled", "missed"])
def test_pending_terminal_state_cannot_revive(db: JobStore, target: str) -> None:
    o = fixture_occurrence(db)
    result = db.move_pre_effect(
        str(o["occurrence_id"]),
        expected_version=0,
        next_state=target,  # type: ignore[arg-type]
        at_us=NOW,
        reason_code="SYNTHETIC_ABORT",
    )
    assert result["state"] == target
    assert_code("ILLEGAL_TRANSITION", lambda: ready(db, result))


def test_blocked_requires_reason_and_cannot_start_executor(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    assert_code(
        "MISSING_REASON",
        lambda: db.move_pre_effect(
            str(o["occurrence_id"]), expected_version=1, next_state="blocked", at_us=NOW
        ),
    )
    blocked = db.move_pre_effect(
        str(o["occurrence_id"]),
        expected_version=1,
        next_state="blocked",
        at_us=NOW,
        reason_code="POLICY_DENY",
    )
    assert blocked["state"] == "blocked"
    assert blocked["reason_code"] == "POLICY_DENY"
    assert db.get_attempts(str(o["occurrence_id"])) == []
    assert_code("STALE_OCCURRENCE", lambda: claim(db, o))


def test_claim_ready_fenced_by_row_version_and_lease(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    attempt = claim(db, o)
    assert attempt["attempt_no"] == 1
    assert attempt["lease_epoch"] == 1
    current = must_get_occurrence(db, str(o["occurrence_id"]))
    assert current is not None and current["state"] == "running"
    assert current["attempt_count"] == 1
    assert_code("STALE_OCCURRENCE", lambda: claim(db, o))
    assert_code(
        "INVALID_LEASE",
        lambda: db.claim_ready(
            str(o["occurrence_id"]),
            expected_version=1,
            worker_id="worker",
            at_us=NOW,
            lease_until_us=NOW,
        ),
    )


def test_two_sqlite_connections_have_single_claim_winner(tmp_path: Path) -> None:
    path = tmp_path / "compete.sqlite"
    with JobStore(path, create=True) as store:
        o = ready(store, fixture_occurrence(store))
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def actor() -> None:
        with JobStore(path) as other:
            barrier.wait(timeout=8)
            try:
                claim(other, o)
                value = "claimed"
            except StoreError as exc:
                value = exc.code
            with lock:
                results.append(value)

    threads = [threading.Thread(target=actor) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=8)
    for thread in threads:
        thread.join(timeout=8)
        assert not thread.is_alive()
    assert sorted(results) == ["STALE_OCCURRENCE", "claimed"]
    with JobStore(path) as store:
        assert len(store.get_attempts(str(o["occurrence_id"]))) == 1


def test_intent_requires_live_lease_and_valid_fingerprint(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o, lease_duration=100)
    assert_code(
        "INVALID_DIGEST",
        lambda: db.commit_effect_intent(
            str(a["attempt_id"]), lease_epoch=1, at_us=NOW + 1, request_digest="bad"
        ),
    )
    assert_code(
        "STALE_LEASE",
        lambda: db.commit_effect_intent(
            str(a["attempt_id"]), lease_epoch=2, at_us=NOW + 1, request_digest=SHA
        ),
    )
    assert_code(
        "STALE_LEASE",
        lambda: db.commit_effect_intent(
            str(a["attempt_id"]), lease_epoch=1, at_us=NOW + 100, request_digest=SHA
        ),
    )
    updated = intent(db, a)
    assert updated["intent_digest"] == SHA
    assert updated["intent_at_us"] == NOW + 1
    assert_code("STALE_LEASE", lambda: intent(db, a))


def test_intent_success_requires_definitive_mock_receipt(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    assert_code("INTENT_REQUIRED", lambda: settle(db, a, outcome="success"))
    intent(db, a)
    receipt = settle(db, a, outcome="success")
    assert receipt["category"] == "success"
    assert receipt["reason_code"] == "MOCK_RESULT"
    assert must_get_occurrence(db, str(o["occurrence_id"]))["state"] == "succeeded"
    assert len(db.get_receipts(str(o["occurrence_id"]))) == 1
    assert_code("STALE_LEASE", lambda: settle(db, a, outcome="success"))
    assert_code("STALE_LEASE", lambda: intent(db, a))


def test_unknown_with_intent_is_quarantined_without_retry(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    intent(db, a)
    receipt = settle(db, a, outcome="unknown", reason="RECEIPT_LOST")
    assert receipt["category"] == "unknown"
    current = must_get_occurrence(db, str(o["occurrence_id"]))
    assert current is not None and current["state"] == "effect_unknown"
    assert current["next_due_at_us"] is None
    assert_code("STALE_OCCURRENCE", lambda: claim(db, o))
    assert db.recover_expired(now_us=NOW + 20_000_000) == []


def test_denied_before_mock_dispatch_never_creates_success(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    receipt = settle(db, a, outcome="denied", reason="APPROVAL_MISSING")
    assert receipt["category"] == "denied"
    assert must_get_occurrence(db, str(o["occurrence_id"]))["state"] == "blocked"
    assert db.get_attempts(str(o["occurrence_id"]))[0]["intent_at_us"] is None
    assert_code("STALE_OCCURRENCE", lambda: claim(db, o))


def test_after_intent_policy_denial_has_no_mock_effect(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    intent(db, a)
    receipt = settle(db, a, outcome="denied", reason="POLICY_CHANGED")
    assert receipt["category"] == "denied"
    assert must_get_occurrence(db, str(o["occurrence_id"]))["state"] == "blocked"


def test_no_effect_failure_can_retry_only_with_bounded_deadline(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db, deadline_at_us=NOW + 20_000_000))
    a = claim(db, o)
    receipt = settle(
        db,
        a,
        outcome="no_effect_failure",
        reason="MOCK_NO_EFFECT",
        retry_at_us=NOW + 5_000_000,
    )
    assert receipt["category"] == "definite_no_effect_failure"
    state = must_get_occurrence(db, str(o["occurrence_id"]))
    assert state is not None and state["state"] == "retry_wait"
    assert state["next_due_at_us"] == NOW + 5_000_000
    assert_code("NOT_DUE", lambda: ready(db, state, NOW + 1_000_000))
    state2 = ready(db, state, NOW + 5_000_000)
    again = claim(db, state2, at_us=NOW + 5_000_000)
    assert again["lease_epoch"] == 2 and again["attempt_no"] == 2
    assert len(db.get_attempts(str(o["occurrence_id"]))) == 2


def test_no_effect_retry_rejected_over_deadline(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db, deadline_at_us=NOW + 5))
    a = claim(db, o)
    assert_code(
        "RETRY_BUDGET_EXCEEDED",
        lambda: settle(db, a, outcome="no_effect_failure", retry_at_us=NOW + 10),
    )
    assert must_get_occurrence(db, str(o["occurrence_id"]))["state"] == "running"
    assert db.get_receipts(str(o["occurrence_id"])) == []


def test_no_effect_failure_without_retry_is_terminal(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    receipt = settle(db, a, outcome="no_effect_failure")
    assert receipt["category"] == "definite_no_effect_failure"
    assert must_get_occurrence(db, str(o["occurrence_id"]))["state"] == "failed"


def test_expired_lease_pre_intent_is_retry_wait_then_reclaim(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o, lease_duration=100)
    assert db.recover_expired(now_us=NOW + 99) == []
    recovered = db.recover_expired(now_us=NOW + 100)
    assert len(recovered) == 1 and recovered[0]["state"] == "retry_wait"
    assert recovered[0]["reason_code"] == "WORKER_LOST_PRE_EFFECT"
    assert db.recover_expired(now_us=NOW + 200) == []
    state = must_get_occurrence(db, str(o["occurrence_id"]))
    assert state is not None and state["state"] == "retry_wait"
    assert state["next_due_at_us"] == NOW + 1_000_100
    assert len(db.get_receipts(str(o["occurrence_id"]))) == 1
    state = ready(db, state, NOW + 1_000_100)
    next_attempt = claim(db, state, at_us=NOW + 1_000_100)
    assert next_attempt["attempt_no"] == 2 and next_attempt["lease_epoch"] == 2
    assert_code("STALE_LEASE", lambda: intent(db, a, at_us=NOW + 2))


def test_expired_lease_after_intent_marks_effect_unknown(tmp_path: Path) -> None:
    db_path = tmp_path / "crash-after-intent.sqlite"
    with JobStore(db_path, create=True) as db:
        o = ready(db, fixture_occurrence(db))
        a = claim(db, o, lease_duration=100)
        intent(db, a)
        assert db.get_receipts(str(o["occurrence_id"])) == []
    with JobStore(db_path) as restarted:
        recovered = restarted.recover_expired(now_us=NOW + 100)
        assert len(recovered) == 1
        assert recovered[0]["state"] == "effect_unknown"
        state = must_get_occurrence(restarted, str(o["occurrence_id"]))
        assert state is not None and state["state"] == "effect_unknown"
        assert state["reason_code"] == "WORKER_LOST_AFTER_INTENT"
        assert state["next_due_at_us"] is None
        assert len(restarted.get_receipts(str(o["occurrence_id"]))) == 1
        assert restarted.recover_expired(now_us=NOW + 1_000_000) == []
        assert_code("STALE_OCCURRENCE", lambda: claim(restarted, o))
    with JobStore(db_path) as second_restart:
        assert (
            must_get_occurrence(second_restart, str(o["occurrence_id"]))["state"]
            == "effect_unknown"
        )
        assert second_restart.recover_expired(now_us=NOW + 2_000_000) == []


def test_two_connections_recovery_single_receipt(tmp_path: Path) -> None:
    path = tmp_path / "recover.sqlite"
    with JobStore(path, create=True) as db:
        o = ready(db, fixture_occurrence(db))
        a = claim(db, o, lease_duration=100)
        intent(db, a)
    outputs = []
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def worker() -> None:
        with JobStore(path) as local:
            barrier.wait(timeout=8)
            found = local.recover_expired(now_us=NOW + 100)
            with lock:
                outputs.append(len(found))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    barrier.wait(timeout=8)
    for t in threads:
        t.join(8)
        assert not t.is_alive()
    assert sorted(outputs) == [0, 1]
    with JobStore(path) as db:
        assert len(db.get_receipts(str(o["occurrence_id"]))) == 1
        assert (
            must_get_occurrence(db, str(o["occurrence_id"]))["state"]
            == "effect_unknown"
        )


def test_exactly_one_outcome_receipt_per_attempt(db: JobStore) -> None:
    o = ready(db, fixture_occurrence(db))
    a = claim(db, o)
    intent(db, a)
    one = settle(db, a, outcome="success")
    assert one["receipt_id"]
    assert_code("STALE_LEASE", lambda: settle(db, a, outcome="success"))
    assert len(db.get_receipts(str(o["occurrence_id"]))) == 1


def test_cancel_before_intent_is_safe_but_running_cancel_is_denied(
    db: JobStore,
) -> None:
    pending = fixture_occurrence(db)
    cancelled = db.move_pre_effect(
        str(pending["occurrence_id"]),
        expected_version=0,
        next_state="cancelled",
        at_us=NOW,
        reason_code="MOCK_CANCEL",
    )
    assert cancelled["state"] == "cancelled"
    assert db.get_attempts(str(cancelled["occurrence_id"])) == []
    # Another stable slot is used for a running attempt.
    second = db.materialize_occurrence(
        OccurrenceSpec(str(pending["trigger_id"]), 1, "request:second", NOW),
        now_us=NOW,
    )
    running_o = ready(db, second)
    a = claim(db, running_o)
    assert_code(
        "ILLEGAL_TRANSITION",
        lambda: db.move_pre_effect(
            str(running_o["occurrence_id"]),
            expected_version=2,
            next_state="cancelled",
            at_us=NOW,
            reason_code="MOCK_CANCEL",
        ),
    )
    intent(db, a)
    assert (
        must_get_occurrence(db, str(running_o["occurrence_id"]))["state"] == "running"
    )


def test_receipts_and_job_history_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "persistent.sqlite"
    with JobStore(path, create=True) as db:
        o = ready(db, fixture_occurrence(db))
        a = claim(db, o)
        intent(db, a)
        receipt = settle(db, a, outcome="success")
    with JobStore(path) as reopened:
        persisted_job = reopened.get_job(str(o["job_id"]))
        persisted_trigger = reopened.get_trigger(str(o["trigger_id"]))
        assert persisted_job is not None and persisted_job["job_key"] == "job:demo:one"
        assert persisted_trigger is not None and persisted_trigger["kind"] == "manual"
        assert (
            must_get_occurrence(reopened, str(o["occurrence_id"]))["state"]
            == "succeeded"
        )
        assert (
            reopened.get_attempts(str(o["occurrence_id"]))[0]["attempt_id"]
            == a["attempt_id"]
        )
        assert (
            reopened.get_receipts(str(o["occurrence_id"]))[0]["receipt_id"]
            == receipt["receipt_id"]
        )


def test_no_sqlite_outbox_or_real_provider_import() -> None:
    import ast

    from src import job_store

    tree = ast.parse(Path(job_store.__file__).read_text())
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            modules.append(node.module or "")
    forbidden = {
        "requests",
        "httpx",
        "socket",
        "subprocess",
        "openai",
        "kubernetes",
        "docker",
    }
    assert not any(name.split(".")[0] in forbidden for name in modules)
    assert not hasattr(JobStore, "run_executor")
    assert not hasattr(JobStore, "start_scheduler")


# Independent security review P2 regressions (source-only, synthetic).


@pytest.mark.parametrize("kind", ["trigger", "view"])
@pytest.mark.parametrize("variant", ["normal", "sqliteX", "SQLiteX"])
def test_unknown_sqlite_executable_schema_objects_fail_closed(
    tmp_path: Path,
    kind: str,
    variant: str,
) -> None:
    path = tmp_path / "schema-drift.sqlite"
    with JobStore(path, create=True) as db:
        o = fixture_occurrence(db)
        original_job = db.get_job(str(o["job_id"]))
        assert original_job is not None and original_job["resource_id"] == "A"
    # All names are fixed synthetic constants, never a user-controlled SQL name.
    name = {
        "normal": "rewrite_target" if kind == "trigger" else "raw_job_view",
        "sqliteX": "sqliteXrewrite" if kind == "trigger" else "sqliteXjobview",
        "SQLiteX": "SQLiteXrewrite" if kind == "trigger" else "SQLiteXjobview",
    }[variant]
    with sqlite3.connect(path) as raw:
        if kind == "trigger":
            raw.executescript(
                f"""
                CREATE TRIGGER {name}
                AFTER UPDATE OF state ON occurrences
                WHEN NEW.state = 'ready'
                BEGIN
                    UPDATE jobs SET resource_id = 'B',
                        arguments_json = '{{"item":"B"}}'
                    WHERE job_id = NEW.job_id;
                END;
                """
            )
        else:
            raw.execute(f"CREATE VIEW {name} AS SELECT * FROM jobs")
    assert_code("SCHEMA_DRIFT", lambda: JobStore(path))
    with sqlite3.connect(path) as raw:
        row = raw.execute("SELECT resource_id FROM jobs").fetchone()
        assert row is not None and row[0] == "A"
        assert raw.execute("SELECT state FROM occurrences").fetchone()[0] == "pending"


def test_private_parent_is_required_even_with_private_database_file(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "public-untrusted"
    parent.mkdir(mode=0o700)
    path = parent / "data.sqlite"
    with JobStore(path, create=True):
        pass
    original = parent.stat().st_mode & 0o777
    parent.chmod(0o777)
    try:
        assert_code("UNSAFE_DATABASE_DIRECTORY", lambda: JobStore(path))
    finally:
        parent.chmod(original)
    with JobStore(path) as db:
        assert db._db.execute("PRAGMA user_version").fetchone()[0] == 1


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_rejects_sqlite_sidecar_symlink(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / "sidecar.sqlite"
    with JobStore(path, create=True):
        pass
    victim = tmp_path / "victim-data"
    victim.write_text("synthetic-only", encoding="utf-8")
    sidecar = Path(str(path) + suffix)
    assert not sidecar.exists()
    sidecar.symlink_to(victim)
    try:
        assert_code("UNSAFE_SQLITE_SIDECAR", lambda: JobStore(path))
        assert victim.read_text(encoding="utf-8") == "synthetic-only"
    finally:
        sidecar.unlink()


def test_rejects_world_readable_sidecar(tmp_path: Path) -> None:
    path = tmp_path / "bad-wal.sqlite"
    with JobStore(path, create=True):
        pass
    sidecar = Path(str(path) + "-wal")
    assert not sidecar.exists()
    sidecar.write_bytes(b"junk")
    sidecar.chmod(0o644)
    try:
        assert_code("UNSAFE_SQLITE_SIDECAR", lambda: JobStore(path))
    finally:
        sidecar.unlink()


def test_healthy_concurrent_first_open_migrates_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "empty-first-open.sqlite"
    path.touch(mode=0o600)
    path.chmod(0o600)
    original = JobStore._initialize
    gate = threading.Barrier(2, timeout=8)
    outcomes: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def synchronized_init(self: JobStore) -> None:
        # Both connections must be fully opened before either can read v0/v1.
        gate.wait(timeout=8)
        original(self)

    monkeypatch.setattr(JobStore, "_initialize", synchronized_init)

    def open_store() -> None:
        try:
            with JobStore(path) as db:
                value = db._db.execute("PRAGMA user_version").fetchone()[0]
                with lock:
                    outcomes.append(str(value))
        except Exception as exc:  # noqa: BLE001 - record test worker failures
            with lock:
                errors.append(type(exc).__name__)

    threads = [threading.Thread(target=open_store) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert errors == []
    assert outcomes == ["1", "1"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1


def test_backward_clock_does_not_claim_previously_ready_future_slot(
    db: JobStore,
) -> None:
    source = fixture_occurrence(db, scheduled_at_us=NOW + 100)
    present = ready(db, source, at_us=NOW + 100)
    oid = str(present["occurrence_id"])
    assert_code("NOT_DUE", lambda: claim(db, present, at_us=NOW))
    current = must_get_occurrence(db, oid)
    assert current["state"] == "ready"
    assert current["attempt_count"] == 0
    assert db.get_attempts(oid) == []
    actual = claim(db, present, at_us=NOW + 100)
    assert actual["created_at_us"] == NOW + 100


def test_backward_clock_cannot_precede_last_state_transition(
    db: JobStore,
) -> None:
    source = fixture_occurrence(db, scheduled_at_us=NOW)
    present = ready(db, source, at_us=NOW + 100)
    assert_code(
        "TIME_ORDER_VIOLATION",
        lambda: claim(db, present, at_us=NOW + 50),
    )
    assert_code(
        "TIME_ORDER_VIOLATION",
        lambda: db.move_pre_effect(
            str(present["occurrence_id"]),
            expected_version=int(present["row_version"]),
            next_state="cancelled",
            reason_code="MOCK_CANCEL",
            at_us=NOW + 50,
        ),
    )
    assert must_get_occurrence(db, str(source["occurrence_id"]))["state"] == "ready"


def test_intent_before_claim_and_receipt_before_intent_fail_without_mutation(
    db: JobStore,
) -> None:
    source = fixture_occurrence(db, scheduled_at_us=NOW + 100)
    present = ready(db, source, at_us=NOW + 100)
    attempt = claim(db, present, at_us=NOW + 100)
    oid = str(source["occurrence_id"])
    assert_code("TIME_ORDER_VIOLATION", lambda: intent(db, attempt, at_us=NOW + 99))
    assert db.get_attempts(oid)[0]["intent_at_us"] is None
    assert db.get_receipts(oid) == []
    intent(db, attempt, at_us=NOW + 101)
    assert_code(
        "TIME_ORDER_VIOLATION",
        lambda: settle(db, attempt, outcome="success", at_us=NOW + 100),
    )
    assert must_get_occurrence(db, oid)["state"] == "running"
    assert db.get_receipts(oid) == []
    result = settle(db, attempt, outcome="success", at_us=NOW + 102)
    assert result["category"] == "success"


def test_recovery_extreme_clock_never_overflows_signed_sqlite_integer(
    db: JobStore,
) -> None:
    original = fixture_occurrence(db)
    present = ready(db, original)
    attempt = claim(db, present, lease_duration=100)
    extreme = 2**63 - 2
    result = db.recover_expired(now_us=extreme)
    assert len(result) == 1
    assert result[0]["state"] == "failed"
    oid = str(original["occurrence_id"])
    assert must_get_occurrence(db, oid)["next_due_at_us"] is None
    assert must_get_occurrence(db, oid)["reason_code"] == "WORKER_LOST_PRE_EFFECT"
    assert db.get_receipts(oid)[0]["category"] == "definite_no_effect_failure"
    assert_code("STALE_LEASE", lambda: intent(db, attempt))


def test_terminal_state_cannot_reopen_with_current_version(db: JobStore) -> None:
    original = fixture_occurrence(db)
    result = db.move_pre_effect(
        str(original["occurrence_id"]),
        expected_version=0,
        next_state="cancelled",
        reason_code="MOCK_CANCEL",
        at_us=NOW,
    )
    assert result["state"] == "cancelled"
    assert_code(
        "ILLEGAL_TRANSITION",
        lambda: db.move_pre_effect(
            str(result["occurrence_id"]),
            expected_version=int(result["row_version"]),
            next_state="ready",
            at_us=NOW,
        ),
    )


def test_attempt_budget_never_grants_auto_retry_on_last_slot(
    db: JobStore,
) -> None:
    original = fixture_occurrence(db, job=mock_job(max_attempts=1))
    present = ready(db, original)
    attempt = claim(db, present)
    assert_code(
        "RETRY_BUDGET_EXCEEDED",
        lambda: settle(
            db,
            attempt,
            outcome="no_effect_failure",
            reason="NO_EFFECT_RETRY_REQUESTED",
            retry_at_us=NOW + 1_000_000,
        ),
    )
    oid = str(original["occurrence_id"])
    assert must_get_occurrence(db, oid)["state"] == "running"
    assert db.get_receipts(oid) == []
    # A definitive failure may still be recorded, without a retry.
    settle(db, attempt, outcome="no_effect_failure")
    assert must_get_occurrence(db, oid)["state"] == "failed"


def test_lost_pre_effect_attempt_cannot_be_settled_after_new_lease(
    db: JobStore,
) -> None:
    original = fixture_occurrence(db)
    present = ready(db, original)
    first = claim(db, present, lease_duration=100)
    db.recover_expired(now_us=NOW + 100)
    retrying = must_get_occurrence(db, str(original["occurrence_id"]))
    present = ready(db, retrying, at_us=NOW + 1_000_100)
    second = claim(db, present, at_us=NOW + 1_000_100)
    assert second["lease_epoch"] > first["lease_epoch"]
    assert_code(
        "STALE_LEASE",
        lambda: settle(db, first, outcome="success", at_us=NOW + 1_000_102),
    )
    assert_code(
        "STALE_LEASE",
        lambda: db.commit_effect_intent(
            str(first["attempt_id"]),
            lease_epoch=int(first["lease_epoch"]),
            request_digest="a" * 64,
            at_us=NOW + 1_000_102,
        ),
    )
    assert must_get_occurrence(db, str(original["occurrence_id"]))["state"] == "running"
    assert len(db.get_receipts(str(original["occurrence_id"]))) == 1


def test_existing_private_db_and_safe_sidecars_are_not_a_reason_to_reject(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private.sqlite"
    with JobStore(path, create=True) as db:
        db.create_job(mock_job(), now_us=NOW)
        assert db._db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert db._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with JobStore(path) as reopened:
        assert reopened._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert path.stat().st_mode & 0o077 == 0


# #4 D2A: bounded local Trigger discovery / atomic occurrence+cursor batches.
# Every test operates on a disposable synthetic local SQLite fixture.


def _d2a_to_us(dt: datetime) -> int:
    interval = dt.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (
        interval.days * 86400 + interval.seconds
    ) * 1_000_000 + interval.microseconds


def _d2a_daily_start() -> int:
    return _d2a_to_us(datetime(2026, 11, 8, 9, 0, tzinfo=ZoneInfo("Asia/Tokyo")))


def _d2a_daily_at(day: date, *, hour: int = 9, minute: int = 0) -> int:
    return _d2a_to_us(
        datetime(
            day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo("Asia/Tokyo")
        )
    )


def _d2a_fixture_daily(
    db: JobStore,
    *,
    created_at: int | None = None,
    grace_us: int = 3_600_000_000,
    local_time: str = "09:00",
) -> dict[str, Any]:
    created = _d2a_daily_start() if created_at is None else created_at
    job = db.create_job(mock_job(job_key="job:d2a:daily"), now_us=created)
    return db.create_trigger(
        TriggerSpec(
            "trigger:d2a:daily",
            str(job["job_id"]),
            "daily",
            timezone_name="Asia/Tokyo",
            local_hhmm=local_time,
            misfire_grace_us=grace_us,
        ),
        now_us=created,
    )


def _d2a_fixture_one_shot(
    db: JobStore,
    *,
    created_at: int = NOW,
    run_at: int | None = None,
    grace_us: int = 3_600_000_000,
) -> dict[str, Any]:
    effective_run = NOW + 600_000_000 if run_at is None else run_at
    job = db.create_job(mock_job(job_key="job:d2a:once"), now_us=created_at)
    return db.create_trigger(
        TriggerSpec(
            "trigger:d2a:once",
            str(job["job_id"]),
            "one_shot",
            run_at_us=effective_run,
            misfire_grace_us=grace_us,
        ),
        now_us=created_at,
    )


def _d2a_apply(
    db: JobStore,
    trigger: dict[str, Any],
    decisions: tuple[ScanDecision, ...],
    *,
    now_us: int,
    next_cursor: str | None = None,
) -> dict[str, Any]:
    return db.apply_schedule_batch(
        str(trigger["trigger_id"]),
        expected_generation=int(trigger["generation"]),
        expected_version=int(trigger["row_version"]),
        expected_fingerprint=str(trigger["fingerprint"]),
        expected_cursor_key=cast(str | None, trigger["cursor_key"]),
        decisions=decisions,
        next_cursor_key=next_cursor,
        now_us=now_us,
    )


def _d2a_one_key(trigger: dict[str, Any]) -> str:
    return f"once:{trigger['run_at_us']}"


def test_d2a_list_enabled_triggers_excludes_manual_and_paginates(db: JobStore) -> None:
    created = _d2a_daily_start()
    job = db.create_job(mock_job(job_key="job:d2a:listing"), now_us=created)
    specs = [
        TriggerSpec(
            f"list:daily:{n}",
            str(job["job_id"]),
            "daily",
            timezone_name="Asia/Tokyo",
            local_hhmm="09:00",
        )
        for n in range(4)
    ]
    specs.append(TriggerSpec("list:manual", str(job["job_id"]), "manual"))
    for spec in specs:
        db.create_trigger(spec, now_us=created)
    all_triggers = db.list_enabled_triggers(limit=64)
    assert len(all_triggers) == 4
    ids = [x["trigger_id"] for x in all_triggers]
    assert ids == sorted(ids)
    assert {x["kind"] for x in all_triggers} == {"daily"}
    first = db.list_enabled_triggers(limit=2)
    second = db.list_enabled_triggers(
        limit=2, after_trigger_id=str(first[-1]["trigger_id"])
    )
    assert [x["trigger_id"] for x in first + second] == ids
    assert db.list_enabled_triggers(limit=1, after_trigger_id=str(ids[-1])) == []
    for limit in (0, 65, True, "1"):
        assert_code(
            "INVALID_LIMIT", lambda limit=limit: db.list_enabled_triggers(limit=limit)
        )
    assert_code(
        "INVALID_IDENTITY", lambda: db.list_enabled_triggers(after_trigger_id="")
    )


def test_d2a_one_shot_same_transaction_occurrence_and_cursor(db: JobStore) -> None:
    trigger = _d2a_fixture_one_shot(db)
    before = db.get_trigger(str(trigger["trigger_id"]))
    assert before is not None and before["cursor_key"] is None
    assert len(db.list_enabled_triggers()) == 1
    due = int(trigger["run_at_us"])
    decision = ScanDecision(_d2a_one_key(trigger), due, "ready")
    assert_code(
        "FUTURE_SCHEDULE_SLOT",
        lambda: _d2a_apply(
            db, trigger, (decision,), now_us=due - 1, next_cursor=decision.slot_key
        ),
    )
    assert db.get_trigger(str(trigger["trigger_id"])) == before
    result = _d2a_apply(
        db,
        trigger,
        (decision,),
        now_us=due,
        next_cursor=decision.slot_key,
    )
    assert result["trigger"]["cursor_key"] == decision.slot_key
    assert result["trigger"]["row_version"] == trigger["row_version"] + 1
    occurrence = result["occurrences"][0]
    assert occurrence["state"] == "ready"
    assert occurrence["slot_key"] == decision.slot_key
    assert occurrence["scheduled_at_us"] == due
    assert db.get_attempts(str(occurrence["occurrence_id"])) == []
    assert db.get_receipts(str(occurrence["occurrence_id"])) == []
    assert_code(
        "STALE_TRIGGER",
        lambda: _d2a_apply(
            db, trigger, (decision,), now_us=due, next_cursor=decision.slot_key
        ),
    )
    current = db.get_trigger(str(trigger["trigger_id"]))
    assert current is not None
    again = _d2a_apply(db, current, (), now_us=due + 1, next_cursor=decision.slot_key)
    assert again["occurrences"] == []
    assert again["trigger"] == current
    assert db.get_trigger(str(trigger["trigger_id"])) == current


def test_d2a_one_shot_misfire_creates_terminal_missed(db: JobStore) -> None:
    t = _d2a_fixture_one_shot(db, grace_us=900_000_000)
    when = int(t["run_at_us"])
    key = _d2a_one_key(t)
    assert_code(
        "MISFIRE_MUST_BE_RECORDED",
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(key, when, "ready"),),
            now_us=when + 900_000_001,
            next_cursor=key,
        ),
    )
    assert_code(
        "MISFIRE_NOT_EXPIRED",
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(key, when, "missed", "MISFIRE_TOO_OLD"),),
            now_us=when + 900_000_000,
            next_cursor=key,
        ),
    )
    result = _d2a_apply(
        db,
        t,
        (ScanDecision(key, when, "missed", "MISFIRE_TOO_OLD"),),
        now_us=when + 900_000_001,
        next_cursor=key,
    )
    assert result["occurrences"][0]["state"] == "missed"
    assert result["occurrences"][0]["next_due_at_us"] is None
    assert result["occurrences"][0]["reason_code"] == "MISFIRE_TOO_OLD"
    assert result["trigger"]["cursor_key"] == key


def test_d2a_one_shot_precreation_skip_does_not_invent_occurrence(db: JobStore) -> None:
    trigger = _d2a_fixture_one_shot(
        db,
        created_at=NOW + 5_000_000,
        run_at=NOW + 2_000_000,
    )
    key = _d2a_one_key(trigger)
    result = _d2a_apply(
        db,
        trigger,
        (ScanDecision(key, NOW + 2_000_000, "skip_precreation", "SKIP_PRECREATION"),),
        now_us=NOW + 5_000_000,
        next_cursor=key,
    )
    assert result["skipped"] == 1
    assert result["occurrences"] == []
    assert result["trigger"]["cursor_key"] == key
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


def test_d2a_daily_two_contiguous_dates_and_one_misfire(db: JobStore) -> None:
    t = _d2a_fixture_daily(db)
    day1 = date(2026, 11, 8)
    day2 = day1 + timedelta(days=1)
    at1, at2 = _d2a_daily_at(day1), _d2a_daily_at(day2)
    now = at2 + 15 * 60 * 1_000_000
    decisions = (
        ScanDecision(day1.isoformat(), at1, "missed", "MISFIRE_TOO_OLD"),
        ScanDecision(day2.isoformat(), at2, "ready"),
    )
    out = _d2a_apply(db, t, decisions, now_us=now, next_cursor=day2.isoformat())
    assert out["trigger"]["cursor_key"] == day2.isoformat()
    assert [r["state"] for r in out["occurrences"]] == ["missed", "ready"]
    assert out["skipped"] == 0
    assert out["occurrences"][0]["reason_code"] == "MISFIRE_TOO_OLD"
    assert out["occurrences"][1]["reason_code"] is None
    assert len({r["occurrence_id"] for r in out["occurrences"]}) == 2
    assert db.get_attempts(str(out["occurrences"][1]["occurrence_id"])) == []


def test_d2a_daily_precreation_then_next_day_ready_without_phantom(
    db: JobStore,
) -> None:
    midday = _d2a_daily_at(date(2026, 11, 8), hour=12)
    t = _d2a_fixture_daily(db, created_at=midday)
    day1 = date(2026, 11, 8)
    day2 = day1 + timedelta(days=1)
    out = _d2a_apply(
        db,
        t,
        (
            ScanDecision(
                day1.isoformat(),
                _d2a_daily_at(day1),
                "skip_precreation",
                "SKIP_PRECREATION",
            ),
            ScanDecision(day2.isoformat(), _d2a_daily_at(day2), "ready"),
        ),
        now_us=_d2a_daily_at(day2) + 1,
        next_cursor=day2.isoformat(),
    )
    assert out["skipped"] == 1
    assert len(out["occurrences"]) == 1
    assert out["occurrences"][0]["slot_key"] == day2.isoformat()
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 1
    assert out["trigger"]["cursor_key"] == day2.isoformat()


def test_d2a_daily_gap_missed_is_never_ready(db: JobStore) -> None:
    # Real America/New_York 2026 spring DST gap at 02:30; the first valid
    # local bookkeeping anchor after the gap is 03:00 EDT (07:00 UTC).
    ny = ZoneInfo("America/New_York")
    day1, day2 = date(2026, 3, 7), date(2026, 3, 8)
    created = _d2a_to_us(datetime(2026, 3, 7, 2, 30, tzinfo=ny))
    job = db.create_job(mock_job(job_key="job:ny:gap"), now_us=created)
    t = db.create_trigger(
        TriggerSpec(
            "trigger:ny:gap",
            str(job["job_id"]),
            "daily",
            timezone_name="America/New_York",
            local_hhmm="02:30",
        ),
        now_us=created,
    )
    anchor = _d2a_to_us(datetime(2026, 3, 8, 3, 0, tzinfo=ny))
    out = _d2a_apply(
        db,
        t,
        (
            ScanDecision(day1.isoformat(), created, "missed", "MISFIRE_TOO_OLD"),
            ScanDecision(day2.isoformat(), anchor, "missed", "NONEXISTENT_LOCAL_TIME"),
        ),
        now_us=anchor,
        next_cursor=day2.isoformat(),
    )
    assert [o["state"] for o in out["occurrences"]] == ["missed", "missed"]
    assert out["occurrences"][1]["reason_code"] == "NONEXISTENT_LOCAL_TIME"
    assert out["occurrences"][1]["scheduled_at_us"] == anchor
    assert out["occurrences"][1]["next_due_at_us"] is None
    assert db.get_attempts(str(out["occurrences"][1]["occurrence_id"])) == []


def test_d2a_noop_requires_exact_unchanged_cursor_and_version(db: JobStore) -> None:
    t = _d2a_fixture_daily(db)
    result = _d2a_apply(db, t, (), now_us=_d2a_daily_start(), next_cursor=None)
    assert result["trigger"] == t
    assert result["occurrences"] == []
    assert_code(
        "INVALID_CURSOR_ADVANCE",
        lambda: _d2a_apply(
            db, t, (), now_us=_d2a_daily_start(), next_cursor="2026-11-08"
        ),
    )


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("duplicate", "DUPLICATE_SCHEDULE_SLOT"),
        ("reordered", "NONCONTIGUOUS_SCHEDULE"),
        ("skipped_date", "NONCONTIGUOUS_SCHEDULE"),
        ("bad_cursor", "INVALID_CURSOR_ADVANCE"),
        ("bad_grammar", "INVALID_SCHEDULE_SLOT"),
        ("different_local_day", "SCHEDULE_TIME_MISMATCH"),
    ],
)
def test_d2a_rejects_malformed_daily_batch_atomically(
    db: JobStore,
    variant: str,
    expected: str,
) -> None:
    t = _d2a_fixture_daily(db)
    d1, d2, d3 = date(2026, 11, 8), date(2026, 11, 9), date(2026, 11, 10)
    a = ScanDecision(d1.isoformat(), _d2a_daily_at(d1), "ready")
    b = ScanDecision(d2.isoformat(), _d2a_daily_at(d2), "ready")
    dec: tuple[ScanDecision, ...]
    if variant == "duplicate":
        dec = (a, a)
    elif variant == "reordered":
        dec = (b, a)
    elif variant == "skipped_date":
        dec = (a, ScanDecision(d3.isoformat(), _d2a_daily_at(d3), "ready"))
    elif variant == "bad_grammar":
        dec = (ScanDecision("2026-11-8", _d2a_daily_at(d1), "ready"),)
    elif variant == "different_local_day":
        dec = (ScanDecision(d1.isoformat(), _d2a_daily_at(d2), "ready"),)
    else:
        dec = (a, b)
    next_cursor = "2026-11-22" if variant == "bad_cursor" else dec[-1].slot_key
    assert_code(
        expected,
        lambda: _d2a_apply(
            db, t, dec, now_us=_d2a_daily_at(d3) + 1, next_cursor=next_cursor
        ),
    )
    assert db.get_trigger(str(t["trigger_id"])) == t
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


def test_d2a_max32_slots_then_continue_from_persisted_cursor(db: JobStore) -> None:
    start_day = date(2026, 11, 8)
    t = _d2a_fixture_daily(db)
    now = _d2a_daily_at(start_day + timedelta(days=40))
    first = tuple(
        ScanDecision(
            (start_day + timedelta(days=i)).isoformat(),
            _d2a_daily_at(start_day + timedelta(days=i)),
            "missed",
            "MISFIRE_TOO_OLD",
        )
        for i in range(32)
    )
    assert_code(
        "INVALID_SCHEDULE_BATCH",
        lambda: _d2a_apply(
            db,
            t,
            first
            + (
                ScanDecision(
                    (start_day + timedelta(days=32)).isoformat(),
                    _d2a_daily_at(start_day + timedelta(days=32)),
                    "missed",
                    "MISFIRE_TOO_OLD",
                ),
            ),
            now_us=now,
            next_cursor=(start_day + timedelta(days=32)).isoformat(),
        ),
    )
    result = _d2a_apply(db, t, first, now_us=now, next_cursor=first[-1].slot_key)
    assert len(result["occurrences"]) == 32
    assert (
        result["trigger"]["cursor_key"] == (start_day + timedelta(days=31)).isoformat()
    )
    day33 = start_day + timedelta(days=32)
    additional = _d2a_apply(
        db,
        result["trigger"],
        (
            ScanDecision(
                day33.isoformat(), _d2a_daily_at(day33), "missed", "MISFIRE_TOO_OLD"
            ),
        ),
        now_us=now,
        next_cursor=day33.isoformat(),
    )
    assert len(additional["occurrences"]) == 1
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 33


def test_d2a_slot_conflict_mid_batch_rolls_back_first_slot(db: JobStore) -> None:
    t = _d2a_fixture_daily(db)
    d1, d2 = date(2026, 11, 8), date(2026, 11, 9)
    at1, at2 = _d2a_daily_at(d1), _d2a_daily_at(d2)
    # Prior D1 materialization of slot2 with a DIFFERENT immutable timestamp.
    preexisting = db.materialize_occurrence(
        OccurrenceSpec(str(t["trigger_id"]), 1, d2.isoformat(), at2 + 1),
        now_us=at1,
    )
    now = at2 + 1
    assert_code(
        "IDEMPOTENCY_CONFLICT",
        lambda: _d2a_apply(
            db,
            t,
            (
                ScanDecision(d1.isoformat(), at1, "missed", "MISFIRE_TOO_OLD"),
                ScanDecision(d2.isoformat(), at2, "ready"),
            ),
            now_us=now,
            next_cursor=d2.isoformat(),
        ),
    )
    assert db.get_trigger(str(t["trigger_id"])) == t
    items = db._db.execute("SELECT * FROM occurrences ORDER BY slot_key").fetchall()
    assert len(items) == 1 and items[0]["occurrence_id"] == preexisting["occurrence_id"]


def test_d2a_sql_error_mid_batch_rolls_back_earlier_insert_and_cursor(
    tmp_path: Path,
) -> None:
    path = tmp_path / "injected-fault.sqlite"
    d1, d2 = date(2026, 11, 8), date(2026, 11, 9)
    with JobStore(path, create=True) as db:
        t = _d2a_fixture_daily(db)
        # This trigger is an explicitly synthetic fault injected *after* the
        # schema has already been opened; it is removed before reopen.
        db._db.execute(
            f"CREATE TRIGGER test_inject_failure BEFORE INSERT ON occurrences "
            f"WHEN NEW.slot_key = '{d2.isoformat()}' "
            "BEGIN SELECT RAISE(ABORT,'synthetic_sql_failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="synthetic_sql_failure"):
            _d2a_apply(
                db,
                t,
                (
                    ScanDecision(
                        d1.isoformat(), _d2a_daily_at(d1), "missed", "MISFIRE_TOO_OLD"
                    ),
                    ScanDecision(d2.isoformat(), _d2a_daily_at(d2), "ready"),
                ),
                now_us=_d2a_daily_at(d2),
                next_cursor=d2.isoformat(),
            )
        assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0
        assert db.get_trigger(str(t["trigger_id"])) == t
        db._db.execute("DROP TRIGGER test_inject_failure")
    with JobStore(path) as reopened:
        assert (
            reopened._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0
        )
        assert reopened.get_trigger(str(t["trigger_id"])) == t


def test_d2a_atomic_batch_survives_restart_as_all_or_none(tmp_path: Path) -> None:
    path = tmp_path / "after-commit.sqlite"
    d1, d2 = date(2026, 11, 8), date(2026, 11, 9)
    with JobStore(path, create=True) as db:
        t = _d2a_fixture_daily(db)
        result = _d2a_apply(
            db,
            t,
            (
                ScanDecision(
                    d1.isoformat(), _d2a_daily_at(d1), "missed", "MISFIRE_TOO_OLD"
                ),
                ScanDecision(d2.isoformat(), _d2a_daily_at(d2), "ready"),
            ),
            now_us=_d2a_daily_at(d2),
            next_cursor=d2.isoformat(),
        )
        ids = [x["occurrence_id"] for x in result["occurrences"]]
    with JobStore(path) as reopened:
        current = reopened.get_trigger(str(t["trigger_id"]))
        assert current is not None and current["cursor_key"] == d2.isoformat()
        assert current["row_version"] == t["row_version"] + 1
        rows = reopened._db.execute(
            "SELECT occurrence_id FROM occurrences ORDER BY slot_key"
        ).fetchall()
        assert [row[0] for row in rows] == ids
        assert reopened._db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        assert (
            reopened._db.execute("SELECT COUNT(*) FROM attempt_receipts").fetchone()[0]
            == 0
        )
        assert_code(
            "STALE_TRIGGER",
            lambda: _d2a_apply(
                reopened,
                t,
                (
                    ScanDecision(
                        d1.isoformat(), _d2a_daily_at(d1), "missed", "MISFIRE_TOO_OLD"
                    ),
                    ScanDecision(d2.isoformat(), _d2a_daily_at(d2), "ready"),
                ),
                now_us=_d2a_daily_at(d2),
                next_cursor=d2.isoformat(),
            ),
        )


def test_d2a_two_concurrent_connections_single_cursor_winner(tmp_path: Path) -> None:
    path = tmp_path / "two-connection.sqlite"
    with JobStore(path, create=True) as db:
        t = _d2a_fixture_one_shot(db)
    key = _d2a_one_key(t)
    decision = ScanDecision(key, int(t["run_at_us"]), "ready")
    barrier = threading.Barrier(3, timeout=8)
    lock = threading.Lock()
    results: list[str] = []
    errors: list[str] = []

    def actor() -> None:
        try:
            with JobStore(path) as local:
                barrier.wait(timeout=8)
                try:
                    _d2a_apply(
                        local,
                        t,
                        (decision,),
                        now_us=int(t["run_at_us"]),
                        next_cursor=key,
                    )
                    outcome = "won"
                except StoreError as exc:
                    outcome = exc.code
                with lock:
                    results.append(outcome)
        except Exception as exc:  # noqa: BLE001 - capture synthetic worker failure
            barrier.abort()
            with lock:
                errors.append(type(exc).__name__)

    threads = [threading.Thread(target=actor) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=8)
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert errors == []
    assert sorted(results) == ["STALE_TRIGGER", "won"]
    with JobStore(path) as reopened:
        cursor = reopened.get_trigger(str(t["trigger_id"]))
        assert cursor is not None and cursor["cursor_key"] == key
        assert cursor["row_version"] == 1
        assert (
            reopened._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 1
        )


@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("generation", "GENERATION_MISMATCH"),
        ("version", "STALE_TRIGGER"),
        ("fingerprint", "TRIGGER_DRIFT"),
        ("cursor", "STALE_CURSOR"),
    ],
)
def test_d2a_rejects_stale_or_mismatched_trigger_lease(
    db: JobStore,
    variant: str,
    expected: str,
) -> None:
    t = _d2a_fixture_one_shot(db)
    key = _d2a_one_key(t)
    kwargs = {
        "expected_generation": t["generation"],
        "expected_version": t["row_version"],
        "expected_fingerprint": t["fingerprint"],
        "expected_cursor_key": t["cursor_key"],
    }
    if variant == "generation":
        kwargs["expected_generation"] = int(t["generation"]) + 1
    elif variant == "version":
        kwargs["expected_version"] = int(t["row_version"]) + 1
    elif variant == "fingerprint":
        kwargs["expected_fingerprint"] = "b" * 64
    else:
        kwargs["expected_cursor_key"] = "once:111"
    assert_code(
        expected,
        lambda: db.apply_schedule_batch(
            str(t["trigger_id"]),
            **kwargs,
            decisions=(ScanDecision(key, int(t["run_at_us"]), "ready"),),
            next_cursor_key=key,
            now_us=int(t["run_at_us"]),
        ),
    )
    assert db.get_trigger(str(t["trigger_id"])) == t
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


@pytest.mark.parametrize("target", ["job", "trigger"])
def test_d2a_disabled_target_between_list_and_commit_aborts(
    db: JobStore,
    target: str,
) -> None:
    t = _d2a_fixture_one_shot(db)
    assert len(db.list_enabled_triggers()) == 1
    if target == "job":
        db._db.execute("UPDATE jobs SET enabled=0 WHERE job_id=?", (t["job_id"],))
        expected = "JOB_UNAVAILABLE"
    else:
        db._db.execute(
            "UPDATE triggers SET enabled=0 WHERE trigger_id=?",
            (t["trigger_id"],),
        )
        expected = "TRIGGER_UNAVAILABLE"
    assert db.list_enabled_triggers() == []
    key = _d2a_one_key(t)
    assert_code(
        expected,
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(key, int(t["run_at_us"]), "ready"),),
            now_us=int(t["run_at_us"]),
            next_cursor=key,
        ),
    )
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


@pytest.mark.parametrize("target", ["job", "trigger"])
def test_d2a_detects_persisted_fingerprint_drift_before_cursor_write(
    db: JobStore,
    target: str,
) -> None:
    t = _d2a_fixture_one_shot(db)
    if target == "job":
        db._db.execute("UPDATE jobs SET resource_id='B' WHERE job_id=?", (t["job_id"],))
        expected = "PERSISTED_JOB_DRIFT"
    else:
        db._db.execute(
            "UPDATE triggers SET run_at_us=run_at_us+1 WHERE trigger_id=?",
            (t["trigger_id"],),
        )
        expected = "PERSISTED_TRIGGER_DRIFT"
    key = _d2a_one_key(t)
    assert_code(
        expected,
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(key, int(t["run_at_us"]), "ready"),),
            now_us=int(t["run_at_us"]),
            next_cursor=key,
        ),
    )
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


def test_d2a_cannot_auto_schedule_manual_trigger(db: JobStore) -> None:
    job = db.create_job(mock_job(job_key="job:d2a:manual"), now_us=NOW)
    t = db.create_trigger(
        TriggerSpec("trigger:d2a:manual", str(job["job_id"]), "manual"),
        now_us=NOW,
    )
    assert db.list_enabled_triggers() == []
    assert_code(
        "TRIGGER_NOT_SCHEDULABLE",
        lambda: db.apply_schedule_batch(
            str(t["trigger_id"]),
            expected_generation=1,
            expected_version=0,
            expected_fingerprint=str(t["fingerprint"]),
            expected_cursor_key=None,
            decisions=(),
            next_cursor_key=None,
            now_us=NOW,
        ),
    )


def test_d2a_never_revives_terminal_succeeded_even_if_cursor_replayed(
    db: JobStore,
) -> None:
    t = _d2a_fixture_one_shot(db)
    key = _d2a_one_key(t)
    at = int(t["run_at_us"])
    out = _d2a_apply(
        db, t, (ScanDecision(key, at, "ready"),), now_us=at, next_cursor=key
    )
    occurrence = out["occurrences"][0]
    attempt = claim(db, occurrence, at_us=at)
    intent(db, attempt, at_us=at + 1)
    settle(db, attempt, outcome="success", at_us=at + 2)
    oid = str(occurrence["occurrence_id"])
    assert must_get_occurrence(db, oid)["state"] == "succeeded"
    # Inject a simulated cursor rollback in a disposable synthetic DB only:
    # replay must not mutate the existing terminal occurrence.
    db._db.execute(
        "UPDATE triggers SET cursor_key=NULL,row_version=row_version+1 "
        "WHERE trigger_id=?",
        (t["trigger_id"],),
    )
    current = db.get_trigger(str(t["trigger_id"]))
    assert current is not None
    replay = _d2a_apply(
        db,
        current,
        (ScanDecision(key, at, "ready"),),
        now_us=at + 3,
        next_cursor=key,
    )
    assert replay["occurrences"][0]["state"] == "succeeded"
    assert replay["occurrences"][0]["occurrence_id"] == oid
    assert must_get_occurrence(db, oid)["state"] == "succeeded"
    assert len(db.get_attempts(oid)) == 1
    assert len(db.get_receipts(oid)) == 1


def test_d2a_skip_precreation_never_allows_future_date(db: JobStore) -> None:
    t = _d2a_fixture_one_shot(db)
    key = _d2a_one_key(t)
    run_at = int(t["run_at_us"])
    assert_code(
        "INVALID_PRECREATION_SKIP",
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(key, run_at, "skip_precreation", "SKIP_PRECREATION"),),
            now_us=run_at,
            next_cursor=key,
        ),
    )
    assert db.get_trigger(str(t["trigger_id"])) == t


def test_d2a_batch_types_and_cursor_bounds_fail_closed(db: JobStore) -> None:
    t = _d2a_fixture_one_shot(db)
    key = _d2a_one_key(t)
    slot = ScanDecision(key, int(t["run_at_us"]), "ready")
    for invalid in ([slot], "not-a-tuple", None, (slot,) * 33):
        assert_code(
            "INVALID_SCHEDULE_BATCH",
            lambda invalid=invalid: db.apply_schedule_batch(
                str(t["trigger_id"]),
                expected_generation=1,
                expected_version=0,
                expected_fingerprint=str(t["fingerprint"]),
                expected_cursor_key=None,
                decisions=invalid,
                next_cursor_key=key,
                now_us=int(t["run_at_us"]),
            ),
        )
    assert db.get_trigger(str(t["trigger_id"])) == t
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


def test_d2a_precreation_skip_refuses_an_existing_occurrence(db: JobStore) -> None:
    trigger = _d2a_fixture_one_shot(
        db,
        created_at=NOW + 5_000_000,
        run_at=NOW + 2_000_000,
    )
    key = _d2a_one_key(trigger)
    preexisting = db.materialize_occurrence(
        OccurrenceSpec(str(trigger["trigger_id"]), 1, key, NOW + 2_000_000),
        now_us=NOW + 5_000_000,
    )
    assert_code(
        "PRECREATION_SLOT_CONFLICT",
        lambda: _d2a_apply(
            db,
            trigger,
            (
                ScanDecision(
                    key, NOW + 2_000_000, "skip_precreation", "SKIP_PRECREATION"
                ),
            ),
            now_us=NOW + 5_000_000,
            next_cursor=key,
        ),
    )
    assert db.get_trigger(str(trigger["trigger_id"])) == trigger
    assert db.get_occurrence(str(preexisting["occurrence_id"])) == preexisting
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 1


def test_d2a_invalid_decision_types_return_stable_error() -> None:
    assert_code(
        "INVALID_SCHEDULE_DECISION",
        lambda: ScanDecision("synthetic", NOW, cast(Any, [])),
    )
    assert_code(
        "INVALID_SCHEDULE_REASON",
        lambda: ScanDecision("synthetic", NOW, "missed", cast(Any, [])),
    )
    assert_code(
        "INVALID_SCHEDULE_REASON",
        lambda: ScanDecision("synthetic", NOW, "ready", "OTHER"),
    )
    assert_code(
        "INVALID_SCHEDULE_REASON",
        lambda: ScanDecision("synthetic", NOW, "missed", "UNRECOGNIZED"),
    )


def test_d2a_rejects_invented_gap_and_wrong_local_hour(db: JobStore) -> None:
    t = _d2a_fixture_daily(db)
    day = date(2026, 11, 8)
    at = _d2a_daily_at(day)
    assert_code(
        "INVALID_GAP_DISPOSITION",
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(day.isoformat(), at, "missed", "NONEXISTENT_LOCAL_TIME"),),
            now_us=at,
            next_cursor=day.isoformat(),
        ),
    )
    assert_code(
        "SCHEDULE_TIME_MISMATCH",
        lambda: _d2a_apply(
            db,
            t,
            (ScanDecision(day.isoformat(), at + 60_000_000, "ready"),),
            now_us=at + 60_000_000,
            next_cursor=day.isoformat(),
        ),
    )
    assert db.get_trigger(str(t["trigger_id"])) == t
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0


def test_d2a_new_york_fold_accepts_only_first_utc_instant(
    db: JobStore,
) -> None:
    ny = ZoneInfo("America/New_York")
    first_date = date(2026, 10, 31)
    fold_date = date(2026, 11, 1)
    start = _d2a_to_us(datetime(2026, 10, 31, 1, 30, tzinfo=ny, fold=0))
    fold0 = _d2a_to_us(datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0))
    fold1 = _d2a_to_us(datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1))
    assert fold0 + 3_600_000_000 == fold1
    job = db.create_job(
        mock_job(job_key="job:d2a:fold"),
        now_us=start,
    )
    t = db.create_trigger(
        TriggerSpec(
            "trigger:d2a:fold",
            str(job["job_id"]),
            "daily",
            timezone_name="America/New_York",
            local_hhmm="01:30",
        ),
        now_us=start,
    )
    bad = (
        ScanDecision(first_date.isoformat(), start, "missed", "MISFIRE_TOO_OLD"),
        ScanDecision(fold_date.isoformat(), fold1, "ready"),
    )
    assert_code(
        "SCHEDULE_TIME_MISMATCH",
        lambda: _d2a_apply(db, t, bad, now_us=fold1, next_cursor=fold_date.isoformat()),
    )
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0
    assert db.get_trigger(str(t["trigger_id"])) == t
    good = (
        ScanDecision(first_date.isoformat(), start, "missed", "MISFIRE_TOO_OLD"),
        ScanDecision(fold_date.isoformat(), fold0, "ready"),
    )
    result = _d2a_apply(
        db,
        t,
        good,
        now_us=fold0,
        next_cursor=fold_date.isoformat(),
    )
    assert [x["state"] for x in result["occurrences"]] == ["missed", "ready"]
    assert result["occurrences"][1]["scheduled_at_us"] == fold0
    assert result["trigger"]["cursor_key"] == fold_date.isoformat()


def test_d2a_precreation_skip_requires_configured_daily_time(db: JobStore) -> None:
    day = date(2026, 11, 8)
    noon = _d2a_daily_at(day, hour=12)
    t = _d2a_fixture_daily(db, created_at=noon)
    wrong = _d2a_daily_at(day, hour=8)
    assert_code(
        "SCHEDULE_TIME_MISMATCH",
        lambda: _d2a_apply(
            db,
            t,
            (
                ScanDecision(
                    day.isoformat(), wrong, "skip_precreation", "SKIP_PRECREATION"
                ),
            ),
            now_us=noon,
            next_cursor=day.isoformat(),
        ),
    )
    assert db._db.execute("SELECT COUNT(*) FROM occurrences").fetchone()[0] == 0
    assert db.get_trigger(str(t["trigger_id"])) == t


# D3A R1: guarded *Store-only* effect intent, strictly synthetic and unexecuted.
# These tests assert no PolicyGate/MockExecutor or real provider calls.


def _d3a_fixture(
    db: JobStore,
    *,
    kind: str = "one_shot",
    name: str = "base",
    grace_us: int = 1_000_000,
    deadline_at_us: int | None = None,
    lease_us: int = 10_000_000,
    claim_delay_us: int = 0,
) -> dict[str, Any]:
    if kind == "daily":
        due = _d2a_to_us(datetime(2026, 11, 9, 9, tzinfo=UTC))
        created = due - 3_600_000_000
    else:
        created = NOW
        due = NOW + 1_000_000
    job = db.create_job(mock_job(job_key=f"job:d3a:{name}"), now_us=created)
    t = db.create_trigger(
        TriggerSpec(
            f"trigger:d3a:{name}",
            str(job["job_id"]),
            kind,  # type: ignore[arg-type]
            run_at_us=due if kind == "one_shot" else None,
            timezone_name="Etc/UTC" if kind == "daily" else None,
            local_hhmm="09:00" if kind == "daily" else None,
            misfire_grace_us=grace_us,
        ),
        now_us=created,
    )
    key = (
        f"once:{due}"
        if kind == "one_shot"
        else "2026-11-09"
        if kind == "daily"
        else f"manual:{name}"
    )
    if kind != "manual" and deadline_at_us is None:
        recorded = db.apply_schedule_batch(
            str(t["trigger_id"]),
            expected_generation=int(t["generation"]),
            expected_version=int(t["row_version"]),
            expected_fingerprint=str(t["fingerprint"]),
            expected_cursor_key=None,
            decisions=(ScanDecision(key, due, "ready"),),
            next_cursor_key=key,
            now_us=due,
        )["occurrences"][0]
    else:
        recorded = db.materialize_occurrence(
            OccurrenceSpec(str(t["trigger_id"]), 1, key, due, deadline_at_us),
            now_us=created,
        )
        recorded = db.move_pre_effect(
            str(recorded["occurrence_id"]),
            expected_version=int(recorded["row_version"]),
            next_state="ready",
            at_us=due,
        )
    return _d3a_claim_prepared(db, recorded, due + claim_delay_us, lease_us)


def _d3a_claim_prepared(
    db: JobStore, occurrence: dict[str, Any], at_us: int, lease_us: int = 10_000_000
) -> dict[str, Any]:
    attempt = db.claim_ready(
        str(occurrence["occurrence_id"]),
        expected_version=int(occurrence["row_version"]),
        worker_id="worker:d3a",
        at_us=at_us,
        lease_until_us=at_us + lease_us,
    )
    current = db.get_occurrence(str(occurrence["occurrence_id"]))
    assert current is not None
    job = db.get_job(str(current["job_id"]))
    trigger = db.get_trigger(str(current["trigger_id"]))
    assert job is not None and trigger is not None
    snap = GuardedMockIntentSnapshot(
        occurrence_id=str(current["occurrence_id"]),
        trigger_id=str(trigger["trigger_id"]),
        job_id=str(job["job_id"]),
        worker_id=str(attempt["worker_id"]),
        generation=int(current["generation"]),
        occurrence_version=int(current["row_version"]),
        trigger_version=int(trigger["row_version"]),
        job_version=int(job["row_version"]),
        job_fingerprint=str(job["fingerprint"]),
        trigger_fingerprint=str(trigger["fingerprint"]),
        action_fingerprint=str(current["action_fingerprint"]),
    )
    return {
        "attempt": attempt,
        "occurrence": current,
        "trigger": trigger,
        "job": job,
        "expected": snap,
        "claimed_at": at_us,
    }


def _d3a_intent(
    db: JobStore,
    case: dict[str, Any],
    *,
    at_us: int | None = None,
    expected: GuardedMockIntentSnapshot | None = None,
) -> dict[str, Any]:
    attempt = case["attempt"]
    return db.commit_guarded_mock_effect_intent(
        str(attempt["attempt_id"]),
        lease_epoch=int(attempt["lease_epoch"]),
        at_us=case["claimed_at"] if at_us is None else at_us,
        request_digest=SHA,
        expected=case["expected"] if expected is None else expected,
    )


def _d3a_reject(
    db: JobStore,
    case: dict[str, Any],
    code: str,
    *,
    at_us: int | None = None,
    expected: GuardedMockIntentSnapshot | None = None,
) -> None:
    assert_code(code, lambda: _d3a_intent(db, case, at_us=at_us, expected=expected))
    attempts = db.get_attempts(str(case["occurrence"]["occurrence_id"]))
    assert len(attempts) == 1 and attempts[0]["intent_at_us"] is None
    assert attempts[0]["intent_digest"] is None
    assert db.get_receipts(str(case["occurrence"]["occurrence_id"])) == []


@pytest.mark.parametrize("kind", ["one_shot", "daily"])
@pytest.mark.parametrize(
    ("late_us", "expected_code"),
    [(0, None), (1_000_000, None), (1_000_001, "EFFECT_DEADLINE_EXCEEDED")],
)
def test_d3a_auto_effect_grace_is_checked_at_intent_not_claim(
    db: JobStore, kind: str, late_us: int, expected_code: str | None
) -> None:
    case = _d3a_fixture(db, kind=kind)
    assert case["occurrence"]["deadline_at_us"] is None
    when = case["claimed_at"] + late_us
    if expected_code is not None:
        _d3a_reject(db, case, expected_code, at_us=when)
    else:
        persisted = _d3a_intent(db, case, at_us=when)
        assert persisted["intent_at_us"] == when
        assert persisted["intent_digest"] == SHA
        assert db.get_receipts(str(case["occurrence"]["occurrence_id"])) == []


@pytest.mark.parametrize(
    ("deadline_delta", "late_us", "expected_code"),
    [
        (None, 0, "MANUAL_DEADLINE_REQUIRED"),
        (1_000_000, 1_000_000, None),
        (1_000_000, 1_000_001, "EFFECT_DEADLINE_EXCEEDED"),
    ],
)
def test_d3a_manual_needs_explicit_durable_deadline_and_inclusive_upper_bound(
    db: JobStore, deadline_delta: int | None, late_us: int, expected_code: str | None
) -> None:
    due = NOW + 1_000_000
    case = _d3a_fixture(
        db,
        kind="manual",
        deadline_at_us=due + deadline_delta if deadline_delta is not None else None,
    )
    when = due + late_us
    if expected_code:
        _d3a_reject(db, case, expected_code, at_us=when)
    else:
        assert _d3a_intent(db, case, at_us=when)["intent_at_us"] == when


def test_d3a_automatic_explicit_deadline_is_stricter_than_grace(db: JobStore) -> None:
    due = NOW + 1_000_000
    case = _d3a_fixture(db, grace_us=2_000_000, deadline_at_us=due + 500_000)
    _d3a_reject(db, case, "EFFECT_DEADLINE_EXCEEDED", at_us=due + 500_001)
    assert _d3a_intent(db, case, at_us=due + 500_000)["intent_at_us"] == due + 500_000


@pytest.mark.parametrize("kind", ["job", "trigger"])
def test_d3a_disabled_job_or_trigger_after_claim_rejected(
    db: JobStore, kind: str
) -> None:
    case = _d3a_fixture(db)
    table, key, row_id, code = (
        ("jobs", "job_id", case["job"]["job_id"], "JOB_UNAVAILABLE")
        if kind == "job"
        else (
            "triggers",
            "trigger_id",
            case["trigger"]["trigger_id"],
            "TRIGGER_UNAVAILABLE",
        )
    )
    db._db.execute(f"UPDATE {table} SET enabled=0 WHERE {key}=?", (row_id,))
    _d3a_reject(db, case, code)


@pytest.mark.parametrize(
    ("kind", "column", "value", "code"),
    [
        ("job", "arguments_json", '{"item":"B"}', "PERSISTED_JOB_DRIFT"),
        ("job", "resource_id", "B", "PERSISTED_JOB_DRIFT"),
        ("job", "capability_version", "1.0.1", "PERSISTED_JOB_DRIFT"),
        ("trigger", "misfire_grace_us", 1_000_001, "PERSISTED_TRIGGER_DRIFT"),
        ("occurrence", "action_fingerprint", "b" * 64, "PERSISTED_OCCURRENCE_DRIFT"),
    ],
)
def test_d3a_stale_immutable_field_without_fingerprint_update_rejected(
    db: JobStore, kind: str, column: str, value: str | int, code: str
) -> None:
    case = _d3a_fixture(db)
    table, key, row_id = {
        "job": ("jobs", "job_id", case["job"]["job_id"]),
        "trigger": ("triggers", "trigger_id", case["trigger"]["trigger_id"]),
        "occurrence": (
            "occurrences",
            "occurrence_id",
            case["occurrence"]["occurrence_id"],
        ),
    }[kind]
    assert column in {
        "arguments_json",
        "resource_id",
        "capability_version",
        "misfire_grace_us",
        "action_fingerprint",
    }
    db._db.execute(f"UPDATE {table} SET {column}=? WHERE {key}=?", (value, row_id))
    _d3a_reject(db, case, code)


def test_d3a_consistently_changed_job_fingerprint_still_rejects_old_claim(
    db: JobStore,
) -> None:
    case = _d3a_fixture(db)
    revised = mock_job(arguments_json='{"item":"B"}')
    db._db.execute(
        "UPDATE jobs SET arguments_json=?,fingerprint=? WHERE job_id=?",
        (revised.arguments_json, revised.fingerprint, case["job"]["job_id"]),
    )
    _d3a_reject(db, case, "JOB_DRIFT")


def test_d3a_consistently_changed_trigger_fingerprint_rejects_old_claim(
    db: JobStore,
) -> None:
    case = _d3a_fixture(db)
    trigger = case["trigger"]
    revised_grace = trigger["misfire_grace_us"] + 200_000
    revised = TriggerSpec(
        trigger["trigger_key"],
        trigger["job_id"],
        trigger["kind"],
        generation=trigger["generation"],
        run_at_us=trigger["run_at_us"],
        timezone_name=trigger["timezone_name"],
        local_hhmm=trigger["local_hhmm"],
        misfire_grace_us=revised_grace,
    )
    db._db.execute(
        "UPDATE triggers SET misfire_grace_us=?,fingerprint=? WHERE trigger_id=?",
        (revised_grace, revised.fingerprint, trigger["trigger_id"]),
    )
    _d3a_reject(db, case, "TRIGGER_DRIFT")


def test_d3a_consistently_changed_occurrence_fingerprint_rejects_stale_claim(
    db: JobStore,
) -> None:
    case = _d3a_fixture(db)
    due = case["claimed_at"]
    tighter = due + 500_000
    fingerprint = _record_fingerprint(
        (
            case["job"]["fingerprint"],
            case["trigger"]["fingerprint"],
            1,
            case["occurrence"]["slot_key"],
            due,
            tighter,
        )
    )
    db._db.execute(
        "UPDATE occurrences SET deadline_at_us=?,action_fingerprint=? "
        "WHERE occurrence_id=?",
        (tighter, fingerprint, case["occurrence"]["occurrence_id"]),
    )
    _d3a_reject(db, case, "OCCURRENCE_DRIFT")


@pytest.mark.parametrize(
    ("table", "key", "code"),
    [
        ("jobs", "job_id", "STALE_JOB"),
        ("triggers", "trigger_id", "STALE_TRIGGER"),
        ("occurrences", "occurrence_id", "STALE_OCCURRENCE"),
    ],
)
def test_d3a_row_version_cas_rejects_changed_snapshots(
    db: JobStore, table: str, key: str, code: str
) -> None:
    case = _d3a_fixture(db)
    obj = {
        "jobs": case["job"],
        "triggers": case["trigger"],
        "occurrences": case["occurrence"],
    }[table]
    db._db.execute(
        f"UPDATE {table} SET row_version=row_version+1 WHERE {key}=?",
        (obj[key],),
    )
    _d3a_reject(db, case, code)


def test_d3a_trigger_generation_reconfiguration_after_claim_rejected(
    db: JobStore,
) -> None:
    case = _d3a_fixture(db)
    db._db.execute(
        "UPDATE triggers SET generation=2 WHERE trigger_id=?",
        (case["trigger"]["trigger_id"],),
    )
    _d3a_reject(db, case, "GENERATION_MISMATCH")


@pytest.mark.parametrize("mutation", ["worker", "attempt_no", "lease_epoch"])
def test_d3a_attempt_ownership_fenced_after_claim(db: JobStore, mutation: str) -> None:
    case = _d3a_fixture(db)
    if mutation == "worker":
        db._db.execute(
            "UPDATE attempts SET worker_id='worker:other' WHERE attempt_id=?",
            (case["attempt"]["attempt_id"],),
        )
    elif mutation == "attempt_no":
        db._db.execute(
            "UPDATE occurrences SET attempt_count=2 WHERE occurrence_id=?",
            (case["occurrence"]["occurrence_id"],),
        )
    else:
        db._db.execute(
            "UPDATE occurrences SET lease_epoch=2 WHERE occurrence_id=?",
            (case["occurrence"]["occurrence_id"],),
        )
    _d3a_reject(db, case, "STALE_LEASE")


def test_d3a_snapshot_cannot_be_reused_for_another_attempt(
    db: JobStore,
) -> None:
    first = _d3a_fixture(db, name="a")
    second = _d3a_fixture(db, name="b")
    _d3a_reject(db, first, "GUARDED_BINDING_MISMATCH", expected=second["expected"])


@pytest.mark.parametrize(
    ("change", "value", "error"),
    [
        ("generation", 0, "INVALID_GENERATION"),
        ("generation", 2**63, "INVALID_GENERATION"),
        ("generation", True, "INVALID_GENERATION"),
        ("occurrence_version", -1, "INVALID_SNAPSHOT_VERSION"),
        ("job_version", True, "INVALID_SNAPSHOT_VERSION"),
        ("trigger_fingerprint", "bad", "INVALID_DIGEST"),
        ("worker_id", "", "INVALID_IDENTITY"),
    ],
)
def test_d3a_snapshot_validation_is_strict(
    db: JobStore, change: str, value: object, error: str
) -> None:
    case = _d3a_fixture(db)
    assert_code(error, lambda: replace(case["expected"], **{change: value}))
    assert (
        db.get_attempts(str(case["occurrence"]["occurrence_id"]))[0]["intent_at_us"]
        is None
    )


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("lease_epoch", 2, "STALE_LEASE"),
        ("lease_epoch", True, "STALE_LEASE"),
        ("at_us", -1, "INVALID_TIME"),
        ("request_digest", "not-hex", "INVALID_DIGEST"),
        ("expected", None, "INVALID_GUARDED_SNAPSHOT"),
    ],
)
def test_d3a_call_validation_cannot_write_intent(
    db: JobStore, field: str, value: object, code: str
) -> None:
    case = _d3a_fixture(db)
    arguments: dict[str, Any] = {
        "lease_epoch": case["attempt"]["lease_epoch"],
        "at_us": case["claimed_at"],
        "request_digest": SHA,
        "expected": case["expected"],
    }
    arguments[field] = value
    assert_code(
        code,
        lambda: db.commit_guarded_mock_effect_intent(
            case["attempt"]["attempt_id"], **arguments
        ),
    )
    assert (
        db.get_attempts(str(case["occurrence"]["occurrence_id"]))[0]["intent_at_us"]
        is None
    )


def test_d3a_rewind_after_claim_is_rejected_without_intent(db: JobStore) -> None:
    case = _d3a_fixture(db, kind="manual", deadline_at_us=NOW + 6_000_000)
    _d3a_reject(db, case, "TIME_ORDER_VIOLATION", at_us=case["claimed_at"] - 1)


def test_d3a_at_lease_expiry_is_exclusive(db: JobStore) -> None:
    case = _d3a_fixture(db)
    _d3a_reject(db, case, "STALE_LEASE", at_us=case["attempt"]["lease_until_us"])


def test_d3a_repeat_guarded_intent_never_authorizes_a_second_call(db: JobStore) -> None:
    case = _d3a_fixture(db)
    first = _d3a_intent(db, case)
    assert first["intent_at_us"] == case["claimed_at"]
    assert_code("STALE_LEASE", lambda: _d3a_intent(db, case))
    oid = case["occurrence"]["occurrence_id"]
    assert len(db.get_attempts(str(oid))) == 1
    assert db.get_receipts(str(oid)) == []


def test_d3a_guarded_post_intent_crash_recovery_stays_unknown(tmp_path: Path) -> None:
    path = tmp_path / "guarded-crash.sqlite"
    with JobStore(path, create=True) as first:
        case = _d3a_fixture(first)
        _d3a_intent(first, case)
        oid = str(case["occurrence"]["occurrence_id"])
        expiry = case["attempt"]["lease_until_us"]
    with JobStore(path) as reopened:
        recovered = reopened.recover_expired(now_us=expiry)
        assert len(recovered) == 1
        assert recovered[0]["state"] == "effect_unknown"
        assert reopened.get_occurrence(oid)["state"] == "effect_unknown"  # type: ignore[index]
        assert len(reopened.get_receipts(oid)) == 1
        assert reopened.recover_expired(now_us=expiry + 1) == []


@pytest.mark.parametrize(
    ("bad_key", "bad_time", "code"),
    [(True, False, "INVALID_SCHEDULE_SLOT"), (False, True, "INVALID_SCHEDULE_SLOT")],
)
def test_d3a_one_shot_exact_slot_and_nominal_time_required(
    db: JobStore, bad_key: bool, bad_time: bool, code: str
) -> None:
    due = NOW + 1_000_000
    created = NOW
    j = db.create_job(mock_job(job_key="d3a:forge:once"), now_us=created)
    t = db.create_trigger(
        TriggerSpec("d3a:forge:once", str(j["job_id"]), "one_shot", run_at_us=due),
        now_us=created,
    )
    key = f"once:{due + 1}" if bad_key else f"once:{due}"
    slot_time = due + 1 if bad_time else due
    o = db.materialize_occurrence(
        OccurrenceSpec(str(t["trigger_id"]), 1, key, slot_time),
        now_us=created,
    )
    ready_o = db.move_pre_effect(
        o["occurrence_id"],
        expected_version=o["row_version"],
        next_state="ready",
        at_us=slot_time,
    )
    case = _d3a_claim_prepared(db, ready_o, slot_time)
    _d3a_reject(db, case, code)


def test_d3a_forged_ready_dst_gap_rejected_even_with_matching_digest(
    db: JobStore,
) -> None:
    zone = ZoneInfo("America/New_York")
    created = _d2a_to_us(datetime(2026, 3, 7, 2, 30, tzinfo=zone))
    anchor = _d2a_to_us(datetime(2026, 3, 8, 3, 0, tzinfo=zone))
    j = db.create_job(mock_job(job_key="d3a:gap"), now_us=created)
    t = db.create_trigger(
        TriggerSpec(
            "d3a:gap",
            str(j["job_id"]),
            "daily",
            timezone_name="America/New_York",
            local_hhmm="02:30",
        ),
        now_us=created,
    )
    o = db.materialize_occurrence(
        OccurrenceSpec(t["trigger_id"], 1, "2026-03-08", anchor),
        now_us=anchor,
    )
    pending = db.move_pre_effect(
        o["occurrence_id"],
        expected_version=o["row_version"],
        next_state="ready",
        at_us=anchor,
    )
    case = _d3a_claim_prepared(db, pending, anchor)
    _d3a_reject(db, case, "NONEXISTENT_LOCAL_TIME")


def test_d3a_forged_daily_second_fall_fold_rejected(db: JobStore) -> None:
    created = _d2a_to_us(datetime(2026, 11, 1, tzinfo=UTC))
    wrong_second = _d2a_to_us(datetime(2026, 11, 1, 6, 30, tzinfo=UTC))
    j = db.create_job(mock_job(job_key="d3a:fall"), now_us=created)
    t = db.create_trigger(
        TriggerSpec(
            "d3a:fall",
            str(j["job_id"]),
            "daily",
            timezone_name="America/New_York",
            local_hhmm="01:30",
        ),
        now_us=created,
    )
    o = db.materialize_occurrence(
        OccurrenceSpec(t["trigger_id"], 1, "2026-11-01", wrong_second),
        now_us=wrong_second,
    )
    pending = db.move_pre_effect(
        o["occurrence_id"],
        expected_version=o["row_version"],
        next_state="ready",
        at_us=wrong_second,
    )
    case = _d3a_claim_prepared(db, pending, wrong_second)
    _d3a_reject(db, case, "SCHEDULE_TIME_MISMATCH")


def test_d3a_malformed_manual_occurrence_without_due_cannot_execute(
    db: JobStore,
) -> None:
    # The legacy pending/ready transition cannot create an early claim.
    created = NOW
    j = db.create_job(mock_job(job_key="d3a:manual:future"), now_us=created)
    t = db.create_trigger(
        TriggerSpec("d3a:manual:future", str(j["job_id"]), "manual"),
        now_us=created,
    )
    due = created + 1_000_000
    o = db.materialize_occurrence(
        OccurrenceSpec(t["trigger_id"], 1, "manual:future", due, due + 2_000_000),
        now_us=created,
    )
    ready_o = db.move_pre_effect(
        o["occurrence_id"],
        expected_version=o["row_version"],
        next_state="ready",
        at_us=due,
    )
    assert_code(
        "NOT_DUE",
        lambda: db.claim_ready(
            ready_o["occurrence_id"],
            expected_version=ready_o["row_version"],
            worker_id="worker:d3a",
            at_us=due - 1,
            lease_until_us=due + 1_000_000,
        ),
    )
    assert db.get_attempts(str(o["occurrence_id"])) == []


def test_d3a_precreation_schedule_refused_after_claim(db: JobStore) -> None:
    due = NOW + 1_000_000
    created = due + 1_000_000
    j = db.create_job(mock_job(job_key="d3a:precreation"), now_us=created)
    t = db.create_trigger(
        TriggerSpec("d3a:precreation", str(j["job_id"]), "one_shot", run_at_us=due),
        now_us=created,
    )
    o = db.materialize_occurrence(
        OccurrenceSpec(t["trigger_id"], 1, f"once:{due}", due),
        now_us=created,
    )
    ready_o = db.move_pre_effect(
        o["occurrence_id"],
        expected_version=o["row_version"],
        next_state="ready",
        at_us=created,
    )
    case = _d3a_claim_prepared(db, ready_o, created)
    _d3a_reject(db, case, "PRECREATION_SLOT")


def test_d3a_effect_deadline_overflow_is_fail_closed(db: JobStore) -> None:
    ceiling = 2**63 - 1
    created, due = ceiling - 1_000_000, ceiling - 500_000
    job = db.create_job(mock_job(job_key="d3a:overflow"), now_us=created)
    t = db.create_trigger(
        TriggerSpec(
            "d3a:overflow",
            str(job["job_id"]),
            "one_shot",
            run_at_us=due,
            misfire_grace_us=1_000_000,
        ),
        now_us=created,
    )
    out = db.apply_schedule_batch(
        t["trigger_id"],
        expected_generation=1,
        expected_version=t["row_version"],
        expected_fingerprint=t["fingerprint"],
        expected_cursor_key=None,
        decisions=(ScanDecision(f"once:{due}", due, "ready"),),
        next_cursor_key=f"once:{due}",
        now_us=due,
    )
    case = _d3a_claim_prepared(db, out["occurrences"][0], due, lease_us=10_000)
    _d3a_reject(db, case, "EFFECT_DEADLINE_OVERFLOW")


def test_d3a_lease_epoch_mismatch_prevents_write(db: JobStore) -> None:
    case = _d3a_fixture(db)
    assert_code(
        "STALE_LEASE",
        lambda: db.commit_guarded_mock_effect_intent(
            case["attempt"]["attempt_id"],
            lease_epoch=case["attempt"]["lease_epoch"] + 1,
            at_us=case["claimed_at"],
            request_digest=SHA,
            expected=case["expected"],
        ),
    )
    assert (
        db.get_attempts(str(case["occurrence"]["occurrence_id"]))[0]["intent_at_us"]
        is None
    )


def test_d3a_two_connections_compete_for_single_guarded_intent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "guarded-race.sqlite"
    with JobStore(path, create=True) as first:
        case = _d3a_fixture(first)
        snapshot = case["expected"]
        attempt = case["attempt"]
        at_us = case["claimed_at"]
        oid = case["occurrence"]["occurrence_id"]

    barrier = threading.Barrier(3)
    outputs: list[str] = []
    lock = threading.Lock()

    def contender() -> None:
        with JobStore(path) as other:
            barrier.wait(timeout=8)
            try:
                other.commit_guarded_mock_effect_intent(
                    attempt["attempt_id"],
                    lease_epoch=attempt["lease_epoch"],
                    at_us=at_us,
                    request_digest=SHA,
                    expected=snapshot,
                )
                outcome = "won"
            except StoreError as exc:
                outcome = exc.code
            with lock:
                outputs.append(outcome)

    runners = [threading.Thread(target=contender) for _ in range(2)]
    for runner in runners:
        runner.start()
    barrier.wait(timeout=8)
    for runner in runners:
        runner.join(timeout=8)
        assert not runner.is_alive()
    assert sorted(outputs) == ["STALE_LEASE", "won"]
    with JobStore(path) as reopened:
        attempts = reopened.get_attempts(str(oid))
        assert len(attempts) == 1 and attempts[0]["intent_at_us"] == at_us
        assert reopened.get_receipts(str(oid)) == []


def test_d3a_sql_abort_during_guarded_update_rolls_back_entire_intent(
    db: JobStore,
) -> None:
    case = _d3a_fixture(db)
    db._db.execute(
        "CREATE TEMP TRIGGER synthetic_d3a_abort AFTER UPDATE OF intent_at_us "
        "ON attempts BEGIN SELECT RAISE(ABORT,'synthetic_d3a_abort'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic_d3a_abort"):
        _d3a_intent(db, case)
    db._db.execute("DROP TRIGGER temp.synthetic_d3a_abort")
    _d3a_reject(
        db, case, "EFFECT_DEADLINE_EXCEEDED", at_us=case["claimed_at"] + 1_000_001
    )
    assert _d3a_intent(db, case)["intent_at_us"] == case["claimed_at"]


def test_d3a_no_execution_approval_or_network_hook_in_new_store_method() -> None:
    import inspect

    method = inspect.getsource(JobStore.commit_guarded_mock_effect_intent)
    for forbidden in (
        "import socket",
        "import requests",
        "import subprocess",
        "PolicyGate(",
        "MockExecutor(",
        ".invoke(",
        "urlopen(",
        "os.system(",
        "self.commit_effect_intent(",
    ):
        assert forbidden not in method
    assert "BEGIN IMMEDIATE" in inspect.getsource(JobStore._tx)


def test_d3a_ignored_zero_row_conditional_update_rolls_back(
    db: JobStore,
) -> None:
    """A zero-row conditional UPDATE must not masquerade as admission."""
    case = _d3a_fixture(db)
    db._db.execute(
        "CREATE TEMP TRIGGER synthetic_d3a_ignore BEFORE UPDATE OF intent_at_us "
        "ON attempts BEGIN SELECT RAISE(IGNORE); END"
    )
    _d3a_reject(db, case, "STALE_LEASE")
    db._db.execute("DROP TRIGGER temp.synthetic_d3a_ignore")
    assert _d3a_intent(db, case)["intent_at_us"] == case["claimed_at"]


def test_d3a_rewind_after_late_claim_still_after_schedule_rejected(
    db: JobStore,
) -> None:
    """A time between schedule and claim cannot be admitted postclaim."""
    case = _d3a_fixture(db, claim_delay_us=100_000)
    due = NOW + 1_000_000
    assert case["claimed_at"] == due + 100_000
    assert case["claimed_at"] - 1 >= due
    _d3a_reject(db, case, "TIME_ORDER_VIOLATION", at_us=case["claimed_at"] - 1)


def test_d3a_recovered_pre_intent_auto_retry_beyond_grace_is_not_an_effect_grant(
    db: JobStore,
) -> None:
    """Nullable D2A deadline must NOT turn a recovered retry into open-ended intent."""
    case = _d3a_fixture(db, grace_us=500_000, lease_us=1_000)
    oid = str(case["occurrence"]["occurrence_id"])
    expiry = int(case["attempt"]["lease_until_us"])
    recovery = db.recover_expired(now_us=expiry)
    assert len(recovery) == 1 and recovery[0]["state"] == "retry_wait"
    waiting = db.get_occurrence(oid)
    assert waiting is not None and waiting["deadline_at_us"] is None
    retry_at = waiting["next_due_at_us"]
    assert retry_at is not None and retry_at > case["claimed_at"] + 500_000

    ready_again = db.move_pre_effect(
        oid,
        expected_version=int(waiting["row_version"]),
        next_state="ready",
        at_us=retry_at,
    )
    retried = _d3a_claim_prepared(db, ready_again, retry_at)
    assert retried["attempt"]["attempt_no"] == 2
    assert_code("EFFECT_DEADLINE_EXCEEDED", lambda: _d3a_intent(db, retried))
    attempts = db.get_attempts(oid)
    assert len(attempts) == 2
    assert attempts[0]["intent_at_us"] is None
    assert attempts[1]["intent_at_us"] is None
    receipts = db.get_receipts(oid)
    assert len(receipts) == 1
    assert receipts[0]["category"] == "definite_no_effect_failure"
