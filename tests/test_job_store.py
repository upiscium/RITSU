"""D1 synthetic-only SQLite Store tests; no scheduler, Provider or live I/O."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from src.job_store import (
    JobSpec,
    JobStore,
    OccurrenceSpec,
    StoreError,
    TriggerKind,
    TriggerSpec,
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
