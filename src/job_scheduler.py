"""Synchronous, offline D2B FakeClock Scheduler for the D2A SQLite Store.

A tick records due one-shot/daily *bookkeeping* only. It never dispatches,
authenticates, authorizes, creates Attempts/Receipts, or polls a system clock.
Stored ready slots are NOT effect permission: D3 must recheck live deadline
and Policy Gate immediately at effect intent.

This same-repository MVI deliberately reuses private D2A date/stamp helpers to
avoid planner/Store DST divergence. They are not a public, stable API. Stored
cursors are not a global last-tick watermark; backward clock changes cannot
all be detected. Unpinned tzdb changes to already scanned dates cannot be
reconciled. One trigger batch is atomic; an entire tick is not.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.job_store import (
    JobStore,
    ScanDecision,
    StoreError,
    _daily_civil_date,
    _expected_daily_stamp,
    _next_civil_date,
    _utc_from_microseconds,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_TRIGGER_LIMIT = 32
_MAX_DAILY_SLOTS = 32


@dataclass(frozen=True, slots=True)
class TickReport:
    """Bounded aggregate for one explicit synchronous call, not a job receipt."""

    now_us: int
    triggers_scanned: int
    ready_slots: int
    missed_slots: int
    precreation_skips: int
    batch_cap_hits: int
    has_more_triggers: bool
    next_after_trigger_id: str | None


def _clock_microseconds(clock_value: object) -> int:
    """Convert one aware UTC snapshot exactly; never round a float timestamp."""
    if type(clock_value) is not datetime or clock_value.tzinfo is None:
        raise StoreError("INVALID_SCHEDULER_CLOCK")
    try:
        offset = clock_value.utcoffset()
        if offset != timedelta(0):
            raise StoreError("INVALID_SCHEDULER_CLOCK")
        delta = clock_value.astimezone(UTC) - _EPOCH
    except (OverflowError, ValueError, TypeError) as exc:
        raise StoreError("INVALID_SCHEDULER_CLOCK") from exc
    microseconds = (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000 + delta.microseconds
    if not 0 <= microseconds < 2**63:
        raise StoreError("UNSUPPORTED_SCHEDULER_CLOCK")
    return microseconds


def _decision(
    *,
    slot_key: str,
    scheduled_at_us: int,
    now_us: int,
    created_at_us: int,
    misfire_grace_us: int,
    gap: bool = False,
) -> ScanDecision:
    """Classify one already-due time; caller must enforce due-before-create."""
    if scheduled_at_us < created_at_us:
        return ScanDecision(
            slot_key, scheduled_at_us, "skip_precreation", "SKIP_PRECREATION"
        )
    if gap:
        return ScanDecision(
            slot_key, scheduled_at_us, "missed", "NONEXISTENT_LOCAL_TIME"
        )
    if now_us - scheduled_at_us > misfire_grace_us:
        return ScanDecision(slot_key, scheduled_at_us, "missed", "MISFIRE_TOO_OLD")
    return ScanDecision(slot_key, scheduled_at_us, "ready")


def _plan(trigger: dict[str, Any], now_us: int) -> tuple[ScanDecision, ...]:
    """Return <=32 contiguous due slots from an untrusted discovery snapshot.

    D2A revalidates the authoritative persisted trigger, job and decisions
    under its own BEGIN IMMEDIATE transaction on every nonempty batch.
    """
    created = trigger["created_at_us"]
    if now_us < created:
        return ()
    kind = trigger["kind"]
    if kind == "one_shot":
        if trigger["cursor_key"] is not None:
            return ()
        run_at = trigger["run_at_us"]
        if run_at > now_us:
            return ()
        return (
            _decision(
                slot_key=f"once:{run_at}",
                scheduled_at_us=run_at,
                now_us=now_us,
                created_at_us=created,
                misfire_grace_us=trigger["misfire_grace_us"],
            ),
        )
    if kind != "daily":
        raise StoreError("TRIGGER_NOT_SCHEDULABLE")

    # Use the exact D2A validation helpers; do not duplicate timezone rules.
    zone = ZoneInfo(trigger["timezone_name"])
    now_local_date = _utc_from_microseconds(now_us).astimezone(zone).date()
    cursor = trigger["cursor_key"]
    if cursor is None:
        day = _utc_from_microseconds(created).astimezone(zone).date()
    else:
        day = _next_civil_date(_daily_civil_date(cursor))

    decisions: list[ScanDecision] = []
    for index in range(_MAX_DAILY_SLOTS):
        # A future local date is never due. Do not examine its DST transitions
        # (which could be unsupported) before committing already-due slots.
        if day > now_local_date:
            break
        stamp_us, is_gap = _expected_daily_stamp(
            day, trigger["timezone_name"], trigger["local_hhmm"]
        )
        if stamp_us > now_us:
            break
        decisions.append(
            _decision(
                slot_key=day.isoformat(),
                scheduled_at_us=stamp_us,
                now_us=now_us,
                created_at_us=created,
                misfire_grace_us=trigger["misfire_grace_us"],
                gap=is_gap,
            )
        )
        if index + 1 < _MAX_DAILY_SLOTS:
            day = _next_civil_date(day)
    return tuple(decisions)


class JobScheduler:
    """Explicitly invoked local planner; not a service, timer or executor."""

    def __init__(self, store: JobStore, clock: Callable[[], datetime]) -> None:
        if not isinstance(store, JobStore) or not callable(clock):
            raise StoreError("INVALID_SCHEDULER")
        self._store = store
        self._clock = clock

    def tick(
        self,
        *,
        after_trigger_id: str | None = None,
        trigger_limit: int = 16,
    ) -> TickReport:
        """Scan one bounded page once, using exactly one injected UTC time.

        For a backlog, perform another full sweep to revisit a capped trigger.
        For pagination, pass the returned continuation key. No automatic
        stale-cursor retry: propagate conflicts for a fresh caller-driven tick.
        """
        if (
            type(trigger_limit) is not int
            or not 1 <= trigger_limit <= _MAX_TRIGGER_LIMIT
        ):
            raise StoreError("INVALID_TRIGGER_LIMIT")
        now_us = _clock_microseconds(self._clock())
        rows = self._store.list_enabled_triggers(
            limit=trigger_limit + 1, after_trigger_id=after_trigger_id
        )
        has_more = len(rows) > trigger_limit
        page = rows[:trigger_limit]
        counts = {"ready": 0, "missed": 0, "skip_precreation": 0}
        cap_hits = 0
        for trigger in page:
            decisions = _plan(trigger, now_us)
            if not decisions:
                continue
            self._store.apply_schedule_batch(
                trigger["trigger_id"],
                expected_generation=trigger["generation"],
                expected_version=trigger["row_version"],
                expected_fingerprint=trigger["fingerprint"],
                expected_cursor_key=trigger["cursor_key"],
                decisions=decisions,
                next_cursor_key=decisions[-1].slot_key,
                now_us=now_us,
            )
            for slot in decisions:
                counts[slot.disposition] += 1
            if trigger["kind"] == "daily" and len(decisions) == _MAX_DAILY_SLOTS:
                cap_hits += 1
        return TickReport(
            now_us=now_us,
            triggers_scanned=len(page),
            ready_slots=counts["ready"],
            missed_slots=counts["missed"],
            precreation_skips=counts["skip_precreation"],
            batch_cap_hits=cap_hits,
            has_more_triggers=has_more,
            next_after_trigger_id=page[-1]["trigger_id"] if has_more else None,
        )
