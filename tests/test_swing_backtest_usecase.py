import csv
import gzip
import hashlib
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction

import duckdb
import pytest

from src.infrastructure.market_data import research_history_reader
from src.application.swing.backtest_usecase import (
    BacktestFactor,
    FactorSwitch,
    ReplayDay,
    SwingBacktestUseCase,
    calculate_research_exit_quantity,
    decompose_swing_backtest,
)
from src.application.swing.paper_session_models import PaperPhaseInput, PaperRiskLimits
from src.application.swing.session_usecase import SwingSessionUseCase
from src.application.swing.steps.paper_safety import PaperGuard
from src.domain.swing.backtest_comparison import ExitReason
from src.domain.swing.backtest_comparison import BacktestTrade, compare_backtest_trades
from src.domain.swing.models import F2_PARAMS_V1, Phase, ReasonCode, SignalMode
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.signal_rules import decide_candidates
from src.domain.swing.tick_size import TickGroup
from src.infrastructure.market_data.research_history_reader import read_research_daily_snapshot
from src.infrastructure.market_data.research_master_reader import ResearchMasterFile
from tests.swing_builders import (
    SyntheticBusinessCalendar, build_input, code, make_bar, make_bars, make_business_days,
)


ALL_DAYS = make_business_days(133)
DAYS = ALL_DAYS[119:]
SYMBOL = code(1)
FEE = Decimal("0.00105")
LIMITS = PaperRiskLimits(3, 3, Decimal("200000"), 4, 20)
GROUPS = {SYMBOL: TickGroup.STANDARD}
BOUNDS = {SYMBOL: (Decimal("80"), Decimal("130"))}
SIGNAL_INPUT = build_input(
    ALL_DAYS[:120], {SYMBOL: make_bars(SYMBOL, ALL_DAYS[:120], ["120"] * 119 + ["100"])},
)


def signal(day):
    return replace(decide_candidates(SIGNAL_INPUT), signal_date=day)


def market(phase, day):
    selected = signal(DAYS[0]) if (phase is Phase.EVENING and day == DAYS[0]) or (
        phase is not Phase.EVENING and day == DAYS[1]
    ) else None
    return PaperPhaseInput(ALL_DAYS, GROUPS, BOUNDS, {SYMBOL: Decimal("100")}, selected,
                           datetime(day.year, day.month, day.day, tzinfo=timezone.utc))


def replay_days():
    return (
        ReplayDay(DAYS[0], {SYMBOL: make_bar(SYMBOL, DAYS[0], "100")}, GROUPS, BOUNDS, True, SIGNAL_INPUT),
        ReplayDay(DAYS[1], {SYMBOL: replace(make_bar(SYMBOL, DAYS[1], "100"), high=Decimal("105"))},
                  GROUPS, BOUNDS, False, None),
    )


def run(**overrides):
    args = dict(
        days=replay_days(), business_days=ALL_DAYS, calendar=SyntheticBusinessCalendar(), market_input=market,
        initial_cash=Decimal("300000"), limits=LIMITS, fee_rate=FEE,
    )
    args.update(overrides)
    return SwingBacktestUseCase().execute(**args)


def test_replay_uses_paper_sessions_and_applies_fees_to_both_sides():
    result = run()
    assert result.period_complete is False
    broker = result.final_state.broker
    assert len(broker.trades) == 1
    assert broker.trades[0].closed_on == DAYS[1]
    assert not broker.positions
    assert result.daily_equity[0].equity == Decimal("300000")
    assert result.daily_equity[-1].equity == broker.cash
    assert result.total_return == Fraction(broker.cash) / 300000 - 1
    assert result.final_state.session.ledger.cash == broker.cash
    assert result.open_trade_count == 0
    assert result.trades[0].exit_reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert result.trades[0].return_rate == Fraction(broker.trades[0].proceeds) / Fraction(broker.trades[0].entry_cost) - 1
    assert result.win_rate == 1
    comparable = result.trades[0].comparable()
    assert compare_backtest_trades([comparable], [comparable]).matched_count == 1


def test_sensitivity_replays_the_account_instead_of_only_shadow_trade():
    result = run(allow_d1_take_profit=False)
    assert result.period_complete is False
    assert len(result.final_state.broker.positions) == 1
    assert result.final_state.broker.trades[0].closed_on is None
    assert result.open_trade_count == 1
    assert result.trades == ()
    assert result.win_rate is None
    assert result.daily_equity[-1].equity < Decimal("300000")
    assert result.max_drawdown == Fraction(300000 - result.daily_equity[-1].equity) / 300000


def test_incomplete_signal_data_does_not_report_period_complete():
    signal_input = replace(SIGNAL_INPUT, master_rows=())
    decision = decide_candidates(signal_input)
    days = [
        ReplayDay(day, {SYMBOL: make_bar(SYMBOL, day, "100")}, GROUPS, BOUNDS,
                  index == 0, signal_input if index == 0 else None)
        for index, day in enumerate(DAYS[:11])
    ]

    def missing_master_market(phase, day):
        data = market(phase, day)
        return replace(data, signal=decision) if data.signal is not None else data

    result = run(days=days, market_input=missing_master_market)
    assert result.period_complete is False


def test_missing_shadow_data_does_not_report_period_complete():
    days = list(replay_days())
    days.extend(
        ReplayDay(day, {} if index == 2 else {SYMBOL: make_bar(SYMBOL, day, "100")},
                  GROUPS, BOUNDS, False, None)
        for index, day in enumerate(DAYS[2:11], start=2)
    )
    result = run(days=days)
    assert result.final_state.broker.shadow_gaps
    assert result.period_complete is False


