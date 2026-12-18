"""Current-invocation readiness, safe operational events and exit severity."""

from dataclasses import asdict, dataclass
from datetime import date
import re

from src.domain.jquants_backfill_policy import StopReason
from src.domain.jquants_daily_stop_policy import StopAction

EXIT_SEVERITY = {0: 0, 2: 1, 1: 2, 3: 3}
STAGES = frozenset({"AUDIT", "CALENDAR", "DAILY", "BACKFILL", "OPS", "INGESTION"})
REASONS = frozenset({
    "NONE", "PASS", "AUDIT_FAILED", "INITIALIZATION_ERROR", "STAGE_FAILED",
    "STATE_ERROR", "STOP_STATE_SAVE_FAILED", "LOCAL_EVENT_FAILED", "SLACK_NOTIFY_FAILED",
    "ALL_FLAG", "BACKFILL_FLAG", "UNKNOWN", "GLOBAL_ALREADY_RUNNING",
    "CALENDAR_MISMATCH", "CALENDAR_MISSING", "CALENDAR_INVALID",
    "STALE_LOCK_CHECK_REQUIRED", "DAILY_NOT_READY", "CALENDAR_NOT_READY",
    "HOLIDAY", "NOT_PUBLISHED", "CALENDAR_MISSING", "REVIEW_EXCLUDED",
    "DAILY_STOPPED", "STOPPED_EARLIER", "EVALUATION_INCOMPLETE",
    "AUTH_ERROR", "PERMISSION_ERROR", "PERMISSION_OR_CONTRACT_ERROR", "DISK_SPACE_CRITICAL",
    "DISK_UNMEASURABLE", "RATE_LIMITED", "TRANSPORT_ERROR", "API_ERROR", "HTTP_ERROR",
    "RATE_LIMIT_ABORTED", "CONSECUTIVE_FAILED", "CONSECUTIVE_FAILED_3",
    "STORAGE_OR_FORMAT_ERROR", "SERVER_ERROR", "CLIENT_REQUEST_ERROR", "QUALITY_ERROR",
    "UNKNOWN_ERROR", "HTTP_401", "HTTP_403_IN_RANGE", "UNEXPECTED_400_IN_RANGE",
    "QUALITY_VALIDATION_FAILED", "FAILED_RECOVERY_TARGET", "RESPONSE_SCHEMA_ERROR",
    "RAW_STORE_ERROR", "DATASET_ALREADY_RUNNING", "BLOCKED_BY_FLAG",
    "COMPLETED", "COMPLETED_WITH_REVIEW", "BUDGET_EXHAUSTED", "STOPPED",
    "STOPPED_TODAY", "LOCK_SKIPPED", "JST_DAY_CHANGED", "BACKFILL_NOT_COMPLETE",
    "STOP_STATE_UNKNOWN", "REPEATED_TODAY_STOP", "NO_GO", "ATTENTION",
    "METRICS_SAVE_FAILED",
}) | frozenset(reason.value for reason in StopReason)
STATUSES = frozenset({
    "COMPLETE", "FAILED", "SKIPPED", "ATTENTION", "NOT_PUBLISHED", "HOLIDAY",
    "COMPLETED", "COMPLETED_WITH_REVIEW", "BUDGET_EXHAUSTED", "BLOCKED_BY_FLAG",
    "STOPPED_TODAY", "LOCK_SKIPPED", "STOPPED", "JST_DAY_CHANGED", "DAILY_STOPPED",
})


def aggregate_exit_codes(codes) -> int:
    return max(codes, key=EXIT_SEVERITY.__getitem__, default=0)


def daily_ready(result, today: date) -> bool:
    if (
        result.run_date != today or result.decision.value != "TARGET"
        or len(result.outcomes) != 2
        or {item.dataset for item in result.outcomes} != {"daily", "master"}
    ):
        return False
    daily = next(item for item in result.outcomes if item.dataset == "daily")
    master = next(item for item in result.outcomes if item.dataset == "master")
    return (
        daily.ran and daily.status == "COMPLETE" and daily.exit_code == 0
        and daily.verdict == "Go" and not daily.not_evaluated
        and daily.stop_action not in (StopAction.STOP_TODAY, StopAction.HALT_FLAG)
        and master.stop_action not in (StopAction.STOP_TODAY, StopAction.HALT_FLAG)
        and master.exit_code != 3
        and not master.metrics_persistence_failed
    )


@dataclass(frozen=True)
class JQuantsOpsEvent:
    invocation_id: str
    stage: str
    day: str
    exit_code: int
    status: str
    reason: str = "NONE"
    dataset: str | None = None
    stop_scope: str = "UNKNOWN"
    scheduled: bool = False
    event_id: str = "RESULT"
    target_day: str | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[0-9a-f]{32}", self.invocation_id):
            raise ValueError("invalid invocation id")
        if date.fromisoformat(self.day).isoformat() != self.day:
            raise ValueError("invalid date")
        if self.target_day is not None:
            if not isinstance(self.target_day, str) or date.fromisoformat(self.target_day).isoformat() != self.target_day:
                raise ValueError("invalid target date")
        if self.stage not in STAGES or type(self.exit_code) is not int or self.exit_code not in EXIT_SEVERITY:
            raise ValueError("invalid operational event")
        if self.status not in STATUSES or self.reason not in REASONS:
            raise ValueError("invalid operational code")
        if self.dataset not in (None, "daily", "minute", "master") or self.stop_scope not in (
            "UNKNOWN", "NONE", "ALL_FLAG", "BACKFILL_FLAG",
        ):
            raise ValueError("invalid operational scope")
        if type(self.scheduled) is not bool or self.event_id not in (
            "RESULT", "RATE_LIMIT_ABORTED", "SLACK_NOTIFY_FAILED", "LOCAL_EVENT_FAILED",
            "STOP_STATE_SAVE_FAILED", "STALE_LOCK_CHECK_REQUIRED",
            "METRICS_SAVE_FAILED",
        ):
            raise ValueError("invalid event id")

    def as_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class JQuantsOpsSummary:
    day: str
    overall_status: str
    calendar_status: str
    daily_daily_status: str
    daily_minute_status: str
    backfill_daily_status: str
    backfill_minute_status: str
    backfill_daily_processed: int
    backfill_minute_processed: int
    budget_exhausted: bool
    exit_code: int
    daily_master_status: str = "NOT_RUN"
    backfill_master_status: str = "NOT_RUN"
    backfill_master_processed: int = 0

    def __post_init__(self):
        if date.fromisoformat(self.day).isoformat() != self.day:
            raise ValueError("invalid summary date")
        allowed_statuses = STATUSES | {"NOT_RUN"}
        if any(status not in allowed_statuses for status in (
            self.overall_status, self.calendar_status,
            self.daily_daily_status, self.daily_minute_status,
            self.backfill_daily_status, self.backfill_minute_status,
            self.daily_master_status, self.backfill_master_status,
        )):
            raise ValueError("invalid summary status")
        if any(type(count) is not int or count < 0 for count in (
            self.backfill_daily_processed, self.backfill_minute_processed,
            self.backfill_master_processed,
        )):
            raise ValueError("invalid processed count")
        if type(self.budget_exhausted) is not bool:
            raise ValueError("invalid budget status")
        if type(self.exit_code) is not int or self.exit_code not in EXIT_SEVERITY:
            raise ValueError("invalid exit code")
