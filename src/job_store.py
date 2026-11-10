"""Offline, single-host SQLite Job Store (D1); no scheduler or executor.

This module stores *mock* job/trigger/occurrence/attempt/receipt state. It does
not authenticate an actor, grant a Policy Gate permission, dispatch a Provider,
schedule a background task or establish exactly-once external effects.

SQLite uniqueness and transactions protect local bookkeeping only. An attempt
with a durable effect intent but no conclusive receipt is effect_unknown and
must never be automatically redispatched. The later #4 D3 runner must obtain
fresh trusted mock identity and revalidate Policy Gate immediately before an
in-process MockExecutor call. Stored actor_ref is NEVER authorization.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_SCHEMA_VERSION = 1
_MAX_JSON_BYTES = 16 * 1024
_MAX_IDENT_BYTES = 128
_MAX_ATTEMPTS = 10
_MAX_LEASE_US = 60 * 60 * 1_000_000
_MAX_RETRY_DELAY_US = 24 * 60 * 60 * 1_000_000
_DEFAULT_MISFIRE_US = 60 * 60 * 1_000_000
_MAX_SCHEDULE_BATCH = 32
_MAX_TRIGGER_PAGE = 64

Status = Literal[
    "pending",
    "ready",
    "running",
    "retry_wait",
    "succeeded",
    "failed",
    "blocked",
    "cancelled",
    "effect_unknown",
    "missed",
]
TriggerKind = Literal["manual", "one_shot", "daily"]
Outcome = Literal["success", "denied", "no_effect_failure", "unknown"]

_DDL = (
    """CREATE TABLE schema_migrations (
       version INTEGER PRIMARY KEY CHECK(version > 0),
       checksum TEXT NOT NULL CHECK(length(checksum) = 64),
       applied_at_us INTEGER NOT NULL CHECK(applied_at_us >= 0)
    )""",
    """CREATE TABLE jobs (
       job_id TEXT PRIMARY KEY,
       job_key TEXT NOT NULL UNIQUE,
       fingerprint TEXT NOT NULL CHECK(length(fingerprint) = 64),
       capability_id TEXT NOT NULL,
       capability_version TEXT NOT NULL,
       operation TEXT NOT NULL,
       effect TEXT NOT NULL,
       scope_label TEXT NOT NULL,
       resource_id TEXT NOT NULL,
       arguments_json TEXT NOT NULL,
       actor_ref TEXT NOT NULL,
       max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 10),
       created_at_us INTEGER NOT NULL CHECK(created_at_us >= 0),
       enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
       row_version INTEGER NOT NULL DEFAULT 0 CHECK(row_version >= 0)
    )""",
    """CREATE TABLE triggers (
       trigger_id TEXT PRIMARY KEY,
       trigger_key TEXT NOT NULL UNIQUE,
       job_id TEXT NOT NULL REFERENCES jobs(job_id),
       kind TEXT NOT NULL CHECK(kind IN ('manual','one_shot','daily')),
       generation INTEGER NOT NULL CHECK(generation > 0),
       fingerprint TEXT NOT NULL CHECK(length(fingerprint) = 64),
       run_at_us INTEGER,
       timezone_name TEXT,
       local_hhmm TEXT,
       misfire_grace_us INTEGER NOT NULL CHECK(misfire_grace_us >= 0),
       cursor_key TEXT,
       created_at_us INTEGER NOT NULL CHECK(created_at_us >= 0),
       enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
       row_version INTEGER NOT NULL DEFAULT 0 CHECK(row_version >= 0),
       CHECK ((kind='manual' AND run_at_us IS NULL AND timezone_name IS NULL AND local_hhmm IS NULL)
          OR (kind='one_shot' AND run_at_us IS NOT NULL AND timezone_name IS NULL AND local_hhmm IS NULL)
          OR (kind='daily' AND run_at_us IS NULL AND timezone_name IS NOT NULL AND local_hhmm IS NOT NULL))
    )""",
    """CREATE TABLE occurrences (
       occurrence_id TEXT PRIMARY KEY,
       trigger_id TEXT NOT NULL REFERENCES triggers(trigger_id),
       job_id TEXT NOT NULL REFERENCES jobs(job_id),
       generation INTEGER NOT NULL CHECK(generation > 0),
       slot_key TEXT NOT NULL,
       scheduled_at_us INTEGER NOT NULL CHECK(scheduled_at_us >= 0),
       deadline_at_us INTEGER,
       action_fingerprint TEXT NOT NULL CHECK(length(action_fingerprint) = 64),
       state TEXT NOT NULL CHECK(state IN (
           'pending','ready','running','retry_wait','succeeded','failed',
           'blocked','cancelled','effect_unknown','missed')),
       reason_code TEXT,
       attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
       lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK(lease_epoch >= 0),
       next_due_at_us INTEGER,
       row_version INTEGER NOT NULL DEFAULT 0 CHECK(row_version >= 0),
       created_at_us INTEGER NOT NULL CHECK(created_at_us >= 0),
       updated_at_us INTEGER NOT NULL CHECK(updated_at_us >= 0),
       UNIQUE(trigger_id, generation, slot_key)
    )""",
    """CREATE TABLE attempts (
       attempt_id TEXT PRIMARY KEY,
       occurrence_id TEXT NOT NULL REFERENCES occurrences(occurrence_id),
       attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
       lease_epoch INTEGER NOT NULL CHECK(lease_epoch > 0),
       worker_id TEXT NOT NULL,
       lease_until_us INTEGER NOT NULL CHECK(lease_until_us >= 0),
       state TEXT NOT NULL CHECK(state IN (
           'running','succeeded','failed','blocked','effect_unknown')),
       intent_at_us INTEGER,
       intent_digest TEXT,
       finished_at_us INTEGER,
       reason_code TEXT,
       created_at_us INTEGER NOT NULL CHECK(created_at_us >= 0),
       UNIQUE(occurrence_id, attempt_no),
       UNIQUE(occurrence_id, lease_epoch),
       CHECK ((intent_at_us IS NULL AND intent_digest IS NULL)
          OR (intent_at_us IS NOT NULL AND intent_digest IS NOT NULL))
    )""",
    """CREATE TABLE attempt_receipts (
       receipt_id TEXT PRIMARY KEY,
       attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
       occurrence_id TEXT NOT NULL REFERENCES occurrences(occurrence_id),
       category TEXT NOT NULL CHECK(category IN (
           'success','denied','definite_no_effect_failure','unknown')),
       reason_code TEXT NOT NULL,
       result_digest TEXT,
       observed_at_us INTEGER NOT NULL CHECK(observed_at_us >= 0)
    )""",
    "CREATE INDEX occurrences_due ON occurrences(state, next_due_at_us)",
    "CREATE INDEX attempts_by_occurrence ON attempts(occurrence_id, attempt_no)",
    "CREATE INDEX receipts_by_occurrence ON attempt_receipts(occurrence_id)",
)
_MIGRATION_SHA = hashlib.sha256("\n".join(_DDL).encode()).hexdigest()
_TABLES = {
    "schema_migrations",
    "jobs",
    "triggers",
    "occurrences",
    "attempts",
    "attempt_receipts",
}
_INDEXES = {"occurrences_due", "attempts_by_occurrence", "receipts_by_occurrence"}


class StoreError(ValueError):
    """No raw inputs in stable error codes; callers must fail closed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _ident(value: object) -> str:
    if type(value) is not str or not value or len(value) > _MAX_IDENT_BYTES:
        raise StoreError("INVALID_IDENTITY")
    if len(value.encode("utf-8")) > _MAX_IDENT_BYTES or value.strip() != value:
        raise StoreError("INVALID_IDENTITY")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise StoreError("INVALID_IDENTITY")
    return value


def _us(value: object) -> int:
    if type(value) is not int or not (0 <= value < 2**63):
        raise StoreError("INVALID_TIME")
    return value


def _digest(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()


def _sha(value: object) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise StoreError("INVALID_DIGEST")
    return value


def _reason(value: object) -> str:
    if type(value) is not str or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", value) is None:
        raise StoreError("INVALID_REASON")
    return value


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise StoreError("INVALID_ARGUMENTS")
        result[key] = value
    return result


def _bad_constant(_: str) -> None:
    raise StoreError("INVALID_ARGUMENTS")


def _json_arguments(value: object) -> str:
    if type(value) is not str or len(value) > _MAX_JSON_BYTES:
        raise StoreError("INVALID_ARGUMENTS")
    if len(value.encode("utf-8")) > _MAX_JSON_BYTES:
        raise StoreError("INVALID_ARGUMENTS")
    try:
        parsed = json.loads(
            value, object_pairs_hook=_pairs, parse_constant=_bad_constant
        )
        canonical = json.dumps(
            parsed,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise StoreError("INVALID_ARGUMENTS") from exc
    if type(parsed) is not dict or canonical != value:
        raise StoreError("INVALID_ARGUMENTS")
    return canonical


def _record_fingerprint(items: tuple[object, ...]) -> str:
    return _digest(
        json.dumps(items, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    )


@dataclass(frozen=True, slots=True)
class JobSpec:
    job_key: str
    capability_id: str
    capability_version: str
    operation: str
    effect: str
    scope_label: str
    resource_id: str
    arguments_json: str
    actor_ref: str
    max_attempts: int = 3

    def __post_init__(self) -> None:
        for name in (
            "job_key",
            "capability_id",
            "capability_version",
            "operation",
            "effect",
            "scope_label",
            "resource_id",
            "actor_ref",
        ):
            _ident(getattr(self, name))
        _json_arguments(self.arguments_json)
        if (
            type(self.max_attempts) is not int
            or not 1 <= self.max_attempts <= _MAX_ATTEMPTS
        ):
            raise StoreError("INVALID_ATTEMPT_BUDGET")

    @property
    def fingerprint(self) -> str:
        return _record_fingerprint(
            (
                self.capability_id,
                self.capability_version,
                self.operation,
                self.effect,
                self.scope_label,
                self.resource_id,
                self.arguments_json,
                self.actor_ref,
                self.max_attempts,
            )
        )


@dataclass(frozen=True, slots=True)
class TriggerSpec:
    trigger_key: str
    job_id: str
    kind: TriggerKind
    generation: int = 1
    run_at_us: int | None = None
    timezone_name: str | None = None
    local_hhmm: str | None = None
    misfire_grace_us: int = _DEFAULT_MISFIRE_US

    def __post_init__(self) -> None:
        _ident(self.trigger_key)
        _ident(self.job_id)
        if type(self.generation) is not int or self.generation < 1:
            raise StoreError("INVALID_GENERATION")
        _us(self.misfire_grace_us)
        if self.kind == "one_shot":
            if (
                self.run_at_us is None
                or self.timezone_name is not None
                or self.local_hhmm is not None
            ):
                raise StoreError("INVALID_TRIGGER")
            _us(self.run_at_us)
        elif self.kind == "daily":
            if (
                self.run_at_us is not None
                or self.timezone_name is None
                or self.local_hhmm is None
            ):
                raise StoreError("INVALID_TRIGGER")
            _ident(self.timezone_name)
            if (
                len(self.local_hhmm) != 5
                or re.fullmatch(
                    r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",
                    self.local_hhmm,
                )
                is None
            ):
                raise StoreError("INVALID_TRIGGER")
            try:
                ZoneInfo(self.timezone_name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise StoreError("INVALID_TIMEZONE") from exc
        elif self.kind == "manual":
            if (
                self.run_at_us is not None
                or self.timezone_name is not None
                or self.local_hhmm is not None
            ):
                raise StoreError("INVALID_TRIGGER")
        else:
            raise StoreError("INVALID_TRIGGER")

    @property
    def fingerprint(self) -> str:
        return _record_fingerprint(
            (
                self.job_id,
                self.kind,
                self.generation,
                self.run_at_us,
                self.timezone_name,
                self.local_hhmm,
                self.misfire_grace_us,
            )
        )


@dataclass(frozen=True, slots=True)
class OccurrenceSpec:
    trigger_id: str
    generation: int
    slot_key: str
    scheduled_at_us: int
    deadline_at_us: int | None = None

    def __post_init__(self) -> None:
        _ident(self.trigger_id)
        _ident(self.slot_key)
        if type(self.generation) is not int or self.generation < 1:
            raise StoreError("INVALID_GENERATION")
        _us(self.scheduled_at_us)
        if self.deadline_at_us is not None:
            _us(self.deadline_at_us)
            if self.deadline_at_us < self.scheduled_at_us:
                raise StoreError("INVALID_DEADLINE")


ScheduleDisposition = Literal["ready", "missed", "skip_precreation"]


@dataclass(frozen=True, slots=True)
class ScanDecision:
    """One trusted offline planner decision, NOT permission to execute.

    slot_key is the local ISO civil date for daily triggers and "once:<us>"
    for one-shot triggers. scheduled_at_us is an actual UTC time (for a
    nonexistent local wall time, a deterministic bookkeeping anchor instead).
    """

    slot_key: str
    scheduled_at_us: int
    disposition: ScheduleDisposition
    reason_code: str | None = None

    def __post_init__(self) -> None:
        _ident(self.slot_key)
        _us(self.scheduled_at_us)
        if type(self.disposition) is not str or self.disposition not in {
            "ready",
            "missed",
            "skip_precreation",
        }:
            raise StoreError("INVALID_SCHEDULE_DECISION")
        if self.reason_code is not None and type(self.reason_code) is not str:
            raise StoreError("INVALID_SCHEDULE_REASON")
        expected = {
            "ready": None,
            "skip_precreation": "SKIP_PRECREATION",
        }
        if self.disposition in expected:
            if self.reason_code != expected[self.disposition]:
                raise StoreError("INVALID_SCHEDULE_REASON")
        elif self.reason_code not in {"MISFIRE_TOO_OLD", "NONEXISTENT_LOCAL_TIME"}:
            raise StoreError("INVALID_SCHEDULE_REASON")


def _utc_from_microseconds(value: int) -> datetime:
    """No float roundoff; reject times outside Python's civil date domain."""
    _us(value)
    try:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=value)
    except OverflowError as exc:
        raise StoreError("UNSUPPORTED_SCHEDULE_TIME") from exc


def _daily_civil_date(value: object) -> date:
    if type(value) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise StoreError("INVALID_SCHEDULE_SLOT")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise StoreError("INVALID_SCHEDULE_SLOT") from exc
    if parsed.isoformat() != value:
        raise StoreError("INVALID_SCHEDULE_SLOT")
    return parsed


def _next_civil_date(value: date) -> date:
    try:
        return value + timedelta(days=1)
    except OverflowError as exc:
        raise StoreError("UNSUPPORTED_SCHEDULE_TIME") from exc


def _expected_daily_stamp(
    day: date,
    timezone_name: str,
    local_hhmm: str,
) -> tuple[int, bool]:
    """Validate a proposed daily UTC instant; never dispatch an effect.

    Both folds must survive UTC roundtrip. For a nonexistent local wall time,
    return the first valid minute on the *same civil date*, within 180 minutes,
    purely as a missed-slot bookkeeping anchor. Unsupported large timezone
    jumps fail closed and leave the cursor unchanged.
    """
    zone = ZoneInfo(timezone_name)
    wall = datetime(
        day.year,
        day.month,
        day.day,
        int(local_hhmm[:2]),
        int(local_hhmm[3:]),
    )
    epoch = datetime(1970, 1, 1, tzinfo=UTC)

    def valid_utc(candidate_wall: datetime) -> list[datetime]:
        valid: list[datetime] = []
        for fold in (0, 1):
            try:
                instant = candidate_wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
                back = instant.astimezone(zone)
            except (OverflowError, ValueError) as exc:
                raise StoreError("UNSUPPORTED_SCHEDULE_TIME") from exc
            if back.replace(tzinfo=None) == candidate_wall and back.fold == fold:
                valid.append(instant)
        return valid

    candidates = valid_utc(wall)
    if candidates:
        selected = candidates[0]  # initial policy: fold=0, first occurrence
        gap = False
    else:
        gap = True
        selected = None
        for minute in range(1, 181):
            try:
                later = wall + timedelta(minutes=minute)
            except OverflowError as exc:
                raise StoreError("UNSUPPORTED_SCHEDULE_TIME") from exc
            if later.date() != day:
                break
            alternatives = valid_utc(later)
            if alternatives:
                selected = alternatives[0]
                break
        if selected is None:
            raise StoreError("UNSUPPORTED_DAILY_GAP")

    assert selected is not None
    delta = selected - epoch
    stamp = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    _us(stamp)
    return stamp, gap


def _new_id() -> str:
    return uuid.uuid4().hex


def _view(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


@dataclass(frozen=True, slots=True)
class GuardedMockIntentSnapshot:
    """Optimistic identity of a *post-claim* synthetic Attempt.

    This is NOT PolicyGate authorization, actor authentication, or a bearer
    grant. It only fences a trusted test Host's exact Store readback against
    concurrently changed persisted Job/Trigger/Occurrence state.
    """

    occurrence_id: str
    trigger_id: str
    job_id: str
    worker_id: str
    generation: int
    occurrence_version: int
    trigger_version: int
    job_version: int
    job_fingerprint: str
    trigger_fingerprint: str
    action_fingerprint: str

    def __post_init__(self) -> None:
        for name in ("occurrence_id", "trigger_id", "job_id", "worker_id"):
            _ident(getattr(self, name))
        if type(self.generation) is not int or not 1 <= self.generation < 2**63:
            raise StoreError("INVALID_GENERATION")
        for name in ("occurrence_version", "trigger_version", "job_version"):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value < 2**63:
                raise StoreError("INVALID_SNAPSHOT_VERSION")
        for name in (
            "job_fingerprint",
            "trigger_fingerprint",
            "action_fingerprint",
        ):
            _sha(getattr(self, name))


class JobStore:
    """Bounded local SQLite bookkeeping; NOT a production authority service.

    A new object uses one connection. Separate JobStore objects use SQLite
    transactions to arbitrate same-host contention. Never call this object
    concurrently across threads: sqlite3's default connection thread check is
    kept enabled. SQLite cannot fence an arbitrary live external worker.
    """

    def __init__(self, path: Path, *, create: bool = False) -> None:
        if not isinstance(path, Path) or not path.is_absolute():
            raise StoreError("UNSAFE_DATABASE_PATH")
        if path.resolve(strict=False) != path or path.is_symlink():
            raise StoreError("UNSAFE_DATABASE_PATH")
        if not path.parent.is_dir() or path.parent.is_symlink():
            raise StoreError("UNSAFE_DATABASE_PATH")
        if path.parent.resolve() != path.parent:
            raise StoreError("UNSAFE_DATABASE_PATH")
        # The direct parent MUST be owned and private. Protected ancestors may
        # be other-user-readable, but may not be user-writable unless they
        # are root-owned sticky directories such as /tmp. This is still not
        # OS-level confinement or protection against same-UID adversaries.
        for ancestor in (path.parent, *path.parent.parents):
            mode = ancestor.lstat()
            if not stat.S_ISDIR(mode.st_mode) or stat.S_ISLNK(mode.st_mode):
                raise StoreError("UNSAFE_DATABASE_PATH")
            if mode.st_uid not in (0, os.geteuid()):
                raise StoreError("UNSAFE_DATABASE_DIRECTORY")
            perms = stat.S_IMODE(mode.st_mode)
            if ancestor == path.parent and (
                mode.st_uid != os.geteuid() or perms & 0o077
            ):
                raise StoreError("UNSAFE_DATABASE_DIRECTORY")
            if perms & 0o022 and not (
                mode.st_uid == 0 and bool(mode.st_mode & stat.S_ISVTX)
            ):
                raise StoreError("UNSAFE_DATABASE_DIRECTORY")
        # Existing WAL/SHM/rollback sidecars can redirect SQLite's writes if
        # symlinked or unexpectedly owned. Reject before sqlite3.connect().
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_symlink():
                raise StoreError("UNSAFE_SQLITE_SIDECAR")
            if sidecar.exists():
                info = sidecar.stat(follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077
                ):
                    raise StoreError("UNSAFE_SQLITE_SIDECAR")
        if path.exists():
            st = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                raise StoreError("UNSAFE_DATABASE_PATH")
            if stat.S_IMODE(st.st_mode) & 0o077:
                raise StoreError("UNSAFE_DATABASE_MODE")
        elif create:
            # The exclusive no-follow preflight creates only a private, empty
            # local file. sqlite3 itself opens it after this; not an OS sandbox.
            fd = os.open(
                path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
            )
            os.close(fd)
        else:
            raise StoreError("DATABASE_MISSING")

        self.path = path
        self._db = sqlite3.connect(str(path), timeout=5, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA trusted_schema=OFF")
            # Concurrent first opens may race while switching an empty DB
            # from rollback journaling to WAL. Retry only SQLite BUSY/LOCKED,
            # with a fixed startup bound; never silently accept a non-WAL DB.
            wal_deadline = time.monotonic() + 5.0
            while True:
                try:
                    journal = self._db.execute("PRAGMA journal_mode=WAL").fetchone()
                except sqlite3.OperationalError as exc:
                    if (
                        "locked" not in str(exc).lower()
                        and "busy" not in str(exc).lower()
                    ) or time.monotonic() >= wal_deadline:
                        raise StoreError("DATABASE_BUSY_OR_UNSAFE") from exc
                    time.sleep(0.02)
                    continue
                if journal is None or journal[0].lower() != "wal":
                    raise StoreError("JOURNAL_MODE_UNSUPPORTED")
                break
            self._initialize()
        except BaseException:
            self._db.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _initialize(self) -> None:
        check = self._db.execute("PRAGMA quick_check").fetchone()
        if check is None or check[0] != "ok":
            raise StoreError("DATABASE_INTEGRITY_FAILURE")
        with self._tx() as db:
            # Sample the version only AFTER BEGIN IMMEDIATE: otherwise another
            # initializer can commit a migration between version and table
            # reads, misclassifying a healthy concurrent first open.
            version = db.execute("PRAGMA user_version").fetchone()
            if version is None or type(version[0]) is not int:
                raise StoreError("UNKNOWN_SCHEMA")
            current = version[0]
            if current > _SCHEMA_VERSION or current < 0:
                raise StoreError("INCOMPATIBLE_SCHEMA")
            objects = db.execute(
                "SELECT type,name,sql FROM sqlite_schema "
                "WHERE lower(substr(name,1,7)) <> 'sqlite_' ORDER BY rowid"
            ).fetchall()
            inventory = {(row["type"], row["name"]) for row in objects}
            if current == 0:
                if inventory:
                    raise StoreError("PARTIAL_SCHEMA")
                for ddl in _DDL:
                    db.execute(ddl)
                db.execute(
                    "INSERT INTO schema_migrations(version, checksum, applied_at_us) VALUES(1,?,0)",
                    (_MIGRATION_SHA,),
                )
                db.execute("PRAGMA user_version=1")
            else:
                expected_inventory = {("table", name) for name in _TABLES} | {
                    ("index", name) for name in _INDEXES
                }
                # Unknown views or executable triggers are prohibited too,
                # not merely unfamiliar tables / indexes. A trigger can
                # rewrite the stored action while leaving its digest stale.
                if inventory != expected_inventory:
                    raise StoreError("SCHEMA_DRIFT")
                history = db.execute(
                    "SELECT version,checksum FROM schema_migrations ORDER BY version"
                ).fetchall()
                if (
                    len(history) != 1
                    or history[0][0] != 1
                    or history[0][1] != _MIGRATION_SHA
                ):
                    raise StoreError("MIGRATION_HISTORY_DRIFT")
                actual_ddl = [
                    row[0]
                    for row in db.execute(
                        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND "
                        "type IN ('table','index') ORDER BY rowid"
                    )
                ]
                # sqlite_autoindexes have NULL sql and do not appear above.
                if actual_ddl != list(_DDL):
                    raise StoreError("SCHEMA_DRIFT")
            fk_errors = db.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise StoreError("DATABASE_FOREIGN_KEY_FAILURE")

    def list_enabled_triggers(
        self,
        *,
        limit: int = 32,
        after_trigger_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Bounded keyset discovery of enabled one-shot/daily trigger specs.

        Discovery does NOT reserve a slot. The batch CAS MUST independently
        revalidate trigger/job enabled, generation, fingerprint and row_version.
        """
        if type(limit) is not int or not 1 <= limit <= _MAX_TRIGGER_PAGE:
            raise StoreError("INVALID_LIMIT")
        if after_trigger_id is not None:
            _ident(after_trigger_id)
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT t.* FROM triggers AS t INNER JOIN jobs AS j ON "
                "j.job_id=t.job_id WHERE t.enabled=1 AND j.enabled=1 "
                "AND t.kind IN ('one_shot','daily') AND t.trigger_id>? "
                "ORDER BY t.trigger_id LIMIT ?",
                (after_trigger_id or "", limit),
            ).fetchall()
        ]

    def apply_schedule_batch(
        self,
        trigger_id: str,
        *,
        expected_generation: int,
        expected_version: int,
        expected_fingerprint: str,
        expected_cursor_key: str | None,
        decisions: tuple[ScanDecision, ...],
        next_cursor_key: str | None,
        now_us: int,
    ) -> dict[str, Any]:
        """Persist 1..32 contiguous scan decisions and cursor in ONE transaction.

        Accepted input comes from a trusted, synchronous D2B planner using
        the trigger returned by list_enabled_triggers(). No execution, Policy
        grant, database migration or clock polling occurs in this method.
        A sqlite failure / conflict rolls back *all* decisions and cursor.

        A skip_precreation decision advances a validated civil slot without
        inventing an occurrence. Existing terminal outcomes remain untouched.
        """
        _ident(trigger_id)
        if type(expected_generation) is not int or not 1 <= expected_generation < 2**63:
            raise StoreError("INVALID_GENERATION")
        if type(expected_version) is not int or not 0 <= expected_version < 2**63:
            raise StoreError("STALE_TRIGGER")
        _sha(expected_fingerprint)
        if expected_cursor_key is not None:
            _ident(expected_cursor_key)
        if next_cursor_key is not None:
            _ident(next_cursor_key)
        _us(now_us)
        if type(decisions) is not tuple or len(decisions) > _MAX_SCHEDULE_BATCH:
            raise StoreError("INVALID_SCHEDULE_BATCH")
        if any(type(slot) is not ScanDecision for slot in decisions):
            raise StoreError("INVALID_SCHEDULE_BATCH")
        if decisions:
            if next_cursor_key != decisions[-1].slot_key:
                raise StoreError("INVALID_CURSOR_ADVANCE")
            if len({slot.slot_key for slot in decisions}) != len(decisions):
                raise StoreError("DUPLICATE_SCHEDULE_SLOT")
        elif next_cursor_key != expected_cursor_key:
            raise StoreError("INVALID_CURSOR_ADVANCE")

        with self._tx() as db:
            trigger = db.execute(
                "SELECT * FROM triggers WHERE trigger_id=?",
                (trigger_id,),
            ).fetchone()
            if trigger is None or not trigger["enabled"]:
                raise StoreError("TRIGGER_UNAVAILABLE")
            if trigger["kind"] not in ("one_shot", "daily"):
                raise StoreError("TRIGGER_NOT_SCHEDULABLE")
            job = db.execute(
                "SELECT * FROM jobs WHERE job_id=?",
                (trigger["job_id"],),
            ).fetchone()
            if job is None or not job["enabled"]:
                raise StoreError("JOB_UNAVAILABLE")
            if trigger["generation"] != expected_generation:
                raise StoreError("GENERATION_MISMATCH")
            if trigger["row_version"] != expected_version:
                raise StoreError("STALE_TRIGGER")
            if trigger["cursor_key"] != expected_cursor_key:
                raise StoreError("STALE_CURSOR")
            if trigger["fingerprint"] != expected_fingerprint:
                raise StoreError("TRIGGER_DRIFT")

            # Guard the immutable action and schedule against out-of-band
            # modification with a stale stored fingerprint. Trusted same-UID
            # local SQLite is NOT an authenticated database against its owner.
            try:
                current_job = JobSpec(
                    job_key=job["job_key"],
                    capability_id=job["capability_id"],
                    capability_version=job["capability_version"],
                    operation=job["operation"],
                    effect=job["effect"],
                    scope_label=job["scope_label"],
                    resource_id=job["resource_id"],
                    arguments_json=job["arguments_json"],
                    actor_ref=job["actor_ref"],
                    max_attempts=job["max_attempts"],
                )
                current_trigger = TriggerSpec(
                    trigger_key=trigger["trigger_key"],
                    job_id=trigger["job_id"],
                    kind=trigger["kind"],
                    generation=trigger["generation"],
                    run_at_us=trigger["run_at_us"],
                    timezone_name=trigger["timezone_name"],
                    local_hhmm=trigger["local_hhmm"],
                    misfire_grace_us=trigger["misfire_grace_us"],
                )
            except (StoreError, TypeError, ValueError) as exc:
                raise StoreError("PERSISTED_SCHEDULE_DRIFT") from exc
            if current_job.fingerprint != job["fingerprint"]:
                raise StoreError("PERSISTED_JOB_DRIFT")
            if current_trigger.fingerprint != trigger["fingerprint"]:
                raise StoreError("PERSISTED_TRIGGER_DRIFT")
            if now_us < trigger["created_at_us"]:
                raise StoreError("TIME_ORDER_VIOLATION")
            if not decisions:
                return {"trigger": dict(trigger), "occurrences": [], "skipped": 0}

            # Require contiguous civil dates or the exact unique one-shot
            # identity. A long outage may advance by 32, never skip a date.
            if trigger["kind"] == "one_shot":
                key = f"once:{trigger['run_at_us']}"
                if expected_cursor_key is not None or len(decisions) != 1:
                    raise StoreError("INVALID_SCHEDULE_SLOT")
                if (
                    decisions[0].slot_key != key
                    or decisions[0].scheduled_at_us != trigger["run_at_us"]
                ):
                    raise StoreError("INVALID_SCHEDULE_SLOT")
            else:
                zone = ZoneInfo(trigger["timezone_name"])
                if expected_cursor_key is None:
                    first_date = (
                        _utc_from_microseconds(trigger["created_at_us"])
                        .astimezone(zone)
                        .date()
                    )
                else:
                    first_date = _next_civil_date(
                        _daily_civil_date(expected_cursor_key)
                    )
                for decision in decisions:
                    day = _daily_civil_date(decision.slot_key)
                    if day != first_date:
                        raise StoreError("NONCONTIGUOUS_SCHEDULE")
                    # Recompute the exact civil stamp from the stored Trigger,
                    # so a mistaken planner cannot persist the wrong clock
                    # time, invent a gap, or choose the second DST fold.
                    stamp, is_gap = _expected_daily_stamp(
                        day,
                        trigger["timezone_name"],
                        trigger["local_hhmm"],
                    )
                    if decision.scheduled_at_us != stamp:
                        raise StoreError("SCHEDULE_TIME_MISMATCH")
                    if (
                        is_gap
                        and decision.disposition != "skip_precreation"
                        and (
                            decision.disposition != "missed"
                            or decision.reason_code != "NONEXISTENT_LOCAL_TIME"
                        )
                    ):
                        raise StoreError("INVALID_GAP_DISPOSITION")
                    if not is_gap and decision.reason_code == "NONEXISTENT_LOCAL_TIME":
                        raise StoreError("INVALID_GAP_DISPOSITION")
                    first_date = (
                        _next_civil_date(day) if decision is not decisions[-1] else day
                    )

            persisted: list[dict[str, Any]] = []
            skipped = 0
            for decision in decisions:
                before_creation = decision.scheduled_at_us < trigger["created_at_us"]
                if decision.disposition == "skip_precreation":
                    if not before_creation:
                        raise StoreError("INVALID_PRECREATION_SKIP")
                    # An existing slot cannot be discarded as precreation:
                    # cursor advancement would otherwise hide that occurrence.
                    existing = db.execute(
                        "SELECT 1 FROM occurrences WHERE "
                        "trigger_id=? AND generation=? AND slot_key=?",
                        (trigger_id, expected_generation, decision.slot_key),
                    ).fetchone()
                    if existing is not None:
                        raise StoreError("PRECREATION_SLOT_CONFLICT")
                    skipped += 1
                    continue
                if before_creation:
                    raise StoreError("PRECREATION_SLOT")
                if decision.scheduled_at_us > now_us:
                    raise StoreError("FUTURE_SCHEDULE_SLOT")
                late_us = now_us - decision.scheduled_at_us
                if decision.disposition == "ready":
                    if late_us > trigger["misfire_grace_us"]:
                        raise StoreError("MISFIRE_MUST_BE_RECORDED")
                    chosen_state = "ready"
                else:
                    if (
                        decision.reason_code == "MISFIRE_TOO_OLD"
                        and late_us <= trigger["misfire_grace_us"]
                    ):
                        raise StoreError("MISFIRE_NOT_EXPIRED")
                    if (
                        decision.reason_code == "NONEXISTENT_LOCAL_TIME"
                        and trigger["kind"] != "daily"
                    ):
                        raise StoreError("INVALID_SCHEDULE_REASON")
                    chosen_state = "missed"

                fingerprint = _record_fingerprint(
                    (
                        job["fingerprint"],
                        trigger["fingerprint"],
                        expected_generation,
                        decision.slot_key,
                        decision.scheduled_at_us,
                        None,
                    )
                )
                previous = db.execute(
                    "SELECT * FROM occurrences WHERE "
                    "trigger_id=? AND generation=? AND slot_key=?",
                    (trigger_id, expected_generation, decision.slot_key),
                ).fetchone()
                if previous is None:
                    oid = _new_id()
                    db.execute(
                        "INSERT INTO occurrences("
                        "occurrence_id,trigger_id,job_id,generation,slot_key,"
                        "scheduled_at_us,deadline_at_us,action_fingerprint,"
                        "state,reason_code,next_due_at_us,created_at_us,updated_at_us"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            oid,
                            trigger_id,
                            trigger["job_id"],
                            expected_generation,
                            decision.slot_key,
                            decision.scheduled_at_us,
                            None,
                            fingerprint,
                            chosen_state,
                            decision.reason_code if chosen_state == "missed" else None,
                            decision.scheduled_at_us
                            if chosen_state == "ready"
                            else None,
                            now_us,
                            now_us,
                        ),
                    )
                    new_row = db.execute(
                        "SELECT * FROM occurrences WHERE occurrence_id=?",
                        (oid,),
                    ).fetchone()
                    assert new_row is not None
                    persisted.append(dict(new_row))
                else:
                    if (
                        previous["job_id"] != job["job_id"]
                        or previous["action_fingerprint"] != fingerprint
                        or previous["scheduled_at_us"] != decision.scheduled_at_us
                        or previous["deadline_at_us"] is not None
                    ):
                        raise StoreError("IDEMPOTENCY_CONFLICT")
                    if (
                        (previous["state"] == "missed") != (chosen_state == "missed")
                        or (
                            previous["state"] == "missed"
                            and previous["reason_code"] != decision.reason_code
                        )
                        or previous["state"] == "pending"
                    ):
                        raise StoreError("EXISTING_SCHEDULE_STATE_CONFLICT")
                    # Never revive succeeded/failed/blocked/cancelled/unknown,
                    # nor mutate an already running/retry_wait occurrence.
                    persisted.append(dict(previous))

            cursor_update = db.execute(
                "UPDATE triggers SET cursor_key=?,row_version=row_version+1 "
                "WHERE trigger_id=? AND generation=? AND row_version=? "
                "AND cursor_key IS ? AND enabled=1",
                (
                    next_cursor_key,
                    trigger_id,
                    expected_generation,
                    expected_version,
                    expected_cursor_key,
                ),
            )
            if cursor_update.rowcount != 1:
                raise StoreError("STALE_TRIGGER")
            updated = db.execute(
                "SELECT * FROM triggers WHERE trigger_id=?",
                (trigger_id,),
            ).fetchone()
            assert updated is not None
            return {
                "trigger": dict(updated),
                "occurrences": persisted,
                "skipped": skipped,
            }

    def create_job(self, spec: JobSpec, *, now_us: int) -> dict[str, Any]:
        if type(spec) is not JobSpec:
            raise StoreError("INVALID_JOB")
        _us(now_us)
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE job_key=?", (spec.job_key,)
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != spec.fingerprint:
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return dict(row)
            jid = _new_id()
            db.execute(
                "INSERT INTO jobs(job_id, job_key, fingerprint, capability_id, "
                "capability_version, operation, effect, scope_label, resource_id, "
                "arguments_json, actor_ref, max_attempts, created_at_us) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    jid,
                    spec.job_key,
                    spec.fingerprint,
                    spec.capability_id,
                    spec.capability_version,
                    spec.operation,
                    spec.effect,
                    spec.scope_label,
                    spec.resource_id,
                    spec.arguments_json,
                    spec.actor_ref,
                    spec.max_attempts,
                    now_us,
                ),
            )
            return dict(
                db.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
            )

    def create_trigger(self, spec: TriggerSpec, *, now_us: int) -> dict[str, Any]:
        if type(spec) is not TriggerSpec:
            raise StoreError("INVALID_TRIGGER")
        _us(now_us)
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM triggers WHERE trigger_key=?", (spec.trigger_key,)
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != spec.fingerprint:
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return dict(row)
            if (
                db.execute(
                    "SELECT job_id FROM jobs WHERE job_id=?", (spec.job_id,)
                ).fetchone()
                is None
            ):
                raise StoreError("JOB_NOT_FOUND")
            tid = _new_id()
            db.execute(
                "INSERT INTO triggers(trigger_id,trigger_key,job_id,kind,generation,"
                "fingerprint,run_at_us,timezone_name,local_hhmm,misfire_grace_us,created_at_us) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    spec.trigger_key,
                    spec.job_id,
                    spec.kind,
                    spec.generation,
                    spec.fingerprint,
                    spec.run_at_us,
                    spec.timezone_name,
                    spec.local_hhmm,
                    spec.misfire_grace_us,
                    now_us,
                ),
            )
            return dict(
                db.execute(
                    "SELECT * FROM triggers WHERE trigger_id=?", (tid,)
                ).fetchone()
            )

    def materialize_occurrence(
        self,
        spec: OccurrenceSpec,
        *,
        now_us: int,
    ) -> dict[str, Any]:
        """Persist one immutable trigger slot. Scheduling is D2, not here."""
        if type(spec) is not OccurrenceSpec:
            raise StoreError("INVALID_OCCURRENCE")
        _us(now_us)
        with self._tx() as db:
            trigger = db.execute(
                "SELECT * FROM triggers WHERE trigger_id=?", (spec.trigger_id,)
            ).fetchone()
            if trigger is None or not trigger["enabled"]:
                raise StoreError("TRIGGER_UNAVAILABLE")
            if trigger["generation"] != spec.generation:
                raise StoreError("GENERATION_MISMATCH")
            job = db.execute(
                "SELECT * FROM jobs WHERE job_id=?", (trigger["job_id"],)
            ).fetchone()
            if job is None or not job["enabled"]:
                raise StoreError("JOB_UNAVAILABLE")
            fingerprint = _record_fingerprint(
                (
                    job["fingerprint"],
                    trigger["fingerprint"],
                    spec.generation,
                    spec.slot_key,
                    spec.scheduled_at_us,
                    spec.deadline_at_us,
                )
            )
            existing = db.execute(
                "SELECT * FROM occurrences WHERE trigger_id=? AND generation=? AND slot_key=?",
                (spec.trigger_id, spec.generation, spec.slot_key),
            ).fetchone()
            if existing is not None:
                if existing["action_fingerprint"] != fingerprint:
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return dict(existing)
            oid = _new_id()
            db.execute(
                "INSERT INTO occurrences(occurrence_id,trigger_id,job_id,generation,"
                "slot_key,scheduled_at_us,deadline_at_us,action_fingerprint,state,"
                "next_due_at_us,created_at_us,updated_at_us) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    oid,
                    spec.trigger_id,
                    trigger["job_id"],
                    spec.generation,
                    spec.slot_key,
                    spec.scheduled_at_us,
                    spec.deadline_at_us,
                    fingerprint,
                    "pending",
                    spec.scheduled_at_us,
                    now_us,
                    now_us,
                ),
            )
            return dict(
                db.execute(
                    "SELECT * FROM occurrences WHERE occurrence_id=?", (oid,)
                ).fetchone()
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return _view(
            self._db.execute(
                "SELECT * FROM jobs WHERE job_id=?", (_ident(job_id),)
            ).fetchone()
        )

    def get_trigger(self, trigger_id: str) -> dict[str, Any] | None:
        return _view(
            self._db.execute(
                "SELECT * FROM triggers WHERE trigger_id=?", (_ident(trigger_id),)
            ).fetchone()
        )

    def get_occurrence(self, occurrence_id: str) -> dict[str, Any] | None:
        return _view(
            self._db.execute(
                "SELECT * FROM occurrences WHERE occurrence_id=?",
                (_ident(occurrence_id),),
            ).fetchone()
        )

    def get_attempts(self, occurrence_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT * FROM attempts WHERE occurrence_id=? ORDER BY attempt_no",
                (_ident(occurrence_id),),
            ).fetchall()
        ]

    def get_receipts(self, occurrence_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT * FROM attempt_receipts WHERE occurrence_id=? ORDER BY observed_at_us,receipt_id",
                (_ident(occurrence_id),),
            ).fetchall()
        ]

    def move_pre_effect(
        self,
        occurrence_id: str,
        *,
        expected_version: int,
        next_state: Status,
        at_us: int,
        reason_code: str | None = None,
    ) -> dict[str, Any]:
        """Only pre-effect transitions. Running outcomes require an Attempt."""
        _ident(occurrence_id)
        _us(at_us)
        if type(expected_version) is not int or expected_version < 0:
            raise StoreError("STALE_OCCURRENCE")
        allowed = {
            "pending": {"ready", "cancelled", "missed"},
            "ready": {"blocked", "cancelled", "missed"},
            "retry_wait": {"ready", "cancelled"},
            "blocked": {"cancelled"},
        }
        if next_state not in {"ready", "blocked", "cancelled", "missed"}:
            raise StoreError("ILLEGAL_TRANSITION")
        if reason_code is not None:
            _reason(reason_code)
        if next_state in {"blocked", "cancelled", "missed"} and reason_code is None:
            raise StoreError("MISSING_REASON")
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM occurrences WHERE occurrence_id=?", (occurrence_id,)
            ).fetchone()
            if row is None:
                raise StoreError("OCCURRENCE_NOT_FOUND")
            if row["row_version"] != expected_version:
                raise StoreError("STALE_OCCURRENCE")
            if next_state not in allowed.get(row["state"], set()):
                raise StoreError("ILLEGAL_TRANSITION")
            if at_us < row["updated_at_us"]:
                raise StoreError("TIME_ORDER_VIOLATION")
            if next_state == "ready" and (
                row["next_due_at_us"] is None or at_us < row["next_due_at_us"]
            ):
                raise StoreError("NOT_DUE")
            if (
                row["deadline_at_us"] is not None
                and next_state == "ready"
                and at_us > row["deadline_at_us"]
            ):
                raise StoreError("DEADLINE_EXCEEDED")
            db.execute(
                "UPDATE occurrences SET state=?,reason_code=?,next_due_at_us=NULL,"
                "row_version=row_version+1,updated_at_us=? "
                "WHERE occurrence_id=? AND row_version=?",
                (next_state, reason_code, at_us, occurrence_id, expected_version),
            )
            return dict(
                db.execute(
                    "SELECT * FROM occurrences WHERE occurrence_id=?", (occurrence_id,)
                ).fetchone()
            )

    def claim_ready(
        self,
        occurrence_id: str,
        *,
        expected_version: int,
        worker_id: str,
        at_us: int,
        lease_until_us: int,
    ) -> dict[str, Any]:
        """One winning claim among concurrent SQLite connections."""
        _ident(occurrence_id)
        _ident(worker_id)
        _us(at_us)
        _us(lease_until_us)
        if not (0 < lease_until_us - at_us <= _MAX_LEASE_US):
            raise StoreError("INVALID_LEASE")
        if type(expected_version) is not int or expected_version < 0:
            raise StoreError("STALE_OCCURRENCE")
        with self._tx() as db:
            row = db.execute(
                "SELECT o.*, j.max_attempts FROM occurrences o JOIN jobs j ON "
                "j.job_id=o.job_id WHERE o.occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
            if row is None:
                raise StoreError("OCCURRENCE_NOT_FOUND")
            if row["row_version"] != expected_version or row["state"] != "ready":
                raise StoreError("STALE_OCCURRENCE")
            # The clock may move backward after a scheduler made a slot ready.
            # Ready is durable, but does not by itself authorize an early claim.
            if at_us < row["scheduled_at_us"]:
                raise StoreError("NOT_DUE")
            if at_us < row["updated_at_us"]:
                raise StoreError("TIME_ORDER_VIOLATION")
            if row["deadline_at_us"] is not None and at_us > row["deadline_at_us"]:
                raise StoreError("DEADLINE_EXCEEDED")
            if row["attempt_count"] >= row["max_attempts"]:
                raise StoreError("ATTEMPT_BUDGET_EXCEEDED")
            new_attempt = row["attempt_count"] + 1
            new_epoch = row["lease_epoch"] + 1
            aid = _new_id()
            db.execute(
                "UPDATE occurrences SET state='running',reason_code=NULL,attempt_count=?,"
                "lease_epoch=?,row_version=row_version+1,updated_at_us=? "
                "WHERE occurrence_id=? AND row_version=?",
                (new_attempt, new_epoch, at_us, occurrence_id, expected_version),
            )
            db.execute(
                "INSERT INTO attempts(attempt_id,occurrence_id,attempt_no,lease_epoch,"
                "worker_id,lease_until_us,state,created_at_us) VALUES(?,?,?,?,?,?,'running',?)",
                (
                    aid,
                    occurrence_id,
                    new_attempt,
                    new_epoch,
                    worker_id,
                    lease_until_us,
                    at_us,
                ),
            )
            return dict(
                db.execute(
                    "SELECT * FROM attempts WHERE attempt_id=?", (aid,)
                ).fetchone()
            )

    def commit_guarded_mock_effect_intent(
        self,
        attempt_id: str,
        *,
        lease_epoch: int,
        at_us: int,
        request_digest: str,
        expected: GuardedMockIntentSnapshot,
    ) -> dict[str, Any]:
        """Atomically guard a *synthetic* Mock intent, without running an effect.

        Checks the current persisted Job/Trigger/Occurrence + Attempt state and
        exact schedule deadline under ONE BEGIN IMMEDIATE transaction before
        writing intent. The caller-provided timestamp is trusted-host-injected
        test time, NOT an authoritative real-world clock. Likewise, a digest
        and snapshot are only correlation/CAS, NEVER Policy Gate permission.

        This is a new guarded D3 entrypoint, NOT a retrofit of the D1 legacy
        commit_effect_intent() API. Future mock runners must use ONLY this API.
        No code here authenticates an actor, calls a PolicyGate, or executes.
        """
        _ident(attempt_id)
        _us(at_us)
        _sha(request_digest)
        if type(lease_epoch) is not int or not 1 <= lease_epoch < 2**63:
            raise StoreError("STALE_LEASE")
        if type(expected) is not GuardedMockIntentSnapshot:
            raise StoreError("INVALID_GUARDED_SNAPSHOT")

        with self._tx() as db:
            attempt = db.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if attempt is None:
                raise StoreError("ATTEMPT_NOT_FOUND")
            if attempt["occurrence_id"] != expected.occurrence_id:
                raise StoreError("GUARDED_BINDING_MISMATCH")
            occurrence = db.execute(
                "SELECT * FROM occurrences WHERE occurrence_id=?",
                (expected.occurrence_id,),
            ).fetchone()
            if occurrence is None:
                raise StoreError("OCCURRENCE_NOT_FOUND")
            # After claim_ready(), the Occurrence version was incremented.
            if occurrence["row_version"] != expected.occurrence_version:
                raise StoreError("STALE_OCCURRENCE")
            if (
                attempt["state"] != "running"
                or occurrence["state"] != "running"
                or attempt["lease_epoch"] != lease_epoch
                or occurrence["lease_epoch"] != lease_epoch
                or attempt["worker_id"] != expected.worker_id
                or occurrence["attempt_count"] != attempt["attempt_no"]
                or attempt["intent_at_us"] is not None
                or attempt["intent_digest"] is not None
                or at_us >= attempt["lease_until_us"]
            ):
                raise StoreError("STALE_LEASE")
            if at_us < attempt["created_at_us"] or at_us < occurrence["updated_at_us"]:
                raise StoreError("TIME_ORDER_VIOLATION")

            if (
                occurrence["trigger_id"] != expected.trigger_id
                or occurrence["job_id"] != expected.job_id
            ):
                raise StoreError("GUARDED_BINDING_MISMATCH")
            trigger = db.execute(
                "SELECT * FROM triggers WHERE trigger_id=?",
                (expected.trigger_id,),
            ).fetchone()
            job = db.execute(
                "SELECT * FROM jobs WHERE job_id=?", (expected.job_id,)
            ).fetchone()
            if trigger is None or trigger["enabled"] != 1:
                raise StoreError("TRIGGER_UNAVAILABLE")
            if job is None or job["enabled"] != 1:
                raise StoreError("JOB_UNAVAILABLE")
            if trigger["job_id"] != job["job_id"]:
                raise StoreError("GUARDED_BINDING_MISMATCH")
            if (
                trigger["generation"] != expected.generation
                or occurrence["generation"] != expected.generation
            ):
                raise StoreError("GENERATION_MISMATCH")
            if trigger["row_version"] != expected.trigger_version:
                raise StoreError("STALE_TRIGGER")
            if job["row_version"] != expected.job_version:
                raise StoreError("STALE_JOB")

            # A stored fingerprint cannot be trusted without recomputing it
            # from the present persisted immutable fields in the same tx.
            try:
                current_job = JobSpec(
                    job_key=job["job_key"],
                    capability_id=job["capability_id"],
                    capability_version=job["capability_version"],
                    operation=job["operation"],
                    effect=job["effect"],
                    scope_label=job["scope_label"],
                    resource_id=job["resource_id"],
                    arguments_json=job["arguments_json"],
                    actor_ref=job["actor_ref"],
                    max_attempts=job["max_attempts"],
                )
                current_trigger = TriggerSpec(
                    trigger_key=trigger["trigger_key"],
                    job_id=trigger["job_id"],
                    kind=trigger["kind"],
                    generation=trigger["generation"],
                    run_at_us=trigger["run_at_us"],
                    timezone_name=trigger["timezone_name"],
                    local_hhmm=trigger["local_hhmm"],
                    misfire_grace_us=trigger["misfire_grace_us"],
                )
                spec = OccurrenceSpec(
                    trigger_id=occurrence["trigger_id"],
                    generation=occurrence["generation"],
                    slot_key=occurrence["slot_key"],
                    scheduled_at_us=occurrence["scheduled_at_us"],
                    deadline_at_us=occurrence["deadline_at_us"],
                )
            except (StoreError, TypeError, ValueError, OverflowError) as exc:
                raise StoreError("PERSISTED_GUARDED_DRIFT") from exc
            if current_job.fingerprint != job["fingerprint"]:
                raise StoreError("PERSISTED_JOB_DRIFT")
            if current_trigger.fingerprint != trigger["fingerprint"]:
                raise StoreError("PERSISTED_TRIGGER_DRIFT")
            if job["fingerprint"] != expected.job_fingerprint:
                raise StoreError("JOB_DRIFT")
            if trigger["fingerprint"] != expected.trigger_fingerprint:
                raise StoreError("TRIGGER_DRIFT")
            fingerprint = _record_fingerprint(
                (
                    job["fingerprint"],
                    trigger["fingerprint"],
                    occurrence["generation"],
                    spec.slot_key,
                    spec.scheduled_at_us,
                    spec.deadline_at_us,
                )
            )
            if fingerprint != occurrence["action_fingerprint"]:
                raise StoreError("PERSISTED_OCCURRENCE_DRIFT")
            if fingerprint != expected.action_fingerprint:
                raise StoreError("OCCURRENCE_DRIFT")

            scheduled = spec.scheduled_at_us
            if scheduled < trigger["created_at_us"] or scheduled < job["created_at_us"]:
                raise StoreError("PRECREATION_SLOT")
            if current_trigger.kind == "one_shot":
                if (
                    spec.slot_key != f"once:{current_trigger.run_at_us}"
                    or scheduled != current_trigger.run_at_us
                ):
                    raise StoreError("INVALID_SCHEDULE_SLOT")
            elif current_trigger.kind == "daily":
                if (
                    current_trigger.timezone_name is None
                    or current_trigger.local_hhmm is None
                ):
                    raise StoreError("PERSISTED_TRIGGER_DRIFT")
                day = _daily_civil_date(spec.slot_key)
                try:
                    stamp, is_gap = _expected_daily_stamp(
                        day, current_trigger.timezone_name, current_trigger.local_hhmm
                    )
                except OverflowError as exc:
                    raise StoreError("UNSUPPORTED_SCHEDULE_TIME") from exc
                if stamp != scheduled:
                    raise StoreError("SCHEDULE_TIME_MISMATCH")
                if is_gap:
                    raise StoreError("NONEXISTENT_LOCAL_TIME")
            elif current_trigger.kind != "manual":
                raise StoreError("TRIGGER_NOT_SCHEDULABLE")

            if current_trigger.kind == "manual":
                if spec.deadline_at_us is None:
                    raise StoreError("MANUAL_DEADLINE_REQUIRED")
                last_eligible = spec.deadline_at_us
            else:
                # If nominal + grace is outside SQLite's signed int64 domain,
                # refuse rather than imply an effectively unbounded deadline.
                last_eligible = scheduled + current_trigger.misfire_grace_us
                if last_eligible >= 2**63:
                    raise StoreError("EFFECT_DEADLINE_OVERFLOW")
                if spec.deadline_at_us is not None:
                    last_eligible = min(last_eligible, spec.deadline_at_us)
            if at_us < scheduled:
                raise StoreError("NOT_DUE")
            if at_us > last_eligible:
                raise StoreError("EFFECT_DEADLINE_EXCEEDED")

            updated = db.execute(
                "UPDATE attempts SET intent_at_us=?,intent_digest=? "
                "WHERE attempt_id=? AND occurrence_id=? AND state='running' "
                "AND lease_epoch=? AND worker_id=? "
                "AND intent_at_us IS NULL AND intent_digest IS NULL "
                "AND lease_until_us>?",
                (
                    at_us,
                    request_digest,
                    attempt_id,
                    expected.occurrence_id,
                    lease_epoch,
                    expected.worker_id,
                    at_us,
                ),
            )
            if updated.rowcount != 1:
                raise StoreError("STALE_LEASE")
            confirmed = db.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            assert confirmed is not None
            return dict(confirmed)

    def commit_effect_intent(
        self,
        attempt_id: str,
        *,
        lease_epoch: int,
        at_us: int,
        request_digest: str,
    ) -> dict[str, Any]:
        """D1 compatibility-only intent recorder; NOT guarded D3 Mock admission.

        This legacy method does not recheck Job/Trigger enablement, immutable
        action bindings or the effect-time schedule deadline. D3 Mock runners
        MUST use commit_guarded_mock_effect_intent(), never this method.
        """
        _ident(attempt_id)
        _us(at_us)
        _sha(request_digest)
        if type(lease_epoch) is not int or lease_epoch <= 0:
            raise StoreError("STALE_LEASE")
        with self._tx() as db:
            row = db.execute(
                "SELECT a.*,o.state AS occurrence_state,o.lease_epoch AS current_epoch "
                "FROM attempts a JOIN occurrences o ON o.occurrence_id=a.occurrence_id "
                "WHERE a.attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise StoreError("ATTEMPT_NOT_FOUND")
            if (
                row["state"] != "running"
                or row["occurrence_state"] != "running"
                or row["lease_epoch"] != lease_epoch
                or row["current_epoch"] != lease_epoch
                or row["intent_at_us"] is not None
                or at_us >= row["lease_until_us"]
            ):
                raise StoreError("STALE_LEASE")
            if at_us < row["created_at_us"]:
                raise StoreError("TIME_ORDER_VIOLATION")
            db.execute(
                "UPDATE attempts SET intent_at_us=?,intent_digest=? WHERE attempt_id=? "
                "AND state='running' AND intent_at_us IS NULL AND lease_epoch=?",
                (at_us, request_digest, attempt_id, lease_epoch),
            )
            return dict(
                db.execute(
                    "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
            )

    def settle_attempt(
        self,
        attempt_id: str,
        *,
        lease_epoch: int,
        at_us: int,
        outcome: Outcome,
        reason_code: str,
        result_digest: str | None = None,
        retry_at_us: int | None = None,
    ) -> dict[str, Any]:
        """Write one conclusive *mock* receipt; never dispatch or retry here."""
        _ident(attempt_id)
        _us(at_us)
        _reason(reason_code)
        if type(lease_epoch) is not int or lease_epoch <= 0:
            raise StoreError("STALE_LEASE")
        if outcome not in {"success", "denied", "no_effect_failure", "unknown"}:
            raise StoreError("INVALID_OUTCOME")
        if result_digest is not None:
            _sha(result_digest)
        if retry_at_us is not None:
            _us(retry_at_us)
            if not (at_us < retry_at_us <= at_us + _MAX_RETRY_DELAY_US):
                raise StoreError("INVALID_RETRY")
        if retry_at_us is not None and outcome != "no_effect_failure":
            raise StoreError("INVALID_RETRY")
        with self._tx() as db:
            row = db.execute(
                "SELECT a.*,o.state AS occurrence_state,o.lease_epoch AS current_epoch,"
                "o.attempt_count,o.deadline_at_us,o.row_version,j.max_attempts "
                "FROM attempts a JOIN occurrences o ON o.occurrence_id=a.occurrence_id "
                "JOIN jobs j ON j.job_id=o.job_id WHERE a.attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise StoreError("ATTEMPT_NOT_FOUND")
            if (
                row["state"] != "running"
                or row["occurrence_state"] != "running"
                or row["lease_epoch"] != lease_epoch
                or row["current_epoch"] != lease_epoch
                or at_us >= row["lease_until_us"]
            ):
                raise StoreError("STALE_LEASE")
            if at_us < row["created_at_us"] or (
                row["intent_at_us"] is not None and at_us < row["intent_at_us"]
            ):
                raise StoreError("TIME_ORDER_VIOLATION")
            intent = row["intent_at_us"] is not None
            if outcome in {"success", "unknown"} and not intent:
                raise StoreError("INTENT_REQUIRED")
            if retry_at_us is not None and (
                row["attempt_count"] >= row["max_attempts"]
                or (
                    row["deadline_at_us"] is not None
                    and retry_at_us > row["deadline_at_us"]
                )
            ):
                raise StoreError("RETRY_BUDGET_EXCEEDED")
            terminal = {
                "success": "succeeded",
                "denied": "blocked",
                "unknown": "effect_unknown",
                "no_effect_failure": "failed",
            }[outcome]
            if outcome == "no_effect_failure" and retry_at_us is not None:
                terminal = "retry_wait"
            receipt_id = _new_id()
            category = (
                "definite_no_effect_failure"
                if outcome == "no_effect_failure"
                else outcome
            )
            db.execute(
                "INSERT INTO attempt_receipts(receipt_id,attempt_id,occurrence_id,"
                "category,reason_code,result_digest,observed_at_us) VALUES(?,?,?,?,?,?,?)",
                (
                    receipt_id,
                    attempt_id,
                    row["occurrence_id"],
                    category,
                    reason_code,
                    result_digest,
                    at_us,
                ),
            )
            db.execute(
                "UPDATE attempts SET state=?,finished_at_us=?,reason_code=? "
                "WHERE attempt_id=? AND state='running'",
                (
                    "failed" if terminal == "retry_wait" else terminal,
                    at_us,
                    reason_code,
                    attempt_id,
                ),
            )
            db.execute(
                "UPDATE occurrences SET state=?,reason_code=?,next_due_at_us=?,"
                "row_version=row_version+1,updated_at_us=? WHERE occurrence_id=? AND row_version=?",
                (
                    terminal,
                    reason_code,
                    retry_at_us,
                    at_us,
                    row["occurrence_id"],
                    row["row_version"],
                ),
            )
            return dict(
                db.execute(
                    "SELECT * FROM attempt_receipts WHERE receipt_id=?", (receipt_id,)
                ).fetchone()
            )

    def recover_expired(self, *, now_us: int, limit: int = 64) -> list[dict[str, Any]]:
        """Classify lost attempts. Committed intent is NEVER redispatched."""
        _us(now_us)
        if type(limit) is not int or not 1 <= limit <= 256:
            raise StoreError("INVALID_LIMIT")
        recovered: list[dict[str, Any]] = []
        with self._tx() as db:
            expired = db.execute(
                "SELECT a.*,o.attempt_count,o.row_version,j.max_attempts,"
                "o.deadline_at_us FROM attempts a "
                "JOIN occurrences o ON o.occurrence_id=a.occurrence_id "
                "JOIN jobs j ON j.job_id=o.job_id "
                "WHERE a.state='running' AND o.state='running' "
                "AND a.lease_until_us<=? ORDER BY a.lease_until_us,a.attempt_id LIMIT ?",
                (now_us, limit),
            ).fetchall()
            for row in expired:
                has_intent = row["intent_at_us"] is not None
                if has_intent:
                    state = "effect_unknown"
                    category = "unknown"
                    reason = "WORKER_LOST_AFTER_INTENT"
                    next_due = None
                else:
                    # Do not overflow SQLite INTEGER when a test clock is near
                    # the maximum signed microsecond representation.
                    next_candidate = (
                        now_us + 1_000_000 if now_us <= 2**63 - 1 - 1_000_000 else None
                    )
                    retry_possible = (
                        next_candidate is not None
                        and row["attempt_count"] < row["max_attempts"]
                        and (
                            row["deadline_at_us"] is None
                            or next_candidate <= row["deadline_at_us"]
                        )
                    )
                    state = "retry_wait" if retry_possible else "failed"
                    category = "definite_no_effect_failure"
                    reason = "WORKER_LOST_PRE_EFFECT"
                    next_due = next_candidate if retry_possible else None
                rid = _new_id()
                db.execute(
                    "INSERT INTO attempt_receipts(receipt_id,attempt_id,occurrence_id,"
                    "category,reason_code,observed_at_us) VALUES(?,?,?,?,?,?)",
                    (
                        rid,
                        row["attempt_id"],
                        row["occurrence_id"],
                        category,
                        reason,
                        now_us,
                    ),
                )
                db.execute(
                    "UPDATE attempts SET state=?,finished_at_us=?,reason_code=? "
                    "WHERE attempt_id=? AND state='running'",
                    (
                        "failed" if state == "retry_wait" else state,
                        now_us,
                        reason,
                        row["attempt_id"],
                    ),
                )
                db.execute(
                    "UPDATE occurrences SET state=?,reason_code=?,next_due_at_us=?,"
                    "row_version=row_version+1,updated_at_us=? "
                    "WHERE occurrence_id=? AND row_version=?",
                    (
                        state,
                        reason,
                        next_due,
                        now_us,
                        row["occurrence_id"],
                        row["row_version"],
                    ),
                )
                recovered.append(
                    {
                        "occurrence_id": row["occurrence_id"],
                        "attempt_id": row["attempt_id"],
                        "state": state,
                        "reason_code": reason,
                        "receipt_id": rid,
                    }
                )
        return recovered