def test_production_does_not_reassign_an_unfilled_opening_slot():
    symbols = [code(number) for number in range(1, 5)]
    signal_input = build_input(
        ALL_DAYS[:120],
        {symbol: make_bars(symbol, ALL_DAYS[:120], ["120"] * 119 + ["100"]) for symbol in symbols},
    )
    decision = decide_candidates(signal_input)
    groups = {symbol: TickGroup.STANDARD for symbol in symbols}
    bounds = {symbol: (Decimal("80"), Decimal("130")) for symbol in symbols}
    first = ReplayDay(
        DAYS[0], {symbol: make_bar(symbol, DAYS[0], "100") for symbol in symbols},
        groups, bounds, True, signal_input,
    )
    bars = {symbol: make_bar(symbol, DAYS[1], "100") for symbol in symbols}
    bars[symbols[0]] = replace(bars[symbols[0]], open=None)
    second = ReplayDay(DAYS[1], bars, groups, bounds, False, None)

    def multi_market(phase, day):
        selected = decision if (phase is Phase.EVENING and day == DAYS[0]) or (
            phase is not Phase.EVENING and day == DAYS[1]
        ) else None
        return PaperPhaseInput(
            ALL_DAYS, groups, bounds, {symbol: Decimal("100") for symbol in symbols},
            selected, datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
        )

    result = run(days=(first, second), market_input=multi_market, allow_d1_take_profit=False)
    assert {position.symbol for position in result.final_state.broker.positions} == set(symbols[1:3])
    assert all(order.intent.symbol != symbols[3] for order in result.final_state.broker.orders)


@pytest.mark.parametrize("max_new_entries", [2, 3])
def test_research_queue_reassigns_opening_slot_through_shared_account(max_new_entries):
    symbols = [code(number) for number in range(1, 5)]
    signal_input = build_input(
        ALL_DAYS[:120],
        {symbol: make_bars(symbol, ALL_DAYS[:120], ["120"] * 119 + ["100"]) for symbol in symbols},
    )
    decision = decide_candidates(signal_input)
    groups = {symbol: TickGroup.STANDARD for symbol in symbols}
    bounds = {symbol: (Decimal("80"), Decimal("130")) for symbol in symbols}
    first = ReplayDay(
        DAYS[0], {symbol: make_bar(symbol, DAYS[0], "100") for symbol in symbols},
        groups, bounds, True, signal_input,
    )
    bars = {symbol: make_bar(symbol, DAYS[1], "100") for symbol in symbols}
    bars[symbols[0]] = replace(bars[symbols[0]], open=None)
    for symbol in symbols[1:]:
        bars[symbol] = replace(bars[symbol], open=Decimal("80"), low=Decimal("80"))
    second = ReplayDay(DAYS[1], bars, groups, bounds, False, None)

    def multi_market(phase, day):
        selected = decision if (phase is Phase.EVENING and day == DAYS[0]) or (
            phase is not Phase.EVENING and day == DAYS[1]
        ) else None
        return PaperPhaseInput(
            ALL_DAYS, groups, bounds, {symbol: Decimal("100") for symbol in symbols},
            selected, datetime(day.year, day.month, day.day, tzinfo=timezone.utc),
        )

    result = run(days=(first, second), market_input=multi_market,
                 research_entry_queue=True, allow_d1_take_profit=False,
                 limits=replace(LIMITS, max_new_entries=max_new_entries))
    broker = result.final_state.broker
    assert {position.symbol for position in broker.positions} == set(symbols[1:1 + max_new_entries])
    assert all(position.quantity == 1200 and position.entry_price == Decimal("80")
               for position in broker.positions)
    assert len(broker.trades) == max_new_entries
    assert result.final_state.session.ledger.cash == broker.cash
    assert result.final_state.session.ledger.positions == {
        position.symbol: position.quantity for position in broker.positions
    }
    assert broker.cash == Decimal("300000") - sum(trade.entry_cost for trade in broker.trades)
    assert result.period_complete is False


def test_research_queue_rejects_missing_candidate_bar():
    first, second = replay_days()
    with pytest.raises(ValueError, match="lacks a daily bar"):
        run(days=(first, replace(second, bars={})), research_entry_queue=True)


def test_research_queue_requires_explicit_boolean_switch():
    with pytest.raises(ValueError, match="queue setting"):
        run(research_entry_queue="yes")


def test_research_queue_fails_if_new_entries_are_halted_before_planning(monkeypatch):
    run_phase = SwingSessionUseCase.run_phase

    def halt_before_open(session, phase, day):
        if phase is Phase.PRE_OPEN and day == DAYS[1]:
            session._steps.halt_new_entries()
        return run_phase(session, phase, day)

    monkeypatch.setattr(SwingSessionUseCase, "run_phase", halt_before_open)
    with pytest.raises(ValueError, match="queue was not planned"):
        run(research_entry_queue=True)


def test_research_exit_uses_adjusted_threshold_through_shared_account():
    first, second = replay_days()
    bar = second.bars[SYMBOL]
    bar = replace(
        bar, open=Decimal("100"), high=Decimal("105"),
        adj_open=Decimal("100"), adj_high=Decimal("105"),
    )
    days = (first, replace(second, bars={SYMBOL: bar}))

    result = run(days=days, research_entry_queue=True, research_exit_fill=True)
    trade = result.trades[0]
    assert trade.exit_reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert trade.exit_price == Decimal("103")
    assert not result.final_state.broker.positions
    assert result.final_state.broker.cash == result.final_state.session.ledger.cash
    assert result.period_complete is False

    delayed = run(days=days, research_entry_queue=True, research_exit_fill=True, allow_d1_take_profit=False)
    assert not delayed.trades
    assert len(delayed.final_state.broker.positions) == 1


def test_research_exit_requires_explicit_queue_and_consistent_adjustment():
    with pytest.raises(ValueError, match="research exit fill setting"):
        run(research_exit_fill=True)

    first, second = replay_days()
    bar = replace(second.bars[SYMBOL], adj_high=Decimal("101"))
    with pytest.raises(ValueError, match="daily ratios"):
        run(days=(first, replace(second, bars={SYMBOL: bar})),
            research_entry_queue=True, research_exit_fill=True)


@pytest.mark.parametrize(
    ("exit_day", "allow_morning", "expected_reason", "expected_price"),
    [(2, True, ExitReason.OPEN_TAKE_PROFIT, Decimal("105")),
     (10, False, ExitReason.TIME_EXIT, Decimal("100"))],
)
def test_research_exit_open_and_d10_sensitivity(exit_day, allow_morning, expected_reason, expected_price):
    days = list(replay_days())
    entry_bar = days[1].bars[SYMBOL]
    days[1] = replace(days[1], bars={SYMBOL: replace(entry_bar, adj_high=entry_bar.high)})
    for day in DAYS[2:exit_day + 1]:
        days.append(ReplayDay(day, {SYMBOL: make_bar(SYMBOL, day, "100")}, GROUPS, BOUNDS, False, None))
    bar = days[-1].bars[SYMBOL]
    days[-1] = replace(days[-1], bars={SYMBOL: replace(
        bar, open=Decimal("105"), high=Decimal("106"), adj_open=Decimal("105"), adj_high=Decimal("106"),
    )})
    result = run(days=days, research_entry_queue=True, research_exit_fill=True,
                 allow_d1_take_profit=False, allow_d10_morning_take_profit=allow_morning)
    assert result.trades[0].exit_reason is expected_reason
    assert result.trades[0].exit_price == expected_price
    assert result.final_state.session.ledger.cash == result.final_state.broker.cash


def test_research_exit_fails_if_shared_safety_guard_blocks_the_order(monkeypatch):
    original = PaperGuard.check

    def reject_sell(guard, intent):
        if intent.side is Side.SELL:
            return ReasonCode.LIMIT_VIOLATION
        return original(guard, intent)

    monkeypatch.setattr(PaperGuard, "check", reject_sell)
    first, second = replay_days()
    bar = replace(second.bars[SYMBOL], high=Decimal("106"), adj_high=Decimal("106"))
    with pytest.raises(ValueError, match="research exit requires an active sell order"):
        run(days=(first, replace(second, bars={SYMBOL: bar})),
            research_entry_queue=True, research_exit_fill=True)


def test_research_exit_records_unrounded_price_as_simulated_order():
    first, second = replay_days()
    bar = replace(
        second.bars[SYMBOL], open=Decimal("101"), high=Decimal("106"),
        adj_open=Decimal("101"), adj_high=Decimal("106"),
    )
    result = run(days=(first, replace(second, bars={SYMBOL: bar})),
                 research_entry_queue=True, research_exit_fill=True)
    sell = next(order for order in result.final_state.broker.orders if order.intent.side is Side.SELL)
    assert sell.intent.details.order_type is OrderType.REPLAY_RESEARCH_EXIT
    assert sell.intent.details.price == sell.fill_price == Decimal("104.03")
    assert result.final_state.broker.cash == result.final_state.session.ledger.cash
    assert not result.period_complete


def test_research_exit_order_can_remain_outside_the_daily_exchange_limits():
    first, second = replay_days()
    bounds = {SYMBOL: (Decimal("80"), Decimal("101"))}
    second = replace(second, bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "100")}, price_limits=bounds)

    def bounded_market(phase, day):
        data = market(phase, day)
        if day == DAYS[1] or (day == DAYS[0] and phase is Phase.EVENING):
            return replace(data, price_limits=bounds)
        return data

    result = run(days=(first, second), market_input=bounded_market,
                 research_entry_queue=True, research_exit_fill=True)
    sell = next(order for order in result.final_state.broker.orders if order.intent.side is Side.SELL)
    assert sell.intent.details.order_type is OrderType.REPLAY_RESEARCH_EXIT
    assert sell.intent.details.price > bounds[SYMBOL][1]
    assert sell.status is OrderStatus.WORKING
    assert len(result.final_state.broker.positions) == 1
    assert not result.period_complete


def test_research_exit_rejects_blocked_sell_even_when_no_exit_is_triggered(monkeypatch):
    original = PaperGuard.check

    def reject_sell(guard, intent):
        if intent.side is Side.SELL:
            return ReasonCode.LIMIT_VIOLATION
        return original(guard, intent)

    monkeypatch.setattr(PaperGuard, "check", reject_sell)
    first, second = replay_days()
    bar = replace(second.bars[SYMBOL], high=Decimal("100"), adj_high=Decimal("100"))
    with pytest.raises(ValueError, match="research exit requires an active sell order"):
        run(days=(first, replace(second, bars={SYMBOL: bar})),
            research_entry_queue=True, research_exit_fill=True)


