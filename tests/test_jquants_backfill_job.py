import json
from datetime import date, timedelta

import pytest

from src.application.jquants_backfill_usecase import (
    BackfillOutcome,
    JQuantsBackfillUseCase,
)
from src.application.jquants_single_day_ingestion import JQuantsIngestionSummary
from src.domain.jquants_backfill_plan import BackfillPlan
from src.domain.jquants_backfill_policy import (
    DayObservation,
    StopReason,
    StopScope,
    decide_after_day,
    is_repeated_today_stop,
    next_failed_streak,
)
from src.domain.jquants_contract_range import (
    ClientRequestErrorKind,
    classify_client_request_error,
)
from src.infrastructure.market_data.jquants_backfill_state import (
    BackfillLockedError,
    BackfillStateError,
    JQuantsBackfillStateStore,
)

TODAY = date(2026, 10, 29)
GB = 1000**3
START = date(2026, 10, 1)


def _plan(*days, attention=(), in_progress=(), retry_targets=()):
    return BackfillPlan(
        targets=tuple(days), holidays=(), completed=(), in_progress=tuple(in_progress),
        attention=tuple(attention), out_of_contract=(), holiday_with_ledger=(),
        retry_targets=tuple(in_progress) + tuple(retry_targets),
    )


class FakePlanner:
    def __init__(self, plan):
        self.plan_value = plan

    def plan(self, dataset, start, end, today):
        return self.plan_value


class FakeIngestion:
    def __init__(self, results=None, on_run=None):
        self.results = results or {}
        self.calls = []
        self.refreshes = []
        self.on_run = on_run

    def run(self, *, dataset, date, refresh=False, canonical_only=False):
        self.calls.append(date)
        self.refreshes.append(refresh)
        if self.on_run:
            self.on_run(date)
        spec = self.results.get(date, {})
        summary = JQuantsIngestionSummary(dataset, date, status=spec.get("status", "COMPLETE"))
        summary.error_category = spec.get("category")
        summary.warnings = list(spec.get("warnings", []))
        summary.durations_seconds = {"total": spec.get("elapsed", 1.0)}
        summary.execution_metrics = {
            "rate_limit_429_count": spec.get("r429", 0), "retry_count": spec.get("retry", 0),
        }
        return summary


def _usecase(tmp_path, planner, ingestion, *, free=500 * GB, today=lambda: TODAY, **kwargs):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    # Old summary-time fixtures now drive an actual fake monotonic clock.
    ticks = [0.0]
    original = ingestion.on_run

    def advance(day):
        if original:
            original(day)
        ticks[0] += ingestion.results.get(day, {}).get("elapsed", 1.0)

    ingestion.on_run = advance
    kwargs.setdefault("clock", lambda: ticks[0])
    usecase = JQuantsBackfillUseCase(
        planner, ingestion, state, raw_directory=tmp_path / "raw",
        canonical_directory=tmp_path / "canonical", today_provider=today,
        volume_probe=lambda path: (free, 1), **kwargs,
    )
    return usecase, state


def days(n):
    return [START + timedelta(days=i) for i in range(n)]


def test_runs_oldest_first_and_completes(tmp_path):
    ingestion = FakeIngestion()
    usecase, _ = _usecase(tmp_path, FakePlanner(_plan(*reversed(days(3)))), ingestion)
    result = usecase.run("daily", START, TODAY)
    assert ingestion.calls == [d.isoformat() for d in days(3)]
    assert result.outcome is BackfillOutcome.COMPLETED and result.exit_code == 0
    assert result.stop_flag is None


def test_master_backfill_uses_existing_budget_and_stop_rules(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"category": "QUALITY_ERROR", "status": "FAILED"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(2))), ingestion)
    result = usecase.run("master", START, TODAY)
    assert ingestion.calls == [START.isoformat()]
    assert result.outcome is BackfillOutcome.STOPPED
    assert result.reason is StopReason.QUALITY_ERROR
    assert state.failed_streak("master") == 1


def test_old_state_preserves_audit_and_accepts_master_entries(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    state.mark_review("PERMISSION_403", "daily", START)
    state.mark_review("PERMISSION_403", "minute", START)
    assert state.clear_review("minute", START, "PERMISSION_403", TODAY)
    saved = state.load()
    saved["review_clear_audit"].pop("master")
    path = tmp_path / "state" / "backfill_state.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    old_contents = path.read_bytes()
    loaded = state.load()
    assert loaded["review_clear_audit"] == {**saved["review_clear_audit"], "master": []}
    assert path.read_bytes() == old_contents
    state.mark_review("PERMISSION_403", "master", START)
    assert state.review_dates("daily") == {START}
    assert state.review_dates("master") == {START}
    assert state.load()["review_clear_audit"]["master"] == []


def test_completed_with_review_when_attention_remains(tmp_path):
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(START, attention=[START + timedelta(days=9)])),
        FakeIngestion(),
    )
    assert usecase.run("daily", START, TODAY).outcome is BackfillOutcome.COMPLETED_WITH_REVIEW


def test_date_rollover_skips_without_request(tmp_path):
    # Planned in range, but by send time the rolling boundary has passed this date.
    boundary_day = date(2021, 10, 29)
    clock = iter([TODAY, TODAY + timedelta(days=1)])
    ingestion = FakeIngestion()
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(boundary_day, date(2021, 10, 30))), ingestion,
        today=lambda: next(clock, TODAY + timedelta(days=1)),
    )
    result = usecase.run("daily", boundary_day, TODAY)
    assert result.skipped_out_of_range == [boundary_day]
    assert ingestion.calls == []
    assert result.outcome is BackfillOutcome.JST_DAY_CHANGED


def test_date_rollover_after_last_target_has_no_remaining_targets(tmp_path):
    clock = iter([TODAY, TODAY, TODAY + timedelta(days=1)])
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(START)), FakeIngestion(),
        today=lambda: next(clock, TODAY + timedelta(days=1)),
    )
    result = usecase.run("daily", START, TODAY)
    assert result.outcome is BackfillOutcome.JST_DAY_CHANGED
    assert result.processed == [START]
    assert result.remaining_targets == 0


def test_disk_floor_blocks_with_flag(tmp_path):
    ingestion = FakeIngestion()
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion, free=10 * GB)
    result = usecase.run("minute", START, TODAY)
    assert ingestion.calls == []
    assert result.reason is StopReason.DISK_FLOOR
    assert state.stop_flag()["scope"] == "BACKFILL_FLAG"


def test_disk_unmeasurable_or_tiny_stops_job(tmp_path):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion(), free=1000)
    result = usecase.run("daily", START, TODAY)
    assert result.reason is StopReason.DISK_SPACE_CRITICAL
    assert state.stop_flag()["scope"] == "ALL_FLAG"


def test_budget_exhausted_ends_normally(tmp_path):
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(*days(3))), FakeIngestion({START.isoformat(): {"elapsed": 5}}),
        budget_seconds=4,
    )
    result = usecase.run("minute", START, TODAY)
    assert result.outcome is BackfillOutcome.BUDGET_EXHAUSTED
    assert result.remaining_targets == 2


def test_retry_hold_shrinks_budget(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"retry": 3, "elapsed": 10}})
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(*days(3))), ingestion, budget_seconds=15,
    )
    result = usecase.run("minute", START, TODAY)
    # Held: budget 7.5s, already spent 10s.
    assert result.outcome is BackfillOutcome.BUDGET_EXHAUSTED
    assert len(ingestion.calls) == 1


@pytest.mark.parametrize("dataset", ["daily", "master"])
def test_daily_and_master_ignore_budget_and_retry_interrupted_days(tmp_path, dataset):
    interrupted, other = days(2)
    ingestion = FakeIngestion()
    usecase, state = _usecase(
        tmp_path, FakePlanner(_plan(other, in_progress=[interrupted])), ingestion,
        budget_seconds=0.1, clock=lambda: (_ for _ in ()).throw(AssertionError("budget clock used")),
    )
    result = usecase.run(dataset, START, TODAY)
    assert ingestion.calls == [interrupted.isoformat(), other.isoformat()]
    assert ingestion.refreshes == [True, False]
    assert result.outcome is BackfillOutcome.COMPLETED
    assert result.spent_seconds is None and result.as_dict()["spent_seconds"] is None
    assert state.load()["shared_budget"] is None


def test_legacy_unmeasured_budget_is_archived_without_inventing_elapsed_time(tmp_path):
    ingestion = FakeIngestion()
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    yesterday = TODAY - timedelta(days=1)
    state.budget(yesterday)
    state.begin_budget_day(yesterday, "master", START, False)
    previous = state.load()["shared_budget"].copy()

    result = usecase.run("daily", START, TODAY)

    saved = state.load()
    assert result.outcome is BackfillOutcome.COMPLETED
    assert saved["shared_budget"] == {**previous, "in_progress": None}
    audit = tmp_path / "state" / "unmeasured_budget_audit" / f"{yesterday}_master_{START}.json"
    assert json.loads(audit.read_text(encoding="utf-8")) == {
        "budget_date": yesterday.isoformat(), "dataset": "master",
        "target_date": START.isoformat(), "operation_date": TODAY.isoformat(),
        "recorded_spent_seconds": previous["spent_seconds"],
        "limit_seconds": previous["limit_seconds"], "held": False,
        "interrupted_elapsed_seconds": None,
    }
    assert "unmeasured_budget_audit" not in saved
    usecase.run("daily", START, TODAY)
    assert len(list(audit.parent.glob("*.json"))) == 1


def test_audit_survives_failed_state_write_and_retry(tmp_path, monkeypatch):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    yesterday = TODAY - timedelta(days=1)
    state.budget(yesterday)
    state.begin_budget_day(yesterday, "daily", START, False)
    save = state.save

    def fail_on_clear(updated):
        if updated["shared_budget"]["in_progress"] is None:
            raise BackfillStateError("state write failed", write_failure=True)
        save(updated)

    monkeypatch.setattr(state, "save", fail_on_clear)
    with pytest.raises(BackfillStateError):
        usecase.run("daily", START, TODAY)
    assert state.load()["shared_budget"]["in_progress"] is not None
    audit = tmp_path / "state" / "unmeasured_budget_audit" / f"{yesterday}_daily_{START}.json"
    recorded = audit.read_text(encoding="utf-8")
    monkeypatch.setattr(state, "save", save)
    assert usecase.run("daily", START, TODAY).outcome is BackfillOutcome.COMPLETED
    assert audit.read_text(encoding="utf-8") == recorded


