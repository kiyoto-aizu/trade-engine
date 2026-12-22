"""F2 notification inputs and formatting; only aggregate, allow-listed data is accepted."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from math import isfinite

from src.domain.swing.models import F2_PARAMS_V1, ReasonCode


class Mode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class StopStage(StrEnum):
    NORMAL = "NORMAL"
    HALT_NEW_ENTRIES = "HALT_NEW_ENTRIES"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    FREEZE = "FREEZE"


class DataStatus(StrEnum):
    OK = "OK"
    NO_TRADE = "NO_TRADE"
    ERROR = "ERROR"


class FillKind(StrEnum):
    BUY = "BUY"
    TAKE_PROFIT = "TAKE_PROFIT"
    D10_EXIT = "D10_EXIT"


class HumanAction(StrEnum):
    RELEASE = "RELEASE"
    CLEAR_HALT = "CLEAR_HALT"
    EMERGENCY_STOP = "EMERGENCY_STOP"


class CriticalReason(StrEnum):
    HALT_NEW_ENTRIES = "HALT_NEW_ENTRIES"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    FREEZE = "FREEZE"
    MANUAL_REQUIRED = "MANUAL_REQUIRED"
    EXIT_OVERDUE = "EXIT_OVERDUE"
    DATA_NOT_READY = "DATA_NOT_READY"
    DATA_MASTER_MISSING = "DATA_MASTER_MISSING"
    BREADTH_DENOMINATOR_ZERO = "BREADTH_DENOMINATOR_ZERO"
    DATA_ADJ_FACTOR_MISSING = "DATA_ADJ_FACTOR_MISSING"
    STALE_EVALUATION_DATE = "STALE_EVALUATION_DATE"
    MISSED_PHASE = "MISSED_PHASE"
    LOCK_SKIPPED = "LOCK_SKIPPED"
    SAVE_FAILED = "SAVE_FAILED"
    ACCOUNT_MISMATCH = "ACCOUNT_MISMATCH"
    ORDER_REJECTED = "ORDER_REJECTED"


def _count(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("counts must be non-negative integers")


def _context(mode: Mode, stop: StopStage) -> str:
    if not isinstance(mode, Mode) or not isinstance(stop, StopStage):
        raise ValueError("invalid mode or stop stage")
    return f"mode={'LIVE' if mode is Mode.LIVE else mode.value} 停止={stop.value}"


def _reasons(values: tuple[tuple[ReasonCode, int], ...]) -> str:
    if not isinstance(values, tuple):
        raise ValueError("reasons must be a tuple")
    for reason, count in values:
        if not isinstance(reason, ReasonCode):
            raise ValueError("invalid reason code")
        _count(count)
    if len({reason for reason, _ in values}) != len(values):
        raise ValueError("duplicate reason code")
    return " / ".join(f"{reason.value} {count}件" for reason, count in values) or "なし"


@dataclass(frozen=True)
class DailySummary:
    day: date
    mode: Mode
    stop: StopStage
    slots_used: int
    slots_total: int
    holding_days: tuple[int, ...]
    candidates: int
    planned_orders: int
    breadth_percent: float | None
    skipped: tuple[tuple[ReasonCode, int], ...]
    take_profit_exits: int
    d10_exits: int
    data_status: DataStatus
    evaluation_date: date | None


@dataclass(frozen=True)
class WeeklySummary:
    day: date
    mode: Mode
    stop: StopStage
    completed: int
    wins: int
    losses: int
    average_holding_days: float | None
    skipped: tuple[tuple[ReasonCode, int], ...]
    stop_changes: int


def format_daily(summary: DailySummary, failed_notifications: int) -> str:
    if not isinstance(summary.day, date) or not isinstance(summary.data_status, DataStatus):
        raise ValueError("invalid day or data status")
    for value in (summary.slots_used, summary.slots_total, summary.candidates,
                  summary.planned_orders, summary.take_profit_exits, summary.d10_exits,
                  failed_notifications):
        _count(value)
    if summary.slots_used > summary.slots_total:
        raise ValueError("used slots exceed total")
    if not isinstance(summary.holding_days, tuple):
        raise ValueError("holding days must be a tuple")
    for day in summary.holding_days:
        if type(day) is not int or not 1 <= day <= F2_PARAMS_V1.max_holding_days:
            raise ValueError("invalid holding day")
    if len(summary.holding_days) > summary.slots_used:
        raise ValueError("holdings exceed used slots")
    if summary.breadth_percent is not None and (
        isinstance(summary.breadth_percent, bool)
        or not isinstance(summary.breadth_percent, (int, float))
        or not isfinite(summary.breadth_percent)
        or not 0 <= summary.breadth_percent <= 100
    ):
        raise ValueError("invalid breadth")
    if summary.evaluation_date is not None and not isinstance(summary.evaluation_date, date):
        raise ValueError("invalid evaluation date")
    breadth = "不明" if summary.breadth_percent is None else f"{summary.breadth_percent:g}%"
    days = "・".join(f"D{day}" for day in summary.holding_days) or "なし"
    evaluation = summary.evaluation_date.isoformat() if summary.evaluation_date else "不明"
    return (
        f"[F2 日次] {summary.day.isoformat()} EVENING完了 {_context(summary.mode, summary.stop)}\n"
        f"枠 {summary.slots_used}/{summary.slots_total}（{days}、空き{summary.slots_total - summary.slots_used}）"
        f" / 候補{summary.candidates}件・発注計画{summary.planned_orders}件 / 市場全体の比率{breadth}\n"
        f"見送り: {_reasons(summary.skipped)} / 今日の決済: 利確{summary.take_profit_exits}件・D10 {summary.d10_exits}件\n"
        f"日足取込: {summary.data_status.value}（評価日{evaluation}）"
        f" / 通知失敗: NOTIFICATION_SEND_FAILED {failed_notifications}件"
    )


def format_fill(kind: FillKind, partial: bool, mode: Mode, stop: StopStage,
                slots_used: int, slots_total: int) -> str:
    if not isinstance(kind, FillKind) or type(partial) is not bool:
        raise ValueError("invalid fill")
    _count(slots_used)
    _count(slots_total)
    if slots_used > slots_total:
        raise ValueError("used slots exceed total")
    label = {FillKind.BUY: "買い", FillKind.TAKE_PROFIT: "利確", FillKind.D10_EXIT: "D10決済"}[kind]
    return f"[F2 約定] {label}{'部分約定' if partial else '約定'}1件（枠{slots_used}/{slots_total}）{_context(mode, stop)}"


def format_human_action(action: HumanAction, mode: Mode, stop: StopStage) -> str:
    if not isinstance(action, HumanAction):
        raise ValueError("invalid human action")
    return f"[F2 操作] {action.value} {_context(mode, stop)}"


def format_critical(reason: CriticalReason, mode: Mode, stop: StopStage,
                    slot: int | None = None) -> str:
    if not isinstance(reason, CriticalReason):
        raise ValueError("invalid critical reason")
    if slot is not None:
        _count(slot)
        if slot > F2_PARAMS_V1.max_slots:
            raise ValueError("invalid slot")
    guidance = " kabu STATIONで未約定の買付を確認してください。" if mode is Mode.LIVE and stop in {
        StopStage.EMERGENCY_STOP, StopStage.FREEZE
    } else ""
    slot_text = f" 枠{slot}" if slot is not None else ""
    return f"[F2 異常]{slot_text} {reason.value} が発生しました。確認が必要です。{guidance} {_context(mode, stop)}"


def format_weekly(summary: WeeklySummary) -> str:
    if not isinstance(summary.day, date) or summary.day.weekday() != 5:
        raise ValueError("weekly summary must be for Saturday")
    for value in (summary.completed, summary.wins, summary.losses, summary.stop_changes):
        _count(value)
    if summary.wins + summary.losses > summary.completed:
        raise ValueError("outcomes exceed completed")
    average = summary.average_holding_days
    if average is not None and (
        isinstance(average, bool) or not isinstance(average, (int, float))
        or not isfinite(average) or not 0 <= average <= 366
    ):
        raise ValueError("invalid holding average")
    avg_text = "不明" if average is None else f"{average:g}日"
    return (
        f"[F2 週次] {summary.day.isoformat()} 完了{summary.completed}件"
        f"（勝ち{summary.wins}・負け{summary.losses}）平均保有{avg_text}"
        f" / 見送り: {_reasons(summary.skipped)}\n"
        f"停止段階の変化: {summary.stop_changes}件 / {_context(summary.mode, summary.stop)}"
    )