@pytest.mark.parametrize(
    ("factor", "prior_ratio", "closing", "opening", "lower", "upper", "quantity_ratio"),
    [(Decimal("0.5"), Decimal("0.5"), "50", "53", "40", "65", Fraction(2)),
     (Decimal("2"), Decimal("2"), "200", "210", "160", "260", Fraction(1, 2))],
)
def test_research_exit_applies_exact_split_through_shared_account(
    factor, prior_ratio, closing, opening, lower, upper, quantity_ratio,
):
    first, second = replay_days()
    entry_bar = replace(
        second.bars[SYMBOL], adj_open=Decimal("100") * prior_ratio, adj_high=Decimal("105") * prior_ratio,
        adj_low=Decimal("100") * prior_ratio, adj_close=Decimal("100") * prior_ratio,
    )
    second = replace(second, bars={SYMBOL: entry_bar})
    split_bounds = {SYMBOL: (Decimal(lower), Decimal(upper))}
    split_bar = replace(
        make_bar(SYMBOL, DAYS[2], closing), adj_factor=factor,
        open=Decimal(opening), high=Decimal(opening), adj_open=Decimal(opening), adj_high=Decimal(opening),
    )
    third = ReplayDay(DAYS[2], {SYMBOL: split_bar}, GROUPS, split_bounds, False, None)

    def split_market(phase, day):
        data = market(phase, day)
        if day == DAYS[2] or (day == DAYS[1] and phase is Phase.EVENING):
            data = replace(data, price_limits=split_bounds)
        if day == DAYS[2]:
            data = replace(data, mark_prices={SYMBOL: Decimal(closing)})
        return data

    result = run(days=(first, second, third), market_input=split_market,
                 research_entry_queue=True, research_exit_fill=True, allow_d1_take_profit=False)
    buy = next(order for order in result.final_state.broker.orders if order.intent.side is Side.BUY)
    sell = next(order for order in result.final_state.broker.orders
                if order.intent.side is Side.SELL and order.fill_day == DAYS[2])
    assert Fraction(sell.intent.quantity, buy.intent.quantity) == quantity_ratio
    assert sell.fill_price == Decimal(opening)
    assert result.trades[0].exit_reason is ExitReason.OPEN_TAKE_PROFIT
    assert result.trades[0].return_rate == (
        quantity_ratio * Fraction(Decimal(opening)) / Fraction(100) * (1 - Fraction(FEE))
        / (1 + Fraction(FEE)) - 1
    )
    assert result.final_state.broker.cash == result.final_state.session.ledger.cash
    assert not result.final_state.broker.positions
    assert result.period_complete is False


def test_research_exit_accepts_missing_close_without_adjustment_factor():
    entry = make_bar(SYMBOL, DAYS[0], "100")
    missing = make_bar(SYMBOL, DAYS[1], None, adj_factor=None)
    assert calculate_research_exit_quantity(100, (entry, missing)) == Fraction(100)
    split = replace(missing, adj_factor=Decimal("0.5"))
    assert calculate_research_exit_quantity(100, (entry, split)) == Fraction(200)
    with pytest.raises(ValueError, match="adjustment factor"):
        calculate_research_exit_quantity(
            100, (entry, replace(make_bar(SYMBOL, DAYS[1], "100"), adj_factor=None)),
        )


def test_research_exit_rejects_fractional_share_corporate_action():
    first, second = replay_days()
    entry_bar = replace(
        second.bars[SYMBOL], adj_open=Decimal("30"), adj_high=Decimal("31.5"),
        adj_low=Decimal("30"), adj_close=Decimal("30"),
    )
    second = replace(second, bars={SYMBOL: entry_bar})
    split_bounds = {SYMBOL: (Decimal("20"), Decimal("40"))}
    third = ReplayDay(
        DAYS[2], {SYMBOL: replace(make_bar(SYMBOL, DAYS[2], "30"), adj_factor=Decimal("0.3"))},
        GROUPS, split_bounds, False, None,
    )

    def split_market(phase, day):
        data = market(phase, day)
        if day == DAYS[2] or (day == DAYS[1] and phase is Phase.EVENING):
            data = replace(data, price_limits=split_bounds)
        if day == DAYS[2]:
            data = replace(data, mark_prices={SYMBOL: Decimal("30")})
        return data

    with pytest.raises(ValueError, match="exact whole-share corporate action"):
        run(days=(first, second, third), market_input=split_market,
            research_entry_queue=True, research_exit_fill=True, allow_d1_take_profit=False)


def test_d10_sensitivity_changes_the_real_exit_not_only_the_shadow():
    days = []
    for index, day in enumerate(DAYS[:11]):
        bar = make_bar(SYMBOL, day, "100")
        if index == 10:
            bar = replace(bar, high=Decimal("105"), low=Decimal("99"), close=Decimal("99"))
        days.append(ReplayDay(day, {SYMBOL: bar}, GROUPS, BOUNDS, index == 0, SIGNAL_INPUT if index == 0 else None))
    usual = run(days=days, allow_d1_take_profit=False)
    delayed = run(days=days, allow_d1_take_profit=False, allow_d10_morning_take_profit=False)
    assert usual.trades[0].exit_reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert delayed.trades[0].exit_reason is ExitReason.TIME_EXIT
    assert usual.trades[0].exit_date == delayed.trades[0].exit_date == DAYS[10]
    assert usual.total_return > delayed.total_return


def test_sensitivity_alternative_can_outperform_baseline():
    days = (*replay_days(), ReplayDay(
        DAYS[2], {SYMBOL: make_bar(SYMBOL, DAYS[2], "120")}, GROUPS, BOUNDS, False, None,
    ))
    result = SwingBacktestUseCase().execute_fill_sensitivity(
        days=days, business_days=ALL_DAYS, calendar=SyntheticBusinessCalendar(), market_input=market,
        initial_cash=Decimal("300000"), limits=LIMITS, fee_rate=FEE,
    )
    assert result.baseline.trades[0].exit_reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert result.alternative.trades[0].exit_reason is ExitReason.OPEN_TAKE_PROFIT
    assert result.alternative.total_return > result.baseline.total_return
    assert result.no_d10_morning_take_profit.total_return == result.baseline.total_return
    assert result.no_d1_take_profit.total_return == result.alternative.total_return


def test_sensitivity_snapshots_each_market_phase_once_for_all_runs():
    calls = {}

    def changing_market(phase, day):
        key = (phase, day)
        calls[key] = calls.get(key, 0) + 1
        if calls[key] > 1:
            raise AssertionError("market input must not be re-read between scenarios")
        return market(phase, day)

    result = SwingBacktestUseCase().execute_fill_sensitivity(
        days=replay_days(), business_days=ALL_DAYS, calendar=SyntheticBusinessCalendar(),
        market_input=changing_market, initial_cash=Decimal("300000"), limits=LIMITS, fee_rate=FEE,
    )
    assert result.baseline.trades[0].exit_reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert result.alternative.open_trade_count == 1
    assert all(value == 1 for value in calls.values())


