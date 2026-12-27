"""Replay F2 sessions without network or persistent state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, timedelta, timezone
from decimal import Decimal, DecimalException, localcontext
from fractions import Fraction
from itertools import count
from enum import StrEnum
from pathlib import Path

from src.application.swing.calendar_validation import BusinessCalendarPort, validate_business_days
from src.application.swing.composition import PaperRuntimeSnapshot, compose_replay
from src.application.swing.paper_session_models import PaperPhaseInput, PaperRiskLimits, PaperSessionState
from src.application.swing.paper_session_ports import PaperAccountView, PaperPhaseInputProvider
from src.application.swing.simulated_day import simulate_day
from src.application.swing.steps.paper_planning import target_day
from src.domain.swing.journal_replay import IntentDetails, IntentSnapshot
from src.domain.swing.backtest_comparison import BacktestTrade, ExitReason
from src.domain.swing.corporate_action import adjust_position
from src.domain.swing.exit_plan import holding_day
from src.domain.swing.models import (
    DailyBar, EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1, ListedPeriod, Phase, PositionValuation, ReasonCode, SignalInput,
    SignalMode,
)
from src.domain.swing.order_models import Fill, OrderStatus, OrderType, PaperStage, Side
from src.domain.swing.paper_account_events import PaperLedger
from src.domain.swing.price_adjustment import validate_research_adjustment_consistency
from src.domain.swing.research_entry import ResearchEntryCandidate, simulate_research_entry_queue
from src.domain.swing.research_fill import simulate_research_exit
from src.domain.swing.safety import TradingMode
from src.domain.swing.sizing import calculate_equity
from src.domain.swing.signal_rules import ResearchSignalAccumulator, decide_candidates
from src.domain.swing.tick_size import TickGroup, is_on_tick
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, PaperPosition
from src.infrastructure.market_data.research_history_reader import (
    read_research_daily_evidence, read_research_universe, validate_research_history,
)
from src.infrastructure.market_data.research_master_reader import ResearchMasterFile, ResearchMasterTimeline


@dataclass(frozen=True)
class ReplayDay:
    day: date
    bars: Mapping[str, DailyBar]
    tick_groups: Mapping[str, TickGroup]
    price_limits: Mapping[str, tuple[Decimal, Decimal]]
    evaluate_signal: bool
    signal_input: SignalInput | None


@dataclass(frozen=True)
class DailyEquity:
    day: date
    equity: Decimal


@dataclass(frozen=True)
class CompletedTrade:
    symbol: str
    entry_date: date
    entry_price: Decimal
    exit_date: date
    exit_price: Decimal | None
    exit_reason: ExitReason
    return_rate: Fraction
    assumption_dependent: bool
    factor_approximated: bool

    def comparable(self) -> BacktestTrade:
        return BacktestTrade(
            self.symbol, self.entry_date, self.entry_price, self.exit_date, self.exit_reason, self.return_rate,
        )


@dataclass(frozen=True)
class SwingBacktestResult:
    daily_equity: tuple[DailyEquity, ...]
    final_state: PaperRuntimeSnapshot
    trades: tuple[CompletedTrade, ...]
    open_trade_count: int
    total_return: Fraction
    max_drawdown: Fraction
    period_complete: bool = True
    research_signal_source_sha256: str | None = None
    research_signal_source_start: date | None = None
    research_signal_source_end: date | None = None
    research_unmatchable_symbol_count: int | None = None
    research_replay_bars_source_end: date | None = None
    research_master_sources: tuple[tuple[str, str], ...] | None = None
    research_master_last_source_day: date | None = None

    @property
    def win_rate(self) -> Fraction | None:
        if not self.trades:
            return None
        return Fraction(sum(trade.return_rate > 0 for trade in self.trades), len(self.trades))


@dataclass(frozen=True)
class FillSensitivity:
    baseline: SwingBacktestResult
    no_d1_take_profit: SwingBacktestResult
    no_d10_morning_take_profit: SwingBacktestResult
    alternative: SwingBacktestResult


class BacktestFactor(StrEnum):
    POPULATION = "population"
    ADJUSTMENT = "adjustment"
    MASTER_TIMING = "master_timing"
    ORDER_TYPE_AND_QUANTITY = "order_type_and_quantity"
    TICK_ROUNDING = "tick_rounding"
    RESEARCH_ENTRY_QUEUE = "research_entry_queue"
    D1_TAKE_PROFIT = "d1_take_profit"
    D10_MORNING_TAKE_PROFIT = "d10_morning_take_profit"


@dataclass(frozen=True)
class FactorSwitch:
    factor: BacktestFactor
    baseline: SwingBacktestResult
    variant: SwingBacktestResult


@dataclass(frozen=True)
class FactorDecomposition:
    baseline: SwingBacktestResult
    switches: tuple[FactorSwitch, ...]


def decompose_swing_backtest(
    baseline: SwingBacktestResult,
    variants: Mapping[BacktestFactor, SwingBacktestResult],
) -> FactorDecomposition:
    """Keep each one-factor switch explicitly separate; never claim the sum of factors is an answer."""
    if not isinstance(baseline, SwingBacktestResult):
        raise ValueError("invalid baseline backtest result")
    if not isinstance(variants, Mapping):
        raise ValueError("invalid factor variants")
    switches = []
    for factor, variant in variants.items():
        if not isinstance(factor, BacktestFactor):
            raise ValueError("invalid backtest factor")
        if not isinstance(variant, SwingBacktestResult):
            raise ValueError("invalid factor variant result")
        switches.append(FactorSwitch(factor, baseline, variant))
    return FactorDecomposition(baseline, tuple(switches))


def _completed_trades(state: PaperBrokerState) -> tuple[CompletedTrade, ...]:
    buys = {
        order.intent.intent_id: order for order in state.orders
        if order.intent.side is Side.BUY and order.status is OrderStatus.FILLED
    }
    results = []
    for trade in state.trades:
        if trade.closed_on is None:
            continue
        buy = buys.get(trade.trade_id)
        sells = [
            order for order in state.orders if order.intent.side is Side.SELL
            and order.status is OrderStatus.FILLED and order.intent.symbol == trade.symbol
            and order.fill_day == trade.closed_on
        ]
        if buy is None or buy.fill_price is None or buy.fill_day != trade.entry_day:
            raise ValueError("backtest trade cannot be described uniquely")
        if not sells and (trade.symbol, trade.closed_on) in state.processed_actions:
            reason = ExitReason.CORPORATE_ACTION_CASH
            exit_price = None
        elif (
            len(sells) == 1 and sells[0].fill_price is not None
            and sells[0].fill_stage in {PaperStage.OPEN, PaperStage.INTRADAY, PaperStage.CLOSE}
        ):
            reason = {
                PaperStage.OPEN: ExitReason.OPEN_TAKE_PROFIT,
                PaperStage.INTRADAY: ExitReason.INTRADAY_TAKE_PROFIT,
                PaperStage.CLOSE: ExitReason.TIME_EXIT,
            }[sells[0].fill_stage]
            exit_price = sells[0].fill_price
        else:
            raise ValueError("backtest trade cannot be described uniquely")
        results.append(CompletedTrade(
            trade.symbol, trade.entry_day, buy.fill_price, trade.closed_on, exit_price,
            reason, Fraction(trade.proceeds) / Fraction(trade.entry_cost) - 1,
            trade.assumption_dependent, trade.factor_approximated,
        ))
    return tuple(results)


def calculate_research_exit_quantity(original_quantity: int, history: Sequence[DailyBar]) -> Fraction:
    """Apply valid corporate-action factors without requiring a close on halt days."""
    if type(original_quantity) is not int or original_quantity <= 0:
        raise ValueError("invalid research exit quantity")
    expected_quantity = Fraction(original_quantity)
    for item in history[1:]:
        if item.adj_factor is not None:
            if not isinstance(item.adj_factor, Decimal) or not item.adj_factor.is_finite() or item.adj_factor <= 0:
                raise ValueError("research exit lacks a valid adjustment factor")
            expected_quantity /= Fraction(item.adj_factor)
        elif item.close is not None:
            raise ValueError("research exit lacks an adjustment factor")
    return expected_quantity


class SwingBacktestUseCase:
    """Run the shared paper session and daily fill path in memory."""

    def execute_fill_sensitivity(
        self, *, days: Sequence[ReplayDay], business_days: Sequence[date],
        calendar: BusinessCalendarPort, market_input: PaperPhaseInputProvider,
        initial_cash: Decimal, limits: PaperRiskLimits, fee_rate: Decimal,
        research_entry_queue: bool = False,
        research_exit_fill: bool = False,
        research_signal: bool = False,
        research_source_path: Path | None = None,
        research_source_sha256: str | None = None,
        research_incremental: bool = False,
        research_master_sources: Sequence[ResearchMasterFile] | None = None,
    ) -> FillSensitivity:
        """Re-run the entire account for each assumption; alternative is not a lower bound."""
        replay = deepcopy(tuple(days))
        market_days = tuple(business_days)
        validate_business_days(market_days, calendar)
        actual_days = calendar.business_days(market_days[0], market_days[-1])

        class FrozenCalendar:
            def business_days(self, start: date, end: date) -> frozenset[date]:
                return frozenset(day for day in actual_days if start <= day <= end)

        snapshots = {}
        for index, item in enumerate(replay):
            phases = (Phase.PRE_OPEN, Phase.AFTER_OPEN, Phase.PRE_CLOSE, Phase.AFTER_CLOSE)
            if index < len(replay) - 1:
                phases += (Phase.EVENING,)
            for phase in phases:
                snapshots[(phase, item.day)] = deepcopy(market_input(phase, item.day))

        inputs = dict(
            days=replay, business_days=market_days, calendar=FrozenCalendar(),
            market_input=lambda phase, day: snapshots[(phase, day)],
            initial_cash=initial_cash, limits=limits, fee_rate=fee_rate,
            research_entry_queue=research_entry_queue,
            research_exit_fill=research_exit_fill,
            research_signal=research_signal,
            research_source_path=research_source_path,
            research_source_sha256=research_source_sha256,
            research_incremental=research_incremental,
            research_master_sources=research_master_sources,
        )
        return FillSensitivity(
            self.execute(**inputs),
            self.execute(**inputs, allow_d1_take_profit=False),
            self.execute(**inputs, allow_d10_morning_take_profit=False),
            self.execute(**inputs, allow_d1_take_profit=False, allow_d10_morning_take_profit=False),
        )

    def execute(
        self, *, days: Sequence[ReplayDay], business_days: Sequence[date],
        calendar: BusinessCalendarPort, market_input: PaperPhaseInputProvider,
        initial_cash: Decimal, limits: PaperRiskLimits, fee_rate: Decimal,
        allow_d1_take_profit: bool = True, allow_d10_morning_take_profit: bool = True,
        research_entry_queue: bool = False,
        research_exit_fill: bool = False,
        research_signal: bool = False,
        research_source_path: Path | None = None,
        research_source_sha256: str | None = None,
        research_incremental: bool = False,
        research_master_sources: Sequence[ResearchMasterFile] | None = None,
    ) -> SwingBacktestResult:
        replay = deepcopy(tuple(days))
        calendar_days = tuple(business_days)
        if not replay or not isinstance(initial_cash, Decimal) or not initial_cash.is_finite() or initial_cash <= 0:
            raise ValueError("invalid backtest period or initial cash")
        if not isinstance(allow_d1_take_profit, bool) or not isinstance(allow_d10_morning_take_profit, bool):
            raise ValueError("invalid backtest sensitivity settings")
        if type(research_entry_queue) is not bool:
            raise ValueError("invalid research entry queue setting")
        if type(research_exit_fill) is not bool or (research_exit_fill and not research_entry_queue):
            raise ValueError("invalid research exit fill setting")
        if type(research_signal) is not bool or (
            research_signal and not (research_entry_queue and research_exit_fill)
        ):
            raise ValueError("invalid research signal setting")
        has_research_source = research_source_path is not None or research_source_sha256 is not None
        if has_research_source and (
            not research_signal or not isinstance(research_source_path, Path)
            or not isinstance(research_source_sha256, str)
        ):
            raise ValueError("invalid research history setting")
        if type(research_incremental) is not bool or (
            research_incremental and not (research_signal and has_research_source)
        ):
            raise ValueError("invalid incremental research signal setting")
        master_sources = None if research_master_sources is None else tuple(research_master_sources)
        if master_sources is not None and (not research_incremental or not master_sources):
            raise ValueError("invalid research master source setting")
        signal_mode = SignalMode.RESEARCH if research_signal else SignalMode.PRODUCTION
        validate_business_days(calendar_days, calendar)
        replay_dates = tuple(item.day for item in replay)
        if replay_dates != tuple(sorted(set(replay_dates))) or any(day not in calendar_days for day in replay_dates):
            raise ValueError("invalid backtest dates")
        first = calendar_days.index(replay_dates[0])
        if calendar_days[first:first + len(replay_dates)] != replay_dates:
            raise ValueError("backtest business days are missing")
        if first + len(replay_dates) >= len(calendar_days):
            raise ValueError("backtest calendar lacks the next business day")
        research_history = None
        if has_research_source:
            signal_dates = [item.day for item in replay if item.evaluate_signal]
            if not signal_dates or research_source_path is None or research_source_sha256 is None:
                raise ValueError("research history requires a scheduled signal")
            last_signal = calendar_days.index(max(signal_dates))
            if not research_incremental:
                research_history = read_research_daily_evidence(
                    research_source_path, expected_sha256=research_source_sha256,
                    business_days=calendar_days[:last_signal + 1],
                )
        replay_by_day = {item.day: item for item in replay}
        for item in replay:
            if not isinstance(item.evaluate_signal, bool):
                raise ValueError("backtest signal schedule is invalid")
            if any(code != bar.code or item.day != bar.date for code, bar in item.bars.items()):
                raise ValueError("mismatched backtest daily bar")
            for code, bar in item.bars.items():
                prices = tuple(price for price in (bar.open, bar.high, bar.low, bar.close) if price is not None)
                if any(not price.is_finite() or price <= 0 for price in prices):
                    raise ValueError("invalid backtest daily price")
                if bar.high is not None and any(price > bar.high for price in prices):
                    raise ValueError("backtest high is inconsistent")
                if bar.low is not None and any(price < bar.low for price in prices):
                    raise ValueError("backtest low is inconsistent")
                group = item.tick_groups.get(code)
                if group is not None:
                    if not isinstance(group, TickGroup):
                        raise ValueError("invalid backtest tick group")
                    if any(not is_on_tick(price, group) for price in prices):
                        raise ValueError("backtest daily price is off tick")
                bounds = item.price_limits.get(code)
                if bounds is not None:
                    if (
                        len(bounds) != 2 or not all(isinstance(value, Decimal) and value.is_finite() and value > 0
                                                    for value in bounds) or bounds[0] > bounds[1]
                    ):
                        raise ValueError("invalid backtest price limits")
                    if any(not bounds[0] <= price <= bounds[1] for price in prices):
                        raise ValueError("backtest daily price is outside its limits")
            if item.evaluate_signal:
                index = calendar_days.index(item.day)
                signal_input = item.signal_input
                if (
                    signal_input is None
                    or signal_input.mode is not signal_mode
                    or signal_input.signal_date != item.day
                    or (not research_signal and index < 119)
                    or signal_input.params != F2_PARAMS_V1
                    or tuple(signal_input.business_days) != (
                        calendar_days[:index + 1] if research_signal
                        else calendar_days[index - 119:index + 1]
                    )
                ):
                    raise ValueError("backtest signal input window is invalid")
                if research_incremental:
                    if (
                        signal_input.bars_by_code or not signal_input.listed_periods
                        or (master_sources is not None and signal_input.master_rows)
                    ):
                        raise ValueError("invalid incremental research signal input")
                    continue
                overlapping_bars: dict[date, dict[str, DailyBar]] = {
                    day: {} for day in signal_input.business_days if day in replay_by_day
                }
                signal_history_days = frozenset(signal_input.business_days)
                research_bar_days: dict[str, set[date]] = {}
                research_bars_by_day: dict[date, list[DailyBar]] = {}
                for code, bars in signal_input.bars_by_code.items():
                    if any(bar.code != code for bar in bars):
                        raise ValueError("backtest signal bar symbol mismatch")
                    if research_signal and any(
                        bar.date > item.day or bar.date not in signal_history_days
                        for bar in bars
                    ):
                        raise ValueError("research signal bar is outside its history")
                    if research_signal:
                        bar_days = {bar.date for bar in bars}
                        if len(bar_days) != len(bars):
                            raise ValueError("duplicate research signal daily bar")
                        research_bar_days[code] = bar_days
                        for bar in bars:
                            research_bars_by_day.setdefault(bar.date, []).append(bar)
                    for bar in bars:
                        if bar.date in overlapping_bars:
                            if code in overlapping_bars[bar.date]:
                                raise ValueError("duplicate backtest signal daily bar")
                            overlapping_bars[bar.date][code] = bar
                if research_signal:
                    if not signal_input.listed_periods:
                        raise ValueError("research signal lacks its listed universe")
                    if research_history is not None:
                        validate_research_history(
                            research_history, signal_input.business_days, research_bars_by_day,
                        )
                    else:
                        for period in signal_input.listed_periods:
                            if not isinstance(period.symbol, str) or len(period.symbol) != 4:
                                raise ValueError("invalid research listed symbol")
                            required_days = {
                                day for day in signal_history_days
                                if period.listed_from <= day and (period.listed_to is None or day <= period.listed_to)
                            }
                            if not required_days.issubset(research_bar_days.get(period.symbol + "0", set())):
                                raise ValueError("research signal daily history is incomplete")
                if any(bars != dict(replay_by_day[day].bars) for day, bars in overlapping_bars.items()):
                    raise ValueError("backtest signal and replay daily bars disagree")
            elif item.signal_input is not None:
                raise ValueError("unscheduled backtest signal input")
        if replay[-1].evaluate_signal:
            raise ValueError("final backtest day cannot schedule an entry")
        signal_days = {item.day for item in replay if item.evaluate_signal}
        incremental_signals = {}
        source_universe = None
        master_evidence = None
        master_last_source_day = None
        if has_research_source:
            if research_source_path is None or research_source_sha256 is None:
                raise ValueError("invalid research signal source")
            source_universe = read_research_universe(research_source_path, expected_sha256=research_source_sha256)
            for item in replay:
                if item.evaluate_signal:
                    periods = () if item.signal_input is None else tuple(item.signal_input.listed_periods)
                    if (
                        any(
                            not isinstance(period, ListedPeriod) or not isinstance(period.symbol, str)
                            for period in periods
                        )
                        or tuple(sorted(periods, key=lambda period: period.symbol)) != source_universe.periods
                    ):
                        raise ValueError("research signal universe does not match the source snapshot")
        if research_incremental:
            if research_source_path is None or research_source_sha256 is None:
                raise ValueError("invalid incremental research signal source")
            source_days = calendar_days[:calendar_days.index(replay_dates[-1]) + 1]
            accumulator = ResearchSignalAccumulator(source_days)
            master_timeline = None if master_sources is None else ResearchMasterTimeline(
                master_sources, through=max(day for day in replay_dates if replay_by_day[day].evaluate_signal),
                starts_at=min(day for day in replay_dates if replay_by_day[day].evaluate_signal),
            )

            def process_research_day(day: date, bars: tuple[DailyBar, ...]) -> None:
                item = replay_by_day.get(day)
                if item is not None and dict(item.bars) != {bar.code: bar for bar in bars}:
                    raise ValueError("backtest signal and replay daily bars disagree")
                accumulator.advance(day, bars)
                if item is not None and item.evaluate_signal:
                    signal_input = item.signal_input
                    if signal_input is None:
                        raise ValueError("scheduled backtest signal input is missing")
                    masters = signal_input.master_rows
                    if master_timeline is not None:
                        masters = master_timeline.as_of(day)
                        if not masters:
                            raise ValueError("research master has no prior rows")
                    incremental_signals[day] = accumulator.decide(
                        master_rows=masters, listed_periods=signal_input.listed_periods,
                    )

            if master_timeline is None:
                research_history = read_research_daily_evidence(
                    research_source_path, expected_sha256=research_source_sha256,
                    business_days=source_days, on_day=process_research_day,
                )
            else:
                with master_timeline:
                    research_history = read_research_daily_evidence(
                        research_source_path, expected_sha256=research_source_sha256,
                        business_days=source_days, on_day=process_research_day,
                    )
                master_evidence = master_timeline.evidence
                master_last_source_day = master_timeline.last_source_day
        market_cache: dict[tuple[Phase, date], PaperPhaseInput] = {}
        signals_by_day = {}
        previous_marks: dict[str, Decimal] = {}
        opening_marks: dict[str, Decimal] = {}
        closing_marks: dict[str, Decimal] = {}

        def checked_market(phase: Phase, day: date) -> PaperPhaseInput:
            key = (phase, day)
            if key not in market_cache:
                market_cache[key] = deepcopy(market_input(phase, day))
            market = market_cache[key]
            if market.business_days != calendar_days:
                raise ValueError("backtest market calendar mismatch")
            if market.now.utcoffset() is None or market.now.astimezone(
                timezone(timedelta(hours=9))
            ).date() != day:
                raise ValueError("backtest phase clock does not match the day")
            signal = market.signal
            expected_day = day if phase is Phase.EVENING else (
                calendar_days[calendar_days.index(day) - 1] if calendar_days.index(day) else None
            )
            if research_incremental and expected_day in signal_days:
                expected_signal = incremental_signals[expected_day]
                if signal is not None and signal != expected_signal:
                    raise ValueError("backtest signal does not match domain decision")
                if signal is None and phase in {Phase.EVENING, Phase.PRE_OPEN}:
                    market = replace(market, signal=expected_signal)
                    market_cache[key] = market
                    signal = expected_signal
            if phase is Phase.EVENING and day in signal_days and signal is None:
                raise ValueError("scheduled backtest signal is missing")
            if signal is not None:
                if (
                    signal.mode is not signal_mode or signal.signal_date != expected_day
                    or expected_day not in signal_days
                ):
                    raise ValueError("backtest signal is not point-in-time input")
                if phase is Phase.EVENING:
                    for candidate in signal.candidates:
                        bar = replay_by_day[day].bars.get(candidate.code)
                        if bar is None or bar.close != candidate.close:
                            raise ValueError("backtest signal and closing price disagree")
                for candidate in signal.candidates:
                    group = market.tick_groups.get(candidate.code)
                    if group is not None and candidate.tick_group is not group:
                        raise ValueError("backtest signal and market tick groups disagree")
            if phase is Phase.EVENING and day in signal_days:
                signal_input = replay_by_day[day].signal_input
                decision = incremental_signals[day] if research_incremental else (
                    decide_candidates(signal_input) if signal_input is not None else None
                )
                if signal_input is None or signal != decision:
                    raise ValueError("backtest signal does not match domain decision")
            if phase is Phase.EVENING:
                signals_by_day[day] = signal
            elif phase is Phase.PRE_OPEN:
                if signal != signals_by_day.get(expected_day):
                    raise ValueError("backtest phases disagree on the prior signal")
            elif signal is not None and signal != signals_by_day.get(expected_day):
                raise ValueError("backtest phases disagree on the prior signal")
            target_index = calendar_days.index(day) + (1 if phase is Phase.EVENING else 0)
            target = replay_by_day.get(calendar_days[target_index])
            if target is not None and (
                dict(market.tick_groups) != dict(target.tick_groups)
                or dict(market.price_limits) != dict(target.price_limits)
            ):
                raise ValueError("backtest phase and simulation market limits disagree")
            marks = closing_marks if phase in {Phase.AFTER_CLOSE, Phase.EVENING} else opening_marks
            for position in composition.broker.snapshot().positions:
                if marks.get(position.symbol) is None or market.mark_prices.get(position.symbol) != marks[position.symbol]:
                    raise ValueError("backtest phase valuation does not match daily prices")
            return market

        ids = count(1)
        initial = PaperRuntimeSnapshot(
            PaperBrokerState(initial_cash),
            PaperSessionState(PaperLedger(initial_cash, {}), initial_cash),
            TradingMode.PAPER,
        )
        research_intents: dict[date, frozenset[str]] = {}

        def plan_research_entries(
            state: PaperSessionState, account: PaperAccountView, phase: Phase, day: date,
            market: PaperPhaseInput,
        ) -> tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...]]:
            if phase is Phase.EVENING or market.signal is None:
                return (), ()
            if phase is not Phase.PRE_OPEN:
                raise ValueError("research entry queue requires the opening phase")
            if market.signal.no_trade_reason is not None:
                return (), (("", market.signal.no_trade_reason),)
            if any(
                order.intent.side is Side.BUY and order.status is OrderStatus.WORKING
                for order in account.orders
            ):
                raise ValueError("research entry queue has pending buys")
            valuations = []
            for position in account.positions:
                mark = market.mark_prices.get(position.symbol)
                if mark is None or not mark.is_finite() or mark <= 0:
                    raise ValueError("research entry queue lacks prior valuation")
                valuations.append(PositionValuation(position.symbol, position.quantity, mark))
            candidates = []
            for candidate in market.signal.candidates:
                bar = replay_by_day[day].bars.get(candidate.code)
                if bar is None:
                    raise ValueError("research entry queue lacks a daily bar")
                if candidate.code not in market.tick_groups or candidate.code not in market.price_limits:
                    raise ValueError("research entry queue lacks market limits")
                candidates.append(ResearchEntryCandidate(candidate.code, bar.open))
            queue = simulate_research_entry_queue(
                candidates, held_codes=frozenset(position.symbol for position in account.positions),
                prior_equity=calculate_equity(state.ledger.cash, valuations),
                available_cash=state.ledger.cash, max_positions=limits.max_positions,
                max_order_amount=limits.max_order_amount, fee_rate=fee_rate,
            )
            accepted = queue.fills[:limits.max_new_entries]
            intents = tuple(
                IntentSnapshot(
                    intent_id=f"backtest-{next(ids)}", symbol=fill.code, side=Side.BUY,
                    quantity=fill.quantity, status=OrderStatus.PLANNED,
                    details=IntentDetails(
                        OrderType.OPEN_LIMIT_MORNING, fill.price, day, day, Phase.PRE_OPEN, market.now,
                    ),
                )
                for fill in accepted
            )
            skipped = tuple((skip.code, skip.reason) for skip in queue.skips) + tuple(
                (fill.code, ReasonCode.SLOT_FULL) for fill in queue.fills[limits.max_new_entries:]
            )
            research_intents[day] = frozenset(intent.intent_id for intent in intents)
            return intents, skipped

        def plan_research_exits(
            state: PaperSessionState, account: PaperAccountView, phase: Phase, day: date,
            market: PaperPhaseInput,
        ) -> tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...], frozenset[str]]:
            target = target_day(phase, day, market.business_days)
            intents = []
            for position in account.positions:
                unresolved = [
                    intent for intent in state.intents
                    if intent.symbol == position.symbol and intent.side is Side.SELL
                    and intent.status in {
                        OrderStatus.INTENT_SAVED, OrderStatus.UNKNOWN,
                        OrderStatus.MANUAL_REQUIRED, OrderStatus.CANCEL_PENDING,
                    }
                ]
                if unresolved:
                    raise ValueError("research exit has an unresolved sell")
                working = [
                    order for order in account.orders
                    if order.intent.symbol == position.symbol and order.intent.side is Side.SELL
                    and order.status is OrderStatus.WORKING
                ]
                if working:
                    if (
                        len(working) != 1 or working[0].intent.details is None
                        or working[0].intent.details.order_type is not OrderType.REPLAY_RESEARCH_EXIT
                        or working[0].intent.quantity != position.quantity
                        or working[0].intent.details.expires_on < target
                    ):
                        raise ValueError("research exit has an incompatible sell")
                    continue
                number = holding_day(position.entry_day, target, market.business_days)
                end_index = market.business_days.index(position.entry_day) + F2_PARAMS_V1.max_holding_days - 2
                if end_index >= len(market.business_days):
                    raise ValueError("research exit calendar lacks D9")
                expires = market.business_days[end_index] if number < F2_PARAMS_V1.max_holding_days else target
                with localcontext(EXACT_DECIMAL_CONTEXT):
                    price = position.entry_price * (1 + F2_PARAMS_V1.take_profit_ratio)
                intents.append(IntentSnapshot(
                    intent_id=f"backtest-{next(ids)}", symbol=position.symbol, side=Side.SELL,
                    quantity=position.quantity, status=OrderStatus.PLANNED,
                    details=IntentDetails(
                        OrderType.REPLAY_RESEARCH_EXIT, price, target, expires, phase, market.now,
                    ),
                ))
            return tuple(intents), (), frozenset()

        def research_exit_policy(
            position: PaperPosition, bar: DailyBar, stage: PaperStage, day: date,
            business_days: Sequence[date],
        ) -> Fill | None:
            first_day = business_days.index(position.entry_day)
            last_day = business_days.index(day)
            history = []
            for history_day in business_days[first_day:last_day + 1]:
                replay_day = replay_by_day.get(history_day)
                item = None if replay_day is None else replay_day.bars.get(position.symbol)
                if item is None:
                    raise ValueError("research exit lacks price history")
                history.append(item)
            validate_research_adjustment_consistency(
                position.symbol, history, business_days[first_day:last_day + 1],
            )
            buys = [
                order for order in composition.broker.snapshot().orders
                if order.intent.intent_id == position.trade_id and order.intent.side is Side.BUY
                and order.status is OrderStatus.FILLED and order.fill_day == position.entry_day
            ]
            if len(buys) != 1:
                raise ValueError("research exit lacks its original entry")
            original = buys[0]
            original_price = original.fill_price
            if original_price is None:
                raise ValueError("research exit lacks its original entry price")
            expected_quantity = calculate_research_exit_quantity(original.intent.quantity, history)
            if expected_quantity != position.quantity:
                raise ValueError("research exit quantity disagrees with corporate actions")
            entry_adjusted = history[0].adj_open
            if entry_adjusted is None:
                raise ValueError("research exit lacks adjusted entry price")
            result = simulate_research_exit(
                quantity=original.intent.quantity, entry_price=original_price,
                entry_adjusted_open=entry_adjusted, holding_day=holding_day(position.entry_day, day, business_days),
                adjusted_open=bar.adj_open if stage is PaperStage.OPEN else None,
                adjusted_high=bar.adj_high if stage is PaperStage.INTRADAY else None,
                adjusted_close=bar.adj_close if stage in {PaperStage.INTRADAY, PaperStage.CLOSE} else None,
                close=bar.close if stage is PaperStage.INTRADAY else None,
                allow_d1_take_profit=allow_d1_take_profit,
                allow_d10_morning_take_profit=allow_d10_morning_take_profit,
            )
            if result is None:
                return None
            if result.reason is ExitReason.TIME_EXIT and stage is not PaperStage.CLOSE:
                return None
            price = result.gross_proceeds / position.quantity
            try:
                with localcontext(EXACT_DECIMAL_CONTEXT):
                    decimal_price = Decimal(price.numerator) / Decimal(price.denominator)
            except DecimalException as error:
                raise ValueError("research exit price cannot be represented exactly") from error
            return Fill(decimal_price, position.quantity)

        composition = compose_replay(
            state=initial, fee_rate=fee_rate, market_input=checked_market, limits=limits, calendar=calendar,
            make_id=lambda: f"backtest-{next(ids)}",
            entry_planner=plan_research_entries if research_entry_queue else None,
            replay_exit_policy=research_exit_policy if research_exit_fill else None,
            replay_exit_planner=plan_research_exits if research_exit_fill else None,
        )
        equities = []
        peak = Fraction(initial_cash)
        maximum_drawdown = Fraction(0)
        for item in replay:
            opening_marks = dict(previous_marks)
            for symbol, bar in item.bars.items():
                factor = bar.adj_factor
                if factor is not None and (not factor.is_finite() or factor <= 0):
                    raise ValueError("invalid backtest adjustment factor")
                if factor is not None and factor != 1 and symbol in opening_marks:
                    with localcontext(EXACT_DECIMAL_CONTEXT):
                        opening_marks[symbol] *= factor
            closing_marks = dict(opening_marks)
            for symbol, bar in item.bars.items():
                if bar.close is not None:
                    if not bar.close.is_finite() or bar.close <= 0:
                        raise ValueError("invalid backtest closing price")
                    closing_marks[symbol] = bar.close
            if research_exit_fill:
                for position in composition.broker.snapshot().positions:
                    bar = item.bars.get(position.symbol)
                    if bar is None:
                        raise ValueError("research exit lacks price history")
                    if bar.adj_factor is None:
                        if bar.close is not None:
                            raise ValueError("research exit lacks an adjustment factor")
                        continue
                    if bar.adj_factor != 1:
                        group = item.tick_groups.get(position.symbol)
                        if group is None:
                            raise ValueError("research exit lacks a tick group")
                        adjustment = adjust_position(
                            quantity=position.quantity, price_factor=bar.adj_factor,
                            entry_price=position.entry_price, target_price=position.target_price,
                            tick_group=group, close_price=bar.close,
                        )
                        if adjustment.fractional_quantity or adjustment.is_approximation:
                            raise ValueError("research exit requires an exact whole-share corporate action")
            simulate_day(
                day=item.day, today=item.day, broker=composition.broker, session=composition.session,
                bars=item.bars, business_days=calendar_days, calendar=calendar,
                tick_groups=item.tick_groups, price_limits=item.price_limits,
                checkpoint=composition.checkpoint, allow_d1_take_profit=allow_d1_take_profit,
                allow_d10_morning_take_profit=allow_d10_morning_take_profit,
            )
            previous_index = calendar_days.index(item.day) - 1
            previous_signal = signals_by_day.get(calendar_days[previous_index]) if previous_index >= 0 else None
            if (
                research_entry_queue and previous_signal is not None
                and previous_signal.no_trade_reason is None and item.day not in research_intents
            ):
                raise ValueError("research entry queue was not planned")
            expected_intents = research_intents.get(item.day, frozenset())
            filled_intents = {
                order.intent.intent_id for order in composition.broker.snapshot().orders
                if order.intent.intent_id in expected_intents
                and order.status is OrderStatus.FILLED and order.fill_stage is PaperStage.OPEN
                and order.fill_day == item.day
            }
            if filled_intents != expected_intents:
                raise ValueError("research entry queue did not fill as planned")
            state = composition.steps.snapshot()
            if item.day not in state.valued_days or state.pending_valuations or state.stop.is_frozen:
                raise ValueError("backtest daily valuation or session did not complete")
            market = checked_market(Phase.AFTER_CLOSE, item.day)
            positions = []
            for position in composition.broker.snapshot().positions:
                mark = market.mark_prices.get(position.symbol)
                if mark is None or not mark.is_finite() or mark <= 0:
                    raise ValueError("backtest valuation is missing")
                positions.append(PositionValuation(position.symbol, position.quantity, mark))
            equity = calculate_equity(composition.broker.snapshot().cash, positions)
            equities.append(DailyEquity(item.day, equity))
            current = Fraction(equity)
            peak = max(peak, current)
            maximum_drawdown = max(maximum_drawdown, (peak - current) / peak)
            if item is not replay[-1]:
                composition.session.run_phase(Phase.EVENING, item.day)
                if composition.steps.stop_state().is_frozen:
                    raise ValueError("backtest evening session froze")
            previous_marks = closing_marks
        final = PaperRuntimeSnapshot(composition.broker.snapshot(), composition.steps.snapshot(), TradingMode.PAPER)
        period_complete = not research_entry_queue and bool(signal_days) and all(
            replay_dates.index(item.day) + 10 < len(replay_dates)
            for item in replay if item.evaluate_signal
        ) and all(
            signals_by_day[day] is not None and signals_by_day[day].no_trade_reason is None
            for day in signal_days
        ) and not (
            final.session.pending_valuations or final.broker.shadow_positions
            or final.broker.shadow_gaps or final.broker.pending_fractions
            or final.broker.manual_symbols or final.broker.unverified_action_days
            or any(trade.closed_on is None for trade in final.broker.trades)
        )
        return SwingBacktestResult(
            tuple(equities), final, _completed_trades(final.broker),
            sum(trade.closed_on is None for trade in final.broker.trades),
            Fraction(equities[-1].equity) / Fraction(initial_cash) - 1,
            maximum_drawdown,
            period_complete,
            None if research_history is None else research_history.source_sha256,
            None if research_history is None else research_history.days[0].day,
            None if research_history is None else (
                max(signal_days) if research_incremental else research_history.days[-1].day
            ),
            None if source_universe is None else source_universe.unmatchable_symbol_count,
            research_history.days[-1].day if research_incremental and research_history is not None else None,
            master_evidence,
            master_last_source_day,
        )