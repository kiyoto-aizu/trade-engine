"""Past-data backfill job (doc 18 §1, §2, §4-2). One day at a time, oldest first."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
import math
from pathlib import Path
from time import monotonic
from typing import Any, Protocol

from src.application.jquants_single_day_ingestion import JQuantsIngestionSummary
from src.domain.jquants_backfill_plan import (
    BackfillDatasetBusyError, BackfillInputVerificationError, BackfillPlan,
)
from src.domain.jquants_backfill_policy import (
    DAILY_BUDGET_SECONDS,
    DayObservation,
    StopReason,
    StopScope,
    decide_after_day,
    effective_budget_seconds,
    is_repeated_today_stop,
    next_failed_streak,
)
from src.domain.jquants_contract_range import is_within_contract
from src.domain.jquants_disk_space import (
    DEFAULT_RUN_BYTES,
    DiskVerdict,
    VolumeNeed,
    backfill_may_start,
    judge_volumes,
)
from src.infrastructure.market_data.jquants_backfill_state import (
    BackfillLockedError,
    BackfillStateError,
    JQuantsBackfillStateStore,
)
from src.infrastructure.market_data.jquants_disk_space import measure_volume

JST = timezone(timedelta(hours=9))


def jst_today() -> date:
    return datetime.now(JST).date()


class BackfillOutcome(StrEnum):
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_REVIEW = "COMPLETED_WITH_REVIEW"  # done, but dates await a human check
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"  # normal end; the next run continues
    BLOCKED_BY_FLAG = "BLOCKED_BY_FLAG"
    STOPPED_TODAY = "STOPPED_TODAY"
    LOCK_SKIPPED = "LOCK_SKIPPED"
    STOPPED = "STOPPED"
    JST_DAY_CHANGED = "JST_DAY_CHANGED"


class BackfillStopFlagStatus(StrEnum):
    KNOWN = "KNOWN"
    UNKNOWN_LOCK_HELD = "UNKNOWN_LOCK_HELD"


_CAUSE_STOP_REASONS = (StopReason.UNEXPECTED_400_IN_RANGE, StopReason.UNKNOWN_STATUS)


_EXIT_CODES = {
    BackfillOutcome.COMPLETED: 0,
    BackfillOutcome.COMPLETED_WITH_REVIEW: 0,
    BackfillOutcome.BUDGET_EXHAUSTED: 0,
    BackfillOutcome.BLOCKED_BY_FLAG: 2,
    BackfillOutcome.STOPPED_TODAY: 2,
    BackfillOutcome.LOCK_SKIPPED: 2,
    BackfillOutcome.STOPPED: 1,
    BackfillOutcome.JST_DAY_CHANGED: 2,
}


class _Planner(Protocol):
    def plan(self, dataset: str, start: date, end: date, today: date) -> BackfillPlan: ...


class _Ingestion(Protocol):
    def run(
        self, *, dataset: str, date: str, refresh: bool = False, canonical_only: bool = False,
    ) -> JQuantsIngestionSummary: ...


@dataclass
class BackfillResult:
    dataset: str
    outcome: BackfillOutcome
    reason: StopReason | None = None
    stop_flag: dict[str, str] | None = None
    stop_flag_status: BackfillStopFlagStatus = BackfillStopFlagStatus.KNOWN
    processed: list[date] = field(default_factory=list)
    failed: list[date] = field(default_factory=list)
    skipped_out_of_range: list[date] = field(default_factory=list)
    attention: list[date] = field(default_factory=list)
    review_excluded: list[date] = field(default_factory=list)
    remaining_targets: int = 0
    spent_seconds: float | None = None

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.outcome]

    def as_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "outcome": self.outcome.value,
            "reason": None if self.reason is None else self.reason.value,
            "stop_flag": self.stop_flag,
            "stop_flag_status": self.stop_flag_status.value,
            "processed": [d.isoformat() for d in self.processed],
            "failed": [d.isoformat() for d in self.failed],
            "skipped_out_of_range": [d.isoformat() for d in self.skipped_out_of_range],
            "attention": [d.isoformat() for d in self.attention],
            "review_excluded": [d.isoformat() for d in self.review_excluded],
            "remaining_targets": self.remaining_targets,
            "spent_seconds": None if self.spent_seconds is None else round(self.spent_seconds, 1),
        }


class JQuantsBackfillUseCase:
    def __init__(
        self,
        planner: _Planner,
        ingestion: _Ingestion,
        state: JQuantsBackfillStateStore,
        *,
        raw_directory: Path | str,
        canonical_directory: Path | str,
        today_provider: Callable[[], date] = jst_today,
        volume_probe: Callable[[Path | str], tuple[int, int]] = measure_volume,
        budget_seconds: float = DAILY_BUDGET_SECONDS,
        approved_budget_date: date | None = None,
        approved_total_budget_seconds: float | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if (approved_budget_date is None) != (approved_total_budget_seconds is None):
            raise ValueError("approved budget date and total must be specified together")
        if approved_total_budget_seconds is not None and (
            not math.isfinite(approved_total_budget_seconds)
            or approved_total_budget_seconds <= DAILY_BUDGET_SECONDS
        ):
            raise ValueError("approved total budget must be finite and exceed the daily budget")
        self._planner = planner
        self._ingestion = ingestion
        self._state = state
        self._raw_directory = raw_directory
        self._canonical_directory = canonical_directory
        self._today_provider = today_provider
        self._volume_probe = volume_probe
        self._budget_seconds = budget_seconds
        self._approved_budget_date = approved_budget_date
        self._approved_total_budget_seconds = approved_total_budget_seconds
        self._clock = clock
        self._max_days: int | None = None
    def run(
        self, dataset: str, start: date, end: date, *, max_days: int | None = None
    ) -> BackfillResult:
        self._max_days = max_days
        today = self._today_provider()
        result = BackfillResult(dataset, BackfillOutcome.COMPLETED)
        try:
            with self._state.global_lock():
                return self.run_locked(dataset, start, end, max_days=max_days, today=today)
        except BackfillLockedError:
            result.outcome = BackfillOutcome.LOCK_SKIPPED
            result.stop_flag_status = BackfillStopFlagStatus.UNKNOWN_LOCK_HELD
            return result

    def run_locked(
        self, dataset: str, start: date, end: date, *,
        max_days: int | None = None, today: date | None = None,
    ) -> BackfillResult:
        self._max_days = max_days
        today = today or self._today_provider()
        if self._approved_budget_date is not None and self._approved_budget_date != today:
            raise ValueError("approved budget date must match the execution day")
        result = BackfillResult(dataset, BackfillOutcome.COMPLETED)
        blocked = self._blocked_outcome(dataset, today)
        if blocked is not None:
            result.outcome = blocked
        else:
            result = self._run_locked(dataset, start, end, today, result)
        result.stop_flag = self._state.stop_flag()
        return result

    def _blocked_outcome(self, dataset: str, today: date) -> BackfillOutcome | None:
        if self._state.stop_flag() is not None:
            return BackfillOutcome.BLOCKED_BY_FLAG
        if self._state.is_stopped_today(dataset, today):
            return BackfillOutcome.STOPPED_TODAY
        return None

    def _run_locked(
        self, dataset: str, start: date, end: date, today: date, result: BackfillResult
    ) -> BackfillResult:
        self._state.archive_expired_unmeasured_budget(today)
        limited = dataset == "minute"
        budget = self._state.budget(today, self._budget_seconds) if limited else None
        result.spent_seconds = budget["spent_seconds"] if budget is not None else None
        try:
            plan = self._planner.plan(dataset, start, end, today)
        except BackfillDatasetBusyError as exc:
            result.failed.append(exc.target_date)
            self._stop(result, dataset, today, StopScope.END_JOB, StopReason.DATASET_ALREADY_RUNNING)
            return result
        except BackfillInputVerificationError as exc:
            result.failed.append(exc.target_date)
            self._stop(result, dataset, today, StopScope.END_JOB, StopReason.INPUT_VERIFICATION_FAILED)
            return result
        reviewed = self._state.review_dates(dataset)
        result.review_excluded = sorted(d for d in reviewed if start <= d <= end)
        requested = plan.targets if limited else (*plan.targets, *plan.in_progress)
        targets = sorted({d for d in requested if d not in reviewed})
        result.attention = list(plan.attention)
        held = budget["held"] if budget is not None else False
        sizes = dict(DEFAULT_RUN_BYTES[dataset])
        for index, day in enumerate(targets):
            result.remaining_targets = len(targets) - index
            now = self._today_provider()
            if now != today:
                if not is_within_contract(dataset, day, now):
                    result.skipped_out_of_range.append(day)
                result.outcome = BackfillOutcome.JST_DAY_CHANGED
                return result
            if not is_within_contract(dataset, day, now):
                # The range rolled over after planning; skip without sending a request.
                result.skipped_out_of_range.append(day)
                continue
            budget_exhausted = (
                budget is not None and result.spent_seconds is not None
                and result.spent_seconds >= effective_budget_seconds(self._budget_limit(budget), held)
            )
            if budget_exhausted or (self._max_days is not None and len(result.processed) >= self._max_days):
                result.outcome = BackfillOutcome.STOPPED if result.failed else BackfillOutcome.BUDGET_EXHAUSTED
                if result.processed and not result.failed:
                    self._state.reset_today_stops(dataset)
                return result
            started = self._clock() if limited else None
            if limited:
                self._state.begin_budget_day(today, dataset, day, held)
            held, stopped = self._process_day(
                result, dataset, day, now, sizes, held,
                refresh=not limited and day in plan.retry_targets,
                canonical_only=not limited and day in plan.canonical_only_targets,
            )
            if started is not None:
                result.spent_seconds = self._state.finish_budget_day(self._clock() - started, held)
            result.remaining_targets = len(targets) - index - 1
            if stopped:
                return result
            if self._today_provider() != today:
                result.outcome = BackfillOutcome.JST_DAY_CHANGED
                return result
        result.remaining_targets = 0
        if result.processed and not result.failed:
            self._state.reset_today_stops(dataset)
        if result.failed:
            result.outcome = BackfillOutcome.STOPPED
        elif result.attention or (limited and plan.in_progress) or result.review_excluded:
            result.outcome = BackfillOutcome.COMPLETED_WITH_REVIEW
        return result

    def _budget_limit(self, budget: dict[str, Any]) -> float:
        # Approval is invocation-local; persisted limits and spent time stay unchanged.
        if (
            self._approved_budget_date is not None
            and self._approved_total_budget_seconds is not None
            and budget["date"] == self._approved_budget_date.isoformat()
        ):
            return self._approved_total_budget_seconds
        return budget["limit_seconds"]

    def _process_day(
        self, result, dataset, day, now, sizes, held, *, refresh=False, canonical_only=False,
    ) -> tuple[bool, bool]:
        disk = self._check_disk(sizes)
        if disk is None:
            self._stop(result, dataset, now, StopScope.END_JOB, StopReason.DISK_FLOOR)
            return held, True
        verdict, floor_ok = disk
        if verdict is DiskVerdict.STOP:
            self._stop(result, dataset, now, StopScope.ALL_FLAG, StopReason.DISK_SPACE_CRITICAL)
            return held, True
        if not floor_ok:
            self._stop(result, dataset, now, StopScope.BACKFILL_FLAG, StopReason.DISK_FLOOR)
            return held, True
        held = held or verdict is DiskVerdict.HOLD
        # A newly observed Hold reduces the *shared* allowance before starting this date.
        if dataset == "minute":
            active_budget = self._state.load()["shared_budget"]
            if active_budget is None:
                raise BackfillStateError("backfill budget is missing")
            if active_budget["spent_seconds"] >= effective_budget_seconds(
                self._budget_limit(active_budget), held,
            ):
                result.outcome = BackfillOutcome.BUDGET_EXHAUSTED
                return held, True
        if canonical_only:
            summary = self._ingestion.run(dataset=dataset, date=day.isoformat(), canonical_only=True)
        elif refresh:
            summary = self._ingestion.run(dataset=dataset, date=day.isoformat(), refresh=True)
        else:
            summary = self._ingestion.run(dataset=dataset, date=day.isoformat())
        if dataset != "minute" and summary.error_category == "DATASET_ALREADY_RUNNING":
            result.failed.append(day)
            self._stop(result, dataset, now, StopScope.END_JOB, StopReason.DATASET_ALREADY_RUNNING)
            return held, True
        result.processed.append(day)
        if dataset != "minute" and summary.status == "FAILED":
            result.failed.append(day)
        elapsed = float(summary.durations_seconds.get("total", 0.0))
        if summary.raw_size_bytes > 0:
            sizes["raw"] = summary.raw_size_bytes
        if summary.canonical_size_bytes > 0:
            sizes["canonical"] = summary.canonical_size_bytes
        streak = next_failed_streak(self._state.failed_streak(dataset), summary.status)
        self._state.set_failed_streak(dataset, streak)
        metrics = summary.execution_metrics
        decision = decide_after_day(DayObservation(
            dataset=dataset, target_date=day, today=now, status=summary.status,
            error_category=summary.error_category, warnings=tuple(summary.warnings),
            rate_limit_429_count=_count(metrics.get("rate_limit_429_count")),
            retry_count=_count(metrics.get("retry_count")),
            elapsed_seconds=elapsed, failed_streak=streak,
        ))
        if summary.status == "ATTENTION" and day not in result.attention:
            result.attention.append(day)
        if decision.scope is not StopScope.NONE:
            assert decision.reason is not None
            if decision.reason is not StopReason.RATE_LIMITED or summary.status != "COMPLETE":
                self._record_review(dataset, day, decision.reason)
            self._stop(result, dataset, now, decision.scope, decision.reason)
            return held, True
        if getattr(summary, "metrics_persistence_failed", False):
            result.outcome = BackfillOutcome.STOPPED
            return held, True
        return held or decision.hold, False

    def _record_review(self, dataset: str, day: date, reason: StopReason) -> None:
        try:
            if reason is StopReason.PERMISSION_ERROR:
                self._state.mark_review("PERMISSION_403", dataset, day)
            elif dataset != "minute" and reason in (
                StopReason.RATE_LIMITED, StopReason.QUALITY_ERROR, StopReason.UNKNOWN_FIELDS,
            ):
                self._state.mark_review(reason.value, dataset, day)
            elif reason in (
                StopReason.OUT_OF_CONTRACT_400, StopReason.UNEXPECTED_400_IN_RANGE,
                StopReason.UNKNOWN_STATUS,
            ):
                # 同じ日を次回も再送しないよう、400・未知statusも要確認に入れる。
                self._state.mark_review(reason.value, dataset, day)
        except BackfillStateError as exc:
            contextual_error = exc.with_write_context(reason.value, dataset)
            if contextual_error is None:
                raise
            raise contextual_error from None

    def _stop(
        self, result: BackfillResult, dataset: str, day: date, scope: StopScope,
        reason: StopReason,
    ) -> None:
        result.outcome = BackfillOutcome.STOPPED
        result.reason = reason
        try:
            if scope is StopScope.TODAY:
                self._state.record_today_stop(dataset, day, reason.value)
                history = [(d, StopReason(r)) for d, r in self._state.today_stop_dates(dataset)]
                if is_repeated_today_stop(history, reason):
                    self._state.set_stop_flag(
                        StopScope.BACKFILL_FLAG.value, StopReason.REPEATED_TODAY_STOP.value, day,
                        dataset=dataset,
                    )
            elif scope in (StopScope.BACKFILL_FLAG, StopScope.ALL_FLAG):
                self._state.set_stop_flag(scope.value, reason.value, day, dataset=dataset)
            elif reason in _CAUSE_STOP_REASONS:
                # 全日で同じ400・未知statusが続く系統的な不具合は、人間の確認を必須にする。
                self._state.record_cause_stop(dataset, day, reason.value)
                history = [(d, StopReason(r)) for d, r in self._state.cause_stop_dates(dataset)]
                if is_repeated_today_stop(history, reason):
                    self._state.set_stop_flag(
                        StopScope.BACKFILL_FLAG.value, StopReason.REPEATED_REVIEW_STOP.value, day,
                        dataset=dataset,
                    )
        except BackfillStateError as exc:
            contextual_error = exc.with_write_context(
                exc.cause_reason or reason.value, dataset,
            )
            if contextual_error is None:
                raise
            raise contextual_error from None

    def _check_disk(self, sizes: dict[str, int]) -> tuple[DiskVerdict, bool] | None:
        """Return (verdict, floor_ok) before one day's fetch, or None when unmeasurable."""
        try:
            raw_free, raw_device = self._volume_probe(self._raw_directory)
            canonical_free, canonical_device = self._volume_probe(self._canonical_directory)
        except OSError:
            return None
        if raw_device == canonical_device:
            volumes = [(raw_free, sizes["raw"] + sizes["canonical"])]
        else:
            volumes = [(raw_free, sizes["raw"]), (canonical_free, sizes["canonical"])]
        needs = [VolumeNeed(free, needed) for free, needed in volumes]
        floor_ok = all(backfill_may_start(free, needed) for free, needed in volumes)
        return judge_volumes(needs), floor_ok


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