def test_factor_decomposition_keeps_each_switch_explicit():
    baseline = run()
    variant = run(allow_d1_take_profit=False)
    result = decompose_swing_backtest(
        baseline,
        {BacktestFactor.D1_TAKE_PROFIT: variant},
    )
    assert result.baseline is baseline
    assert result.switches == (
        FactorSwitch(BacktestFactor.D1_TAKE_PROFIT, baseline, variant),
    )

    with pytest.raises(ValueError, match="factor variant"):
        decompose_swing_backtest(baseline, {BacktestFactor.D1_TAKE_PROFIT: object()})
    with pytest.raises(ValueError, match="backtest factor"):
        decompose_swing_backtest(baseline, {"d1": variant})


def test_future_or_research_signal_is_rejected():
    def future(phase, day):
        value = market(phase, day)
        if phase is Phase.EVENING:
            return replace(value, signal=signal(DAYS[1]))
        return value

    with pytest.raises(ValueError, match="point-in-time"):
        run(market_input=future)

    def research(phase, day):
        value = market(phase, day)
        return replace(value, signal=replace(value.signal, mode=SignalMode.RESEARCH)) if value.signal else value

    with pytest.raises(ValueError, match="point-in-time"):
        run(market_input=research)

    def wrong_clock(phase, day):
        return replace(market(phase, day), now=datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
                       + timedelta(days=1))

    with pytest.raises(ValueError, match="clock"):
        run(market_input=wrong_clock)

    original = replay_days()
    future_bar = make_bar(SYMBOL, DAYS[1], "60")
    expanded = replace(SIGNAL_INPUT, bars_by_code={
        SYMBOL: (*SIGNAL_INPUT.bars_by_code[SYMBOL], future_bar),
    })
    with_future = run(days=(replace(original[0], signal_input=expanded), original[1]))
    assert with_future.daily_equity == run().daily_equity
    assert with_future.trades == run().trades

    changed = replace(SIGNAL_INPUT, bars_by_code={
        SYMBOL: (*SIGNAL_INPUT.bars_by_code[SYMBOL][:-1], make_bar(SYMBOL, DAYS[0], "99")),
    })
    with pytest.raises(ValueError, match="replay daily bars disagree"):
        run(days=(replace(original[0], signal_input=changed), original[1]))

    changed_params = replace(
        SIGNAL_INPUT, params=replace(F2_PARAMS_V1, max_sma_deviation=Decimal("-0.05")),
    )
    with pytest.raises(ValueError, match="signal input window"):
        run(days=(replace(original[0], signal_input=changed_params), original[1]))

    next_input = replace(
        SIGNAL_INPUT, signal_date=DAYS[1], business_days=ALL_DAYS[1:121],
        bars_by_code={SYMBOL: (
            *SIGNAL_INPUT.bars_by_code[SYMBOL][1:-1],
            make_bar(SYMBOL, DAYS[0], "110"), original[1].bars[SYMBOL],
        )},
    )
    third = ReplayDay(DAYS[2], {SYMBOL: make_bar(SYMBOL, DAYS[2], "100")}, GROUPS, BOUNDS, False, None)
    with pytest.raises(ValueError, match="replay daily bars disagree"):
        run(days=(original[0], replace(original[1], evaluate_signal=True, signal_input=next_input), third))


def test_research_signal_with_mixed_history_uses_shared_replay():
    bars = list(SIGNAL_INPUT.bars_by_code[SYMBOL])
    for index in (109, 110):
        bar = bars[index]
        bars[index] = replace(
            bar, adj_open=bar.adj_open / 2, adj_high=bar.adj_high / 2,
            adj_low=bar.adj_low / 2, adj_close=bar.adj_close / 2,
        )
    research_input = replace(
        SIGNAL_INPUT, mode=SignalMode.RESEARCH, bars_by_code={SYMBOL: bars},
    )
    decision = decide_candidates(research_input)
    assert [candidate.code for candidate in decision.candidates] == [SYMBOL]
    first, second = replay_days()
    bar = replace(second.bars[SYMBOL], adj_high=Decimal("105"))
    days = (replace(first, signal_input=research_input), replace(second, bars={SYMBOL: bar}))

    def research_market(phase, day):
        value = market(phase, day)
        return replace(value, signal=decision) if value.signal is not None else value

    result = run(
        days=days, market_input=research_market, research_entry_queue=True,
        research_exit_fill=True, research_signal=True,
    )
    expected = BacktestTrade(
        SYMBOL, DAYS[1], Decimal("100"), DAYS[1], ExitReason.INTRADAY_TAKE_PROFIT,
        Fraction(103, 100) * (1 - Fraction(FEE)) / (1 + Fraction(FEE)) - 1,
    )
    comparison = compare_backtest_trades([expected], [trade.comparable() for trade in result.trades])
    assert comparison.matched_count == 1
    assert not comparison.differences
    assert result.final_state.session.ledger.cash == result.final_state.broker.cash
    assert result.period_complete is False


def test_research_signal_requires_explicit_replay_and_rejects_future_history():
    with pytest.raises(ValueError, match="research signal setting"):
        run(research_signal=True)
    with pytest.raises(ValueError, match="research signal setting"):
        run(research_entry_queue=True, research_exit_fill=True, research_signal="yes")

    research_input = replace(
        SIGNAL_INPUT, mode=SignalMode.RESEARCH, bars_by_code={
            SYMBOL: (*SIGNAL_INPUT.bars_by_code[SYMBOL], make_bar(SYMBOL, DAYS[1], "60")),
        },
    )
    first, second = replay_days()
    with pytest.raises(ValueError, match="outside its history"):
        run(days=(replace(first, signal_input=research_input), second),
            research_entry_queue=True, research_exit_fill=True, research_signal=True)

    truncated = replace(research_input, business_days=ALL_DAYS[1:120],
                        bars_by_code={SYMBOL: SIGNAL_INPUT.bars_by_code[SYMBOL][1:]})
    with pytest.raises(ValueError, match="signal input window"):
        run(days=(replace(first, signal_input=truncated), second),
            research_entry_queue=True, research_exit_fill=True, research_signal=True)


def test_research_signal_rejects_missing_or_duplicate_listed_history():
    first, second = replay_days()
    bars = SIGNAL_INPUT.bars_by_code[SYMBOL]
    for incomplete in (bars[1:], (*bars[:50], *bars[51:]), ()):
        research_input = replace(
            SIGNAL_INPUT, mode=SignalMode.RESEARCH, bars_by_code={SYMBOL: incomplete},
        )
        with pytest.raises(ValueError, match="daily history is incomplete"):
            run(days=(replace(first, signal_input=research_input), second),
                research_entry_queue=True, research_exit_fill=True, research_signal=True)
    duplicate = replace(
        SIGNAL_INPUT, mode=SignalMode.RESEARCH,
        bars_by_code={SYMBOL: (*bars, bars[0])},
    )
    with pytest.raises(ValueError, match="duplicate research signal daily bar"):
        run(days=(replace(first, signal_input=duplicate), second),
            research_entry_queue=True, research_exit_fill=True, research_signal=True)
    no_universe = replace(SIGNAL_INPUT, mode=SignalMode.RESEARCH, listed_periods=())
    with pytest.raises(ValueError, match="lacks its listed universe"):
        run(days=(replace(first, signal_input=no_universe), second),
            research_entry_queue=True, research_exit_fill=True, research_signal=True)


@pytest.mark.skipif(sys.platform != "win32", reason="snapshot pinning requires Windows")
def test_verified_research_snapshot_distinguishes_absence_from_partial_input(tmp_path, monkeypatch):
    other = code(2)
    original = list(SIGNAL_INPUT.bars_by_code[SYMBOL])
    incomplete = original[1:]
    other_bars = make_bars(other, ALL_DAYS[:120], ["100"] * 120)
    path = tmp_path / "research.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("CREATE TABLE market_state (date DATE)")
    connection.executemany("INSERT INTO market_state VALUES (?)", [(day,) for day in ALL_DAYS[:121]])
    connection.execute(
        "CREATE TABLE bars_daily (date DATE, code VARCHAR, o DOUBLE, h DOUBLE, l DOUBLE, "
        "c DOUBLE, va DOUBLE, adj_factor DOUBLE, adj_o DOUBLE, adj_h DOUBLE, adj_l DOUBLE, adj_c DOUBLE)"
    )
    connection.execute("CREATE TABLE universe_master (symbol VARCHAR, listed_from DATE, listed_to DATE)")
    connection.executemany("INSERT INTO universe_master VALUES (?, ?, ?)", [
        (SYMBOL[:4], ALL_DAYS[0], None), (other[:4], ALL_DAYS[0], None),
    ])
    connection.executemany(
        "INSERT INTO bars_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (bar.date, bar.code, *(float(value) if value is not None else None for value in (
                bar.open, bar.high, bar.low, bar.close, bar.turnover_value, bar.adj_factor,
                bar.adj_open, bar.adj_high, bar.adj_low, bar.adj_close,
            )))
            for bar in (
                *incomplete, *other_bars,
                replace(make_bar(SYMBOL, DAYS[1], "100"), high=Decimal("105"), adj_high=Decimal("105")),
                make_bar(other, DAYS[1], "100"),
            )
        ],
    )
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = read_research_daily_snapshot(path, expected_sha256=digest, business_days=ALL_DAYS[:120])
    mutable_bars = snapshot.bars_through(DAYS[0])
    research_input = replace(
        build_input(ALL_DAYS[:120], mutable_bars, mode=SignalMode.RESEARCH),
        bars_by_code=mutable_bars,
    )
    groups = {SYMBOL: TickGroup.STANDARD, other: TickGroup.STANDARD}
    bounds = {symbol: (Decimal("80"), Decimal("130")) for symbol in groups}
    decision = decide_candidates(research_input)
    first, second = replay_days()
    days = (
        replace(first, bars={SYMBOL: first.bars[SYMBOL], other: other_bars[-1]},
                tick_groups=groups, price_limits=bounds, signal_input=research_input),
        replace(second, bars={
            SYMBOL: replace(second.bars[SYMBOL], adj_high=Decimal("105")),
            other: make_bar(other, DAYS[1], "100"),
        }, tick_groups=groups, price_limits=bounds),
    )

    def research_market(phase, day):
        value = market(phase, day)
        return replace(value, tick_groups=groups, price_limits=bounds,
                       signal=decision if value.signal is not None else None)

    options = dict(days=days, market_input=research_market, research_entry_queue=True,
                   research_exit_fill=True, research_signal=True)
    with pytest.raises(ValueError, match="daily history is incomplete"):
        run(**options)
    result = run(**options, research_source_path=path, research_source_sha256=digest)
    assert len(result.trades) == 1
    assert result.research_signal_source_sha256 == digest
    assert result.research_signal_source_start == ALL_DAYS[0]
    assert result.research_signal_source_end == DAYS[0]
    assert result.research_unmatchable_symbol_count == 0
    assert result.period_complete is False

    incremental_days = (
        replace(days[0], signal_input=replace(research_input, bars_by_code={})),
        days[1],
    )

    def incremental_market(phase, day):
        return replace(research_market(phase, day), signal=None)

    incremental_options = {
        **options, "days": incremental_days, "market_input": incremental_market,
        "research_incremental": True,
        "research_source_path": path, "research_source_sha256": digest,
    }
    incremental_result = run(**incremental_options)
    assert replace(incremental_result, research_replay_bars_source_end=None) == result
    assert incremental_result.research_unmatchable_symbol_count == 0
    assert incremental_result.research_replay_bars_source_end == DAYS[1]
    master_path = tmp_path / f"equities_master_{DAYS[0]:%Y%m}.csv.gz"
    with gzip.open(master_path, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Date", "Code", "ScaleCat", "Mkt", "ProdCat"))
        for row in research_input.master_rows:
            writer.writerow((row.date.isoformat(), row.code, row.scale_category, row.market_code, row.product_category))
        writer.writerow((DAYS[1].isoformat(), SYMBOL, "TOPIX Core30", "0111", "011"))
    master_source = ResearchMasterFile(master_path, hashlib.sha256(master_path.read_bytes()).hexdigest())
    master_days = (
        replace(incremental_days[0], signal_input=replace(incremental_days[0].signal_input, master_rows=())),
        incremental_days[1],
    )
    master_options = {**incremental_options, "days": master_days, "research_master_sources": (master_source,)}
    master_result = run(**master_options)
    assert replace(
        master_result, research_master_sources=None, research_master_last_source_day=None,
    ) == incremental_result
    assert master_result.research_master_sources == ((master_path.name, master_source.sha256),)
    assert master_result.research_master_last_source_day == DAYS[1]
    with pytest.raises(ValueError, match="incremental research signal input"):
        run(**{**master_options, "days": incremental_days})
    with pytest.raises(ValueError, match="master source setting"):
        run(research_master_sources=(master_source,))
    bad_master = ResearchMasterFile(master_path, "0" * 64)
    with pytest.raises(ValueError, match="manifest"):
        run(**{**master_options, "research_master_sources": (bad_master,)})
    with pytest.raises(ValueError, match="incremental research signal input"):
        run(**{**incremental_options, "days": days})
    altered = replace(incremental_days[0], bars={other: other_bars[-1]})
    with pytest.raises(ValueError, match="signal and replay daily bars disagree"):
        run(**{**incremental_options, "days": (altered, incremental_days[1])})
    altered_last = replace(incremental_days[1], bars={other: incremental_days[1].bars[other]})
    with pytest.raises(ValueError, match="signal and replay daily bars disagree"):
        run(**{**incremental_options, "days": (incremental_days[0], altered_last)})
    with pytest.raises(ValueError, match="incremental research signal setting"):
        run(research_incremental=True)
    wrong_universe = replace(incremental_days[0].signal_input, listed_periods=research_input.listed_periods[:1])
    with pytest.raises(ValueError, match="universe does not match"):
        run(**{
            **incremental_options,
            "days": (replace(incremental_days[0], signal_input=wrong_universe), incremental_days[1]),
        })
    wrong_original = replace(research_input, listed_periods=research_input.listed_periods[:1])
    with pytest.raises(ValueError, match="universe does not match"):
        run(**{**options, "days": (replace(days[0], signal_input=wrong_original), days[1])},
            research_source_path=path, research_source_sha256=digest)

    def conflicting_incremental_market(phase, day):
        value = incremental_market(phase, day)
        if phase is Phase.EVENING and day == DAYS[0]:
            return replace(value, signal=replace(decision, candidates=()))
        return value

    with pytest.raises(ValueError, match="does not match domain decision"):
        run(**{**incremental_options, "market_input": conflicting_incremental_market})

    market_calls = []

    def recording_market(phase, day):
        market_calls.append((phase, day))
        return incremental_market(phase, day)

    future_path = tmp_path / "equities_master_203007.csv.gz"
    with gzip.open(future_path, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Date", "Code", "ScaleCat", "Mkt", "ProdCat"))
        writer.writerow(("2030-07-01", SYMBOL, "TOPIX Core30", "0111", "011"))
    future_source = ResearchMasterFile(future_path, hashlib.sha256(future_path.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="beyond its date range"):
        run(**{
            **master_options, "market_input": recording_market,
            "research_master_sources": (master_source, future_source),
        })
    assert market_calls == []

    with monkeypatch.context() as patch:
        hashes = iter((digest, digest, digest, "f" * 64))
        patch.setattr(research_history_reader, "_sha256", lambda _: next(hashes))
        with pytest.raises(ValueError, match="changed while reading"):
            run(**{**incremental_options, "market_input": recording_market})
    assert market_calls == []

    partial_input = replace(research_input, bars_by_code={
        SYMBOL: research_input.bars_by_code[SYMBOL][1:], other: research_input.bars_by_code[other],
    })
    with pytest.raises(ValueError, match="does not match the source snapshot"):
        run(**{**options, "days": (replace(days[0], signal_input=partial_input), days[1])},
            research_source_path=path, research_source_sha256=digest)
    with pytest.raises(ValueError, match="history setting"):
        run(research_source_path=path, research_source_sha256=digest)
    with pytest.raises(ValueError, match="history setting"):
        run(**options, research_source_path=path)
    with pytest.raises(ValueError, match="pinned database"):
        run(**options, research_source_path=path, research_source_sha256="0" * 64)

    def mutating_market(phase, day):
        value = research_market(phase, day)
        if phase is Phase.EVENING and value.signal is not None:
            mutable_bars.pop(SYMBOL)
            return replace(value, signal=decide_candidates(research_input))
        return value

    with pytest.raises(ValueError, match="does not match domain decision"):
        run(**{**options, "market_input": mutating_market},
            research_source_path=path, research_source_sha256=digest)


def test_missing_day_and_missing_valuation_fail_explicitly():
    with pytest.raises(ValueError, match="days are missing"):
        run(days=(replay_days()[0], replace(replay_days()[1], day=DAYS[2], bars={})))

    def no_marks(phase, day):
        return replace(market(phase, day), mark_prices={})

    with pytest.raises(ValueError, match="valuation"):
        run(market_input=no_marks, allow_d1_take_profit=False)

    def no_signals(phase, day):
        return replace(market(phase, day), signal=None)

    with pytest.raises(ValueError, match="signal is missing"):
        run(market_input=no_signals)

    with pytest.raises(ValueError, match="signal input window"):
        run(days=(replay_days()[0], replace(replay_days()[1], evaluate_signal=True)))


def test_forged_mark_or_inconsistent_limits_fail_closed():
    def forged_mark(phase, day):
        data = market(phase, day)
        if phase is Phase.AFTER_CLOSE and day == DAYS[1]:
            return replace(data, mark_prices={SYMBOL: Decimal("200")})
        return data

    with pytest.raises(ValueError, match="valuation does not match"):
        run(market_input=forged_mark, allow_d1_take_profit=False)

    def wrong_bounds(phase, day):
        data = market(phase, day)
        if phase is Phase.PRE_OPEN and day == DAYS[1]:
            return replace(data, price_limits={SYMBOL: (Decimal("80"), Decimal("90"))})
        return data

    with pytest.raises(ValueError, match="market limits disagree"):
        run(market_input=wrong_bounds)

    original = replay_days()
    invalid_bar = replace(original[1].bars[SYMBOL], high=Decimal("80"))
    with pytest.raises(ValueError, match="high is inconsistent"):
        run(days=(original[0], replace(original[1], bars={SYMBOL: invalid_bar})))

    invalid_bar = replace(original[1].bars[SYMBOL], high=Decimal("140"))
    with pytest.raises(ValueError, match="outside its limits"):
        run(days=(original[0], replace(original[1], bars={SYMBOL: invalid_bar})))

    invalid_bar = replace(original[1].bars[SYMBOL], open=Decimal("99.5"), low=Decimal("99"))
    with pytest.raises(ValueError, match="off tick"):
        run(days=(original[0], replace(original[1], bars={SYMBOL: invalid_bar})))


def test_prior_signal_and_candidate_tick_group_are_consistent_across_phases():
    def conflicting_signal(phase, day):
        data = market(phase, day)
        if phase is Phase.EVENING and day == DAYS[0]:
            return replace(data, signal=replace(data.signal, candidates=()))
        return data

    with pytest.raises(ValueError, match="domain decision"):
        run(market_input=conflicting_signal)

    def conflicting_tick(phase, day):
        data = market(phase, day)
        if data.signal is not None:
            candidate = replace(data.signal.candidates[0], tick_group=TickGroup.TOPIX500)
            return replace(data, signal=replace(data.signal, candidates=(candidate,)))
        return data

    with pytest.raises(ValueError, match="tick groups disagree"):
        run(market_input=conflicting_tick)


def test_valuation_input_is_shared_with_session_and_result():
    calls = {}

    def changing_mark(phase, day):
        key = (phase, day)
        calls[key] = calls.get(key, 0) + 1
        data = market(phase, day)
        if phase is Phase.AFTER_CLOSE and day == DAYS[1] and calls[key] > 1:
            return replace(data, mark_prices={SYMBOL: Decimal("200")})
        return data

    result = run(market_input=changing_mark, allow_d1_take_profit=False)
    assert calls[(Phase.AFTER_CLOSE, DAYS[1])] == 1
    assert result.daily_equity[-1].equity < Decimal("300000")


def test_split_adjusts_quantity_and_previous_close_for_valuation():
    split_bounds = {SYMBOL: (Decimal("40"), Decimal("65"))}
    split_bar = replace(make_bar(SYMBOL, DAYS[2], "50"), adj_factor=Decimal("0.5"))
    days = (*replay_days(), ReplayDay(DAYS[2], {SYMBOL: split_bar}, GROUPS, split_bounds, False, None))

    def split_market(phase, day):
        data = market(phase, day)
        bounds = split_bounds if day == DAYS[2] or (phase is Phase.EVENING and day == DAYS[1]) else BOUNDS
        mark = Decimal("50") if day == DAYS[2] else Decimal("100")
        return replace(data, price_limits=bounds, mark_prices={SYMBOL: mark})

    result = run(days=days, market_input=split_market, allow_d1_take_profit=False)
    position = result.final_state.broker.positions[0]
    assert position.quantity == 2 * result.final_state.broker.orders[0].intent.quantity
    assert result.daily_equity[-1].equity == result.daily_equity[-2].equity


def test_missing_close_uses_last_valid_mark():
    missing = make_bar(SYMBOL, DAYS[2], None, adj_factor=None)
    days = (*replay_days(), ReplayDay(DAYS[2], {SYMBOL: missing}, GROUPS, BOUNDS, False, None))
    result = run(days=days, allow_d1_take_profit=False)
    assert result.daily_equity[-1].equity == result.daily_equity[-2].equity
    assert result.open_trade_count == 1


def test_reverse_split_closing_all_shares_reports_cash_settlement_without_a_fill_price():
    action_bounds = {SYMBOL: (Decimal("150000"), Decimal("250000"))}
    action_bar = replace(make_bar(SYMBOL, DAYS[2], "200000"), adj_factor=Decimal("2000"))
    days = (*replay_days(), ReplayDay(DAYS[2], {SYMBOL: action_bar}, GROUPS, action_bounds, False, None))

    def action_market(phase, day):
        data = market(phase, day)
        bounds = action_bounds if day == DAYS[2] or (phase is Phase.EVENING and day == DAYS[1]) else BOUNDS
        mark = Decimal("200000") if day == DAYS[2] else Decimal("100")
        return replace(data, price_limits=bounds, mark_prices={SYMBOL: mark})

    result = run(days=days, market_input=action_market, allow_d1_take_profit=False)
    assert result.open_trade_count == 0
    assert result.trades[0].exit_reason is ExitReason.CORPORATE_ACTION_CASH
    assert result.trades[0].exit_price is None