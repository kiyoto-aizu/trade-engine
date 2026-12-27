"""Synthetic-only F2 replay; real-data research compatibility is not implemented."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.application.swing.backtest_usecase import ReplayDay, SwingBacktestUseCase
from src.application.swing.paper_session_models import PaperPhaseInput, PaperRiskLimits
from src.domain.swing.models import (
    DailyBar, ListedPeriod, MasterRow, Phase, SignalInput, SignalMode,
)
from src.domain.swing.signal_rules import decide_candidates
from src.domain.swing.tick_size import TickGroup


class WeekdayCalendar:
    def business_days(self, start: date, end: date) -> frozenset[date]:
        return frozenset(
            day for offset in range((end - start).days + 1)
            if (day := start + timedelta(days=offset)).weekday() < 5
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="F2合成バックテスト（外部API接続なし）")
    parser.add_argument("--synthetic", action="store_true", help="合成入力で検証する")
    parser.add_argument("--real-research", action="store_true", help="未実装のため実行不可")
    parser.add_argument("--canonical-root", type=Path, help="実データ読取は未実装")
    parser.add_argument("--days", type=int, default=504)
    parser.add_argument("--symbols", type=int, default=20)
    parser.add_argument("--initial-cash", type=Decimal, default=Decimal("300000"))
    parser.add_argument("--fee-rate", type=Decimal, default=Decimal("0.00105"))
    parser.add_argument("--max-positions", type=int, default=3)
    parser.add_argument("--allow-d1-take-profit", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--allow-d10-morning-take-profit", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--output", type=Path)
    return parser


def run_synthetic(
    *, days_count: int, symbol_count: int, initial_cash: Decimal, fee_rate: Decimal,
    max_positions: int, allow_d1_take_profit: bool, allow_d10_morning_take_profit: bool,
) -> tuple[dict[str, object], float]:
    if days_count < 130 or symbol_count < 1 or max_positions < 1:
        raise ValueError("invalid synthetic period, symbols or positions")
    if not initial_cash.is_finite() or initial_cash <= 0:
        raise ValueError("invalid initial cash")
    if not fee_rate.is_finite() or fee_rate < 0:
        raise ValueError("invalid fee rate")

    calendar = WeekdayCalendar()
    start = date(2030, 1, 7)
    days: list[date] = []
    current = start
    while len(days) <= days_count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    business_days = tuple(days)
    symbols = tuple(f"S{number:03d}0" for number in range(1, symbol_count + 1))
    groups = {symbol: TickGroup.STANDARD for symbol in symbols}
    bounds = {symbol: (Decimal("80"), Decimal("130")) for symbol in symbols}
    replay = []
    signal_day = business_days[119]
    signal_start = 0
    signal_history: dict[str, tuple[DailyBar, ...]] = {}
    for symbol in symbols:
        history = []
        for history_day in business_days[signal_start:120]:
            close = Decimal("80") if history_day == signal_day else Decimal("100")
            history.append(DailyBar(
                code=symbol, date=history_day, open=close, high=close,
                low=close, close=close, turnover_value=Decimal("100000000"),
                adj_factor=Decimal("1"), adj_open=close, adj_high=close,
                adj_low=close, adj_close=close,
            ))
        signal_history[symbol] = tuple(history)
    signal_input = SignalInput(
        mode=SignalMode.PRODUCTION,
        signal_date=signal_day,
        business_days=tuple(business_days[:120]),
        bars_by_code=signal_history,
        master_rows=tuple(
            MasterRow(symbol, signal_day, "TOPIX Small 1", "0111", "011")
            for symbol in symbols
        ),
        listed_periods=tuple(
            ListedPeriod(symbol[:4], business_days[0], None)
            for symbol in symbols
        ),
    )
    signal_decision = decide_candidates(signal_input)
    for day in business_days[:days_count]:
        close = Decimal("80") if day == signal_day else (
            Decimal("85") if business_days.index(day) > 119 else Decimal("100")
        )
        open_price = Decimal("80") if day >= signal_day else Decimal("100")
        high = Decimal("85") if day > signal_day else close
        bars = {
            symbol: DailyBar(
                code=symbol, date=day, open=open_price, high=high,
                low=open_price, close=close, turnover_value=Decimal("100000000"),
                adj_factor=Decimal("1"), adj_open=open_price, adj_high=high,
                adj_low=close, adj_close=close,
            )
            for symbol in symbols
        }
        replay.append(ReplayDay(
            day, bars, groups, bounds,
            day == signal_day,
            signal_input if day == signal_day else None,
        ))

    def market_input(phase: Phase, day: date) -> PaperPhaseInput:
        next_signal_day = business_days[120] if len(business_days) > 120 else signal_day
        supplied_signal = signal_decision if (
            (phase is Phase.EVENING and day == signal_day)
            or (phase is Phase.PRE_OPEN and day == next_signal_day)
        ) else None
        replay_item = replay[business_days.index(day)]
        mark_prices = {}
        for symbol in symbols:
            bar = replay_item.bars[symbol]
            day_index = business_days.index(day)
            selected = (
                replay[day_index - 1].bars[symbol].close
                if day_index > 0 and phase in {Phase.PRE_OPEN, Phase.AFTER_OPEN, Phase.PRE_CLOSE}
                else bar.close
            )
            mark_prices[symbol] = selected if selected is not None else Decimal("80")
        return PaperPhaseInput(
            business_days, groups, bounds,
            mark_prices,
            supplied_signal,
            datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
        )

    limits = PaperRiskLimits(
        max_positions=max_positions, max_new_entries=max_positions,
        max_order_amount=min(initial_cash, Decimal("200000")),
        max_symbol_sends=4, max_total_sends=20,
    )
    started = perf_counter()
    result = SwingBacktestUseCase().execute(
        days=replay, business_days=business_days, calendar=calendar,
        market_input=market_input, initial_cash=initial_cash, limits=limits, fee_rate=fee_rate,
        allow_d1_take_profit=allow_d1_take_profit,
        allow_d10_morning_take_profit=allow_d10_morning_take_profit,
    )
    elapsed = perf_counter() - started
    return {
        "mode": "synthetic",
        "accepted_as_performance_result": False,
        "period_complete": False,
        "days": len(replay),
        "symbols": len(symbols),
        "trade_count": len(result.trades),
        "open_trade_count": result.open_trade_count,
        "win_rate": None if result.win_rate is None else str(result.win_rate),
        "total_return": str(result.total_return),
        "max_drawdown": str(result.max_drawdown),
        "elapsed_seconds": round(elapsed, 6),
    }, elapsed


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.real_research or args.canonical_root is not None:
        parser.error("real-data research backtests are not implemented")
    if not args.synthetic:
        parser.error("this entrypoint requires --synthetic")
    try:
        summary, _ = run_synthetic(
            days_count=args.days, symbol_count=args.symbols, initial_cash=args.initial_cash,
            fee_rate=args.fee_rate, max_positions=args.max_positions,
            allow_d1_take_profit=args.allow_d1_take_profit,
            allow_d10_morning_take_profit=args.allow_d10_morning_take_profit,
        )
    except ValueError as error:
        parser.error(str(error))
    rendered = json.dumps(summary, ensure_ascii=False, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