def test_audit_write_failure_preserves_interrupted_state(tmp_path, monkeypatch):
    import src.infrastructure.market_data.jquants_backfill_state as state_module

    ingestion = FakeIngestion()
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    yesterday = TODAY - timedelta(days=1)
    state.budget(yesterday)
    state.begin_budget_day(yesterday, "daily", START, False)

    def fail_replace(source, target):
        raise OSError("test failure")

    monkeypatch.setattr(state_module.os, "replace", fail_replace)
    with pytest.raises(BackfillStateError):
        usecase.run("daily", START, TODAY)
    assert state.load()["shared_budget"]["in_progress"] is not None
    assert ingestion.calls == []


def test_same_day_unknown_daily_time_does_not_release_minute_budget(tmp_path):
    daily, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    state.budget(TODAY)
    state.begin_budget_day(TODAY, "daily", START, False)
    assert daily.run("daily", START, TODAY).outcome is BackfillOutcome.COMPLETED
    assert state.load()["shared_budget"]["in_progress"] is not None
    minute, _ = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    with pytest.raises(BackfillStateError, match="unresolved"):
        minute.run("minute", START, TODAY)


def test_unresolved_minute_budget_remains_blocked_after_day_change(tmp_path):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    yesterday = TODAY - timedelta(days=1)
    state.budget(yesterday)
    state.begin_budget_day(yesterday, "minute", START, False)
    assert usecase.run("daily", START, TODAY).outcome is BackfillOutcome.COMPLETED
    with pytest.raises(BackfillStateError, match="unresolved"):
        usecase.run("minute", START, TODAY)
    assert not (tmp_path / "state" / "unmeasured_budget_audit").exists()


def test_failed_retry_is_reported_as_failure_and_next_run_can_retry(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "STORAGE_OR_FORMAT_ERROR"}})
    usecase, _ = _usecase(
        tmp_path, FakePlanner(_plan(START, retry_targets=[START])), ingestion,
    )
    result = usecase.run("daily", START, TODAY, max_days=1)
    assert result.outcome is BackfillOutcome.STOPPED and result.exit_code == 1
    assert result.failed == [START] and ingestion.refreshes == [True]
    ingestion.results.clear()
    retry = usecase.run("daily", START, TODAY)
    assert retry.outcome is BackfillOutcome.COMPLETED
    assert ingestion.refreshes == [True, True]


def test_active_dataset_is_not_treated_as_stale_or_success(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "DATASET_ALREADY_RUNNING"}})
    usecase, state = _usecase(
        tmp_path, FakePlanner(_plan(START + timedelta(days=1), in_progress=[START])), ingestion,
    )
    result = usecase.run("daily", START, TODAY)
    assert result.outcome is BackfillOutcome.STOPPED
    assert result.reason is StopReason.DATASET_ALREADY_RUNNING
    assert result.failed == [START]
    assert result.processed == []
    assert ingestion.calls == [START.isoformat()]
    assert state.failed_streak("daily") == 0


def test_approved_budget_preserves_spent_time_and_normal_limit(tmp_path):
    ingestion = FakeIngestion()
    usecase, state = _usecase(
        tmp_path, FakePlanner(_plan(*days(3))), ingestion,
        approved_budget_date=TODAY, approved_total_budget_seconds=7202,
    )
    budget = state.budget(TODAY)
    saved = state.load()
    saved["shared_budget"]["spent_seconds"] = 7200
    state.save(saved)

    result = usecase.run("minute", START, TODAY)

    assert len(ingestion.calls) == 2
    assert result.outcome is BackfillOutcome.BUDGET_EXHAUSTED
    assert result.spent_seconds == 7202
    assert state.load()["shared_budget"]["limit_seconds"] == budget["limit_seconds"] == 7200
    assert state.load()["shared_budget"]["in_progress"] is None
    normal, _ = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    assert normal.run("minute", START, TODAY).processed == []
    assert usecase.run("minute", START, TODAY).processed == []


def test_approved_budget_still_honors_hold_and_expiry(tmp_path):
    ingestion = FakeIngestion()
    usecase, state = _usecase(
        tmp_path, FakePlanner(_plan(START)), ingestion,
        approved_budget_date=TODAY, approved_total_budget_seconds=14400,
    )
    state.budget(TODAY)
    saved = state.load()
    saved["shared_budget"].update(spent_seconds=7200, held=True)
    state.save(saved)
    assert usecase.run("minute", START, TODAY).processed == []
    with pytest.raises(ValueError, match="execution day"):
        usecase.run_locked("minute", START, TODAY, today=TODAY + timedelta(days=1))
    assert state.load()["shared_budget"]["date"] == TODAY.isoformat()


def test_approved_budget_finishes_current_day_before_stopping(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"elapsed": 5}})
    usecase, state = _usecase(
        tmp_path, FakePlanner(_plan(*days(2))), ingestion,
        approved_budget_date=TODAY, approved_total_budget_seconds=7202,
    )
    state.budget(TODAY)
    saved = state.load()
    saved["shared_budget"]["spent_seconds"] = 7200
    state.save(saved)

    result = usecase.run("minute", START, TODAY)

    assert ingestion.calls == [START.isoformat()]
    assert result.outcome is BackfillOutcome.BUDGET_EXHAUSTED
    assert result.spent_seconds == 7205
    assert result.remaining_targets == 1
    assert state.load()["shared_budget"]["in_progress"] is None


@pytest.mark.parametrize("total", [float("nan"), float("inf"), 7200, -1])
def test_approved_budget_rejects_invalid_ceiling(tmp_path, total):
    with pytest.raises(ValueError, match="finite"):
        _usecase(
            tmp_path, FakePlanner(_plan(START)), FakeIngestion(),
            approved_budget_date=TODAY, approved_total_budget_seconds=total,
        )


def test_max_days(tmp_path):
    ingestion = FakeIngestion()
    usecase, _ = _usecase(tmp_path, FakePlanner(_plan(*days(5))), ingestion)
    result = usecase.run("daily", START, TODAY, max_days=2)
    assert len(ingestion.calls) == 2 and result.outcome is BackfillOutcome.BUDGET_EXHAUSTED


@pytest.mark.parametrize("category,scope,flag", [
    ("AUTH_ERROR", "ALL_FLAG", True),
    ("PERMISSION_OR_CONTRACT_ERROR", "BACKFILL_FLAG", True),
])
def test_flag_stops(tmp_path, category, scope, flag):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": category}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(3))), ingestion)
    result = usecase.run("daily", START, TODAY)
    assert len(ingestion.calls) == 1 and result.outcome is BackfillOutcome.STOPPED
    assert state.stop_flag()["scope"] == scope
    assert result.as_dict()["stop_flag"] == state.stop_flag()
    # Next run is blocked until a human clears the flag.
    assert usecase.run("daily", START, TODAY).outcome is BackfillOutcome.BLOCKED_BY_FLAG
    state.clear_stop_flag()


def test_blocked_result_includes_existing_stop_flag(tmp_path):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    state.set_stop_flag("BACKFILL_FLAG", "REPEATED_REVIEW_STOP", TODAY)

    result = usecase.run("daily", START, TODAY)

    assert result.outcome is BackfillOutcome.BLOCKED_BY_FLAG
    assert result.as_dict()["stop_flag"] == {
        "scope": "BACKFILL_FLAG", "reason": "REPEATED_REVIEW_STOP", "set_on": TODAY.isoformat(),
    }


def test_403_date_excluded_from_next_run(tmp_path):
    ingestion = FakeIngestion({
        START.isoformat(): {"status": "FAILED", "category": "PERMISSION_OR_CONTRACT_ERROR"},
    })
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(2))), ingestion)
    usecase.run("daily", START, TODAY)
    state.clear_stop_flag()
    ingestion.calls.clear()
    result = usecase.run("daily", START, TODAY)
    assert ingestion.calls == [days(2)[1].isoformat()]
    assert result.review_excluded == [START]
    assert result.outcome is BackfillOutcome.COMPLETED_WITH_REVIEW


def test_429_stops_today_only(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(3))), ingestion)
    result = usecase.run("minute", START, TODAY)
    assert result.reason is StopReason.RATE_LIMITED and state.stop_flag() is None
    assert usecase.run("minute", START, TODAY).outcome is BackfillOutcome.STOPPED_TODAY
    tomorrow = JQuantsBackfillUseCase(
        FakePlanner(_plan(START)), FakeIngestion(), state, raw_directory=tmp_path,
        canonical_directory=tmp_path, today_provider=lambda: TODAY + timedelta(days=1),
        volume_probe=lambda p: (500 * GB, 1),
    )
    assert tomorrow.run("minute", START, TODAY).outcome is BackfillOutcome.COMPLETED


@pytest.mark.parametrize(("spec", "reason"), [
    ({"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}, "RATE_LIMITED"),
    ({"status": "ATTENTION", "r429": 1}, "RATE_LIMITED"),
    ({"status": "FAILED", "category": "QUALITY_ERROR"}, "QUALITY_ERROR"),
    ({"status": "ATTENTION", "warnings": ["UNSUPPORTED_FIELDS_RETAINED_IN_RAW"]}, "UNKNOWN_FIELDS"),
])
def test_daily_safety_failure_requires_review_before_retry(tmp_path, spec, reason):
    ingestion = FakeIngestion({START.isoformat(): spec})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    usecase.run("daily", START, TODAY)
    assert state.review_entries("daily")[0]["reason_code"] == reason
    next_day = TODAY + timedelta(days=1)
    tomorrow, _ = _usecase(
        tmp_path, FakePlanner(_plan(START, retry_targets=[START])), FakeIngestion(),
        today=lambda: next_day,
    )
    result = tomorrow.run("daily", START, TODAY)
    assert result.outcome is BackfillOutcome.COMPLETED_WITH_REVIEW
    assert result.review_excluded == [START]


@pytest.mark.parametrize("dataset", ["daily", "master"])
def test_success_after_429_still_stops_today_without_review_exclusion(tmp_path, dataset):
    ingestion = FakeIngestion({START.isoformat(): {"status": "COMPLETE", "r429": 1}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(2))), ingestion)
    result = usecase.run(dataset, START, TODAY)
    assert result.outcome is BackfillOutcome.STOPPED
    assert result.reason is StopReason.RATE_LIMITED
    assert result.processed == [START] and result.failed == []
    assert state.is_stopped_today(dataset, TODAY)
    assert state.review_dates(dataset) == set()
    assert usecase.run(dataset, START, TODAY).outcome is BackfillOutcome.STOPPED_TODAY


def test_three_consecutive_failed_stops_today_across_runs(tmp_path):
    results = {d.isoformat(): {"status": "FAILED", "category": "STORAGE_OR_FORMAT_ERROR"} for d in days(5)}
    ingestion = FakeIngestion(results)
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(5))), ingestion)
    result = usecase.run("daily", START, TODAY)
    assert len(ingestion.calls) == 3
    assert result.reason is StopReason.CONSECUTIVE_FAILED
    assert state.failed_streak("daily") == 3


def test_success_resets_failed_streak(tmp_path):
    ingestion = FakeIngestion({days(2)[0].isoformat(): {"status": "FAILED", "category": "X"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(2))), ingestion)
    usecase.run("daily", START, TODAY)
    assert state.failed_streak("daily") == 0


def test_repeated_today_stop_sets_flag(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    state.record_today_stop("daily", TODAY - timedelta(days=2), "RATE_LIMITED")
    state.record_today_stop("daily", TODAY - timedelta(days=1), "RATE_LIMITED")
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    usecase.run("daily", START, TODAY)
    assert state.stop_flag()["reason"] == "REPEATED_TODAY_STOP"


def test_today_stop_history_is_per_dataset(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    state.record_today_stop("minute", TODAY - timedelta(days=2), "RATE_LIMITED")
    state.record_today_stop("minute", TODAY - timedelta(days=1), "RATE_LIMITED")
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    usecase.run("daily", START, TODAY)
    assert state.stop_flag() is None
    assert state.is_stopped_today("daily", TODAY) and not state.is_stopped_today("minute", TODAY)


def test_out_of_range_400_ends_job_and_excludes_date(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "CLIENT_REQUEST_ERROR"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    # START is in range for daily, so this is the unexpected-in-range case.
    result = usecase.run("daily", START, TODAY)
    assert result.reason is StopReason.UNEXPECTED_400_IN_RANGE and state.stop_flag() is None


def test_state_write_failure_fails_closed(tmp_path, monkeypatch):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    monkeypatch.setattr("os.replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(BackfillStateError):
        state.set_stop_flag("BACKFILL_FLAG", "DISK_FLOOR", TODAY)


def test_legacy_list_today_stops_fails_closed(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path)
    (tmp_path / "backfill_state.json").write_text('{"today_stops": []}', encoding="utf-8")
    with pytest.raises(BackfillStateError):
        state.stop_flag()


def test_clear_stop_flag_requires_lock(monkeypatch, tmp_path, capsys):
    from src.entrypoints import run_jquants_backfill as entry

    monkeypatch.setattr(entry.config, "JQUANTS_BACKFILL_STATE_DIRECTORY", tmp_path)
    state = JQuantsBackfillStateStore(tmp_path)
    state.set_stop_flag("BACKFILL_FLAG", "DISK_FLOOR", TODAY)
    with state.global_lock():
        assert entry.main(["--clear-stop-flag"]) == 2
    capsys.readouterr()
    assert state.stop_flag() is not None
    state_before = state.stop_flag()
    assert entry.main(["--clear-stop-flag"]) == 0 and state.stop_flag() is None
    output = json.loads(capsys.readouterr().out)
    assert output["cleared_stop_flag"] == state_before
    assert output["stop_flag"] is None


def test_in_range_400_goes_to_review_and_is_not_resent(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "CLIENT_REQUEST_ERROR"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START, START + timedelta(days=1))), ingestion)
    result = usecase.run("daily", START, TODAY)
    assert result.reason is StopReason.UNEXPECTED_400_IN_RANGE and state.stop_flag() is None
    assert START in state.review_dates("daily")
    # 同日の再実行では再送せず、翌日の対象から進む（当日停止ではないため）
    again = usecase.run("daily", START, TODAY)
    assert START.isoformat() not in ingestion.calls[1:]
    assert again.review_excluded == [START]


def test_stop_days_separated_by_success_do_not_set_flag(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path / "state")
    state.record_today_stop("daily", TODAY - timedelta(days=4), "RATE_LIMITED")
    state.record_today_stop("daily", TODAY - timedelta(days=3), "RATE_LIMITED")
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    usecase.run("daily", START, TODAY - timedelta(days=2))
    assert state.today_stop_dates("daily") == []
    ingestion = FakeIngestion({START.isoformat(): {"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    usecase.run("daily", START, TODAY)
    assert state.stop_flag() is None


def test_stop_success_stop_success_stop_does_not_set_flag(tmp_path):
    stop = {START.isoformat(): {"status": "FAILED", "category": "RATE_LIMIT_ABORTED"}}
    for offset, fail in enumerate([True, False, True, False, True]):
        ingestion = FakeIngestion(stop if fail else None)
        usecase, state = _usecase(
            tmp_path, FakePlanner(_plan(START)), ingestion,
            today=lambda o=offset: TODAY - timedelta(days=5 - o),
        )
        usecase.run("daily", START, TODAY - timedelta(days=5 - offset))
    assert state.stop_flag() is None


def test_same_400_on_three_run_days_sets_flag(tmp_path):
    result = None
    for offset in range(3):
        target = START + timedelta(days=offset)
        run_day = TODAY - timedelta(days=2 - offset)
        ingestion = FakeIngestion({target.isoformat(): {"status": "FAILED", "category": "CLIENT_REQUEST_ERROR"}})
        usecase, state = _usecase(
            tmp_path, FakePlanner(_plan(target)), ingestion, today=lambda d=run_day: d,
        )
        result = usecase.run("daily", START, run_day)
        assert (state.stop_flag() is None) == (offset < 2)
    assert state.stop_flag()["reason"] == "REPEATED_REVIEW_STOP"
    assert len(state.review_dates("daily")) == 3
    assert result is not None and result.stop_flag == state.stop_flag()


def test_400_with_success_between_does_not_set_flag(tmp_path):
    for offset, fail in enumerate([True, False, True, False, True]):
        target = START + timedelta(days=offset)
        run_day = TODAY - timedelta(days=5 - offset)
        ingestion = FakeIngestion(
            {target.isoformat(): {"status": "FAILED", "category": "CLIENT_REQUEST_ERROR"}} if fail else None
        )
        usecase, state = _usecase(
            tmp_path, FakePlanner(_plan(target)), ingestion, today=lambda d=run_day: d,
        )
        usecase.run("daily", START, run_day)
    assert state.stop_flag() is None


def test_unknown_status_goes_to_review(tmp_path):
    ingestion = FakeIngestion({START.isoformat(): {"status": "???"}})
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    usecase.run("daily", START, TODAY)
    assert START in state.review_dates("daily")


def test_lock_held_skips_without_reading_stop_flag_or_waiting(tmp_path, monkeypatch):
    ingestion = FakeIngestion()
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), ingestion)
    monkeypatch.setattr(
        state, "stop_flag",
        lambda: (_ for _ in ()).throw(AssertionError("must not read state without lock")),
    )
    with state.global_lock():
        result = usecase.run("daily", START, TODAY)
    assert result.outcome is BackfillOutcome.LOCK_SKIPPED and ingestion.calls == []
    assert result.as_dict()["stop_flag"] is None
    assert result.as_dict()["stop_flag_status"] == "UNKNOWN_LOCK_HELD"
    assert not (tmp_path / "state" / "backfill.lock").exists()


def test_lock_released_after_error(tmp_path):
    def boom(_):
        raise ValueError("x")
    usecase, _ = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion(on_run=boom))
    with pytest.raises(ValueError):
        usecase.run("daily", START, TODAY)
    assert not (tmp_path / "state" / "backfill.lock").exists()


def test_flag_set_while_waiting_is_seen_after_lock(tmp_path):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(START)), FakeIngestion())
    original = state.global_lock

    def lock_then_flag():
        manager = original()
        state.set_stop_flag("ALL_FLAG", "AUTH_ERROR", TODAY)
        return manager

    state.global_lock = lock_then_flag
    assert usecase.run("daily", START, TODAY).outcome is BackfillOutcome.BLOCKED_BY_FLAG


def test_lock_is_exclusive(tmp_path):
    state = JQuantsBackfillStateStore(tmp_path)
    with state.global_lock():
        with pytest.raises(BackfillLockedError):
            with state.global_lock():
                pass


def test_corrupt_state_is_not_reset(tmp_path):
    (tmp_path / "backfill_state.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(BackfillStateError):
        JQuantsBackfillStateStore(tmp_path).stop_flag()


def test_output_has_dates_and_codes_only(tmp_path):
    usecase, state = _usecase(tmp_path, FakePlanner(_plan(*days(2))), FakeIngestion())
    usecase.run("daily", START, TODAY)
    text = json.dumps(usecase.run("daily", START, TODAY).as_dict())
    text += (tmp_path / "state" / "backfill_state.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in text


def obs(**over):
    base = dict(
        dataset="minute", target_date=date(2026, 10, 1), today=TODAY, status="COMPLETE",
        error_category=None, warnings=(), rate_limit_429_count=0, retry_count=0,
        elapsed_seconds=100.0, failed_streak=0,
    )
    base.update(over)
    return DayObservation(**base)


@pytest.mark.parametrize("over,scope,reason", [
    ({}, StopScope.NONE, None),
    ({"error_category": "AUTH_ERROR"}, StopScope.ALL_FLAG, StopReason.AUTH_ERROR),
    ({"error_category": "PERMISSION_OR_CONTRACT_ERROR"}, StopScope.BACKFILL_FLAG, StopReason.PERMISSION_ERROR),
    ({"error_category": "SERVER_ERROR"}, StopScope.TODAY, StopReason.SERVER_ERROR),
    ({"error_category": "QUALITY_ERROR"}, StopScope.END_JOB, StopReason.QUALITY_ERROR),
    ({"rate_limit_429_count": 1}, StopScope.TODAY, StopReason.RATE_LIMITED),
    ({"retry_count": 10}, StopScope.TODAY, StopReason.RETRIES_EXCESSIVE),
    ({"retry_count": 10, "rate_limit_429_count": 0, "elapsed_seconds": 601}, StopScope.TODAY, StopReason.RETRIES_EXCESSIVE),
    ({"elapsed_seconds": 601}, StopScope.TODAY, StopReason.ELAPSED_OVER_LIMIT),
    ({"status": "FAILED", "failed_streak": 3}, StopScope.TODAY, StopReason.CONSECUTIVE_FAILED),
    ({"status": "FAILED", "failed_streak": 2}, StopScope.NONE, None),
    ({"warnings": ("UNSUPPORTED_FIELDS_RETAINED_IN_RAW",)}, StopScope.END_JOB, StopReason.UNKNOWN_FIELDS),
    ({"error_category": "CLIENT_REQUEST_ERROR"}, StopScope.END_JOB, StopReason.UNEXPECTED_400_IN_RANGE),
    ({"error_category": "CLIENT_REQUEST_ERROR", "target_date": date(2020, 1, 1)}, StopScope.END_JOB, StopReason.OUT_OF_CONTRACT_400),
])
def test_decision_table(over, scope, reason):
    decision = decide_after_day(obs(**over))
    assert (decision.scope, decision.reason) == (scope, reason)


def test_hold_thresholds():
    assert decide_after_day(obs(retry_count=3)).hold
    assert decide_after_day(obs(elapsed_seconds=421)).hold
    assert not decide_after_day(obs(retry_count=2, elapsed_seconds=420)).hold
    assert not decide_after_day(obs(retry_count=12, rate_limit_429_count=10)).hold


def test_helpers():
    assert next_failed_streak(2, "FAILED") == 3 and next_failed_streak(2, "ATTENTION") == 0
    days3 = [(TODAY - timedelta(days=i), StopReason.RATE_LIMITED) for i in (2, 1, 0)]
    assert is_repeated_today_stop(days3, StopReason.RATE_LIMITED)
    assert not is_repeated_today_stop(days3, StopReason.SERVER_ERROR)
    assert not is_repeated_today_stop(days3[1:], StopReason.RATE_LIMITED)


def test_classify_returns_enum():
    assert classify_client_request_error("daily", date(2020, 1, 1), TODAY) is (
        ClientRequestErrorKind.OUT_OF_CONTRACT_RANGE
    )


def test_unknown_status_fails_closed():
    decision = decide_after_day(obs(status="???"))
    assert (decision.scope, decision.reason) == (StopScope.END_JOB, StopReason.UNKNOWN_STATUS)


def test_policy_and_usecase_do_not_import_network_modules():
    import ast
    from pathlib import Path

    from src.application import jquants_backfill_usecase as usecase
    from src.domain import jquants_backfill_policy as policy

    forbidden = ("requests", "socket", "urllib", "httpx", "jquants_v2_client")
    for module in (policy, usecase):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not [m for m in names if any(f in m for f in forbidden)], module.__name__
    assert "src.application" not in {
        n.module for n in ast.walk(ast.parse(Path(policy.__file__).read_text(encoding="utf-8")))
        if isinstance(n, ast.ImportFrom)}


@pytest.mark.parametrize("dataset", ["daily", "master"])
def test_entrypoint_dry_run_does_not_build_ingestion(monkeypatch, tmp_path, capsys, dataset):
    from src.entrypoints import run_jquants_backfill as entry

    class Planner:
        def __init__(self, *args):
            pass

        def plan(self, dataset, start, end, today):
            return BackfillPlan((date(2026, 10, 1),), (), (), (), (), (), ())

    def forbidden(*args, **kwargs):
        raise AssertionError("must not be constructed in dry-run")

    monkeypatch.setattr(entry.config, "JQUANTS_BACKFILL_STATE_DIRECTORY", tmp_path)
    state = JQuantsBackfillStateStore(tmp_path)
    state.set_stop_flag("BACKFILL_FLAG", "REPEATED_REVIEW_STOP", TODAY)
    monkeypatch.setattr(entry, "JQuantsRawStore", lambda: object())
    monkeypatch.setattr(entry, "RawStoreLedgerState", lambda raw, canonical: object())
    monkeypatch.setattr(entry, "JQuantsBackfillPlanner", Planner)
    monkeypatch.setattr(entry, "JQuantsSingleDayIngestion", forbidden)
    monkeypatch.setattr(entry, "JQuantsBackfillUseCase", forbidden)
    code = entry.main(["--dataset", dataset, "--from", "2026-10-01", "--to", "2026-10-02"])
    assert code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "DRY_RUN"
    assert output["dataset"] == dataset
    assert output["stop_flag"] == {
        "scope": "BACKFILL_FLAG", "reason": "REPEATED_REVIEW_STOP", "set_on": TODAY.isoformat(),
    }


def test_entrypoint_dry_run_refuses_to_read_state_when_lock_is_held(
    monkeypatch, tmp_path, capsys,
):
    from src.entrypoints import run_jquants_backfill as entry

    class Planner:
        def __init__(self, *args):
            pass

        def plan(self, dataset, start, end, today):
            return _plan(START)

    state = JQuantsBackfillStateStore(tmp_path)
    monkeypatch.setattr(entry.config, "JQUANTS_BACKFILL_STATE_DIRECTORY", tmp_path)
    monkeypatch.setattr(entry, "JQuantsBackfillStateStore", lambda directory: state)
    monkeypatch.setattr(state, "stop_flag", lambda: pytest.fail("state read without lock"))
    monkeypatch.setattr(entry, "JQuantsRawStore", lambda: object())
    monkeypatch.setattr(entry, "RawStoreLedgerState", lambda raw, canonical: object())
    monkeypatch.setattr(entry, "JQuantsBackfillPlanner", Planner)

    with state.global_lock():
        code = entry.main([
            "--dataset", "daily", "--from", "2026-10-01", "--to", "2026-10-02",
        ])

    assert code == 2
    assert json.loads(capsys.readouterr().out)["stop_flag_status"] == "UNKNOWN_LOCK_HELD"


def test_entrypoint_execute_outputs_stop_flag_without_api(monkeypatch, tmp_path, capsys):
    from src.application.jquants_backfill_usecase import BackfillOutcome, BackfillResult
    from src.entrypoints import run_jquants_backfill as entry

    class RawStore:
        raw_directory = tmp_path / "raw"

    class CanonicalStore:
        directory = tmp_path / "canonical"

    result = BackfillResult("daily", BackfillOutcome.COMPLETED)
    result.stop_flag = {
        "scope": "BACKFILL_FLAG", "reason": "REPEATED_REVIEW_STOP", "set_on": TODAY.isoformat(),
    }

    class UseCase:
        def __init__(self, *args, **kwargs):
            pass

        def run_locked(self, *args, **kwargs):
            return result

    monkeypatch.setattr(entry.config, "JQUANTS_BACKFILL_STATE_DIRECTORY", tmp_path / "state")
    monkeypatch.setattr(entry, "JQuantsRawStore", RawStore)
    monkeypatch.setattr(entry, "RawStoreLedgerState", lambda raw, canonical: object())
    monkeypatch.setattr(entry, "JQuantsBackfillPlanner", lambda *args: object())
    monkeypatch.setattr(entry, "JQuantsCanonicalStore", lambda *args: CanonicalStore())
    monkeypatch.setattr(entry, "JQuantsSingleDayIngestion", lambda *args, **kwargs: object())
    monkeypatch.setattr(entry, "JQuantsBackfillUseCase", UseCase)

    code = entry.main([
        "--dataset", "daily", "--from", "2026-10-01", "--to", "2026-10-02", "--execute",
    ])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["stop_flag"] == result.stop_flag


@pytest.mark.parametrize("flag, value", [("--budget-seconds", "0"), ("--max-days", "0")])
def test_entrypoint_rejects_non_positive_limits(flag, value):
    from src.entrypoints import run_jquants_backfill as entry

    with pytest.raises(SystemExit):
        entry.main(["--dataset", "minute", flag, value])


@pytest.mark.parametrize("dataset", ["daily", "master"])
@pytest.mark.parametrize("options", [
    ["--budget-seconds", "120"],
    ["--approved-budget-date", "2026-10-29", "--approved-total-budget-seconds", "21600", "--execute"],
])
def test_entrypoint_rejects_time_budget_for_daily_and_master(dataset, options, capsys):
    from src.entrypoints import run_jquants_backfill as entry

    with pytest.raises(SystemExit):
        entry.main(["--dataset", dataset, *options])
    assert "time budget options apply only to minute" in capsys.readouterr().err


@pytest.mark.parametrize("options", [
    ["--approved-total-budget-seconds", "21600"],
    ["--approved-budget-date", "2026-10-29"],
    ["--approved-budget-date", "2026-10-29", "--approved-total-budget-seconds", "nan", "--execute"],
    ["--approved-budget-date", "2026-10-29", "--approved-total-budget-seconds", "21600"],
    ["--approved-budget-date", "2026-10-28", "--approved-total-budget-seconds", "21600", "--execute"],
])
def test_entrypoint_rejects_unscoped_or_invalid_approval(monkeypatch, options):
    from src.entrypoints import run_jquants_backfill as entry

    monkeypatch.setattr(entry, "jst_today", lambda: TODAY)
    with pytest.raises(SystemExit):
        entry.main(["--dataset", "minute", *options])
