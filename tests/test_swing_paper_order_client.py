from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction

import pytest

from src.application.swing.simulated_day import simulate_day
from src.application.swing.session_usecase import SwingSessionUseCase
from src.domain.swing.journal_replay import IntentDetails, IntentSnapshot
from src.domain.swing.models import Phase
from src.domain.swing.order_models import OrderStatus, OrderType, SendOutcome, Side
from src.domain.swing.paper_account_events import PaperLedger, apply_account_events
from src.domain.swing.tick_size import TickGroup
from src.infrastructure.paper.swing_paper_order_client import (
    PaperBrokerState, PaperPosition, PaperStage, SwingPaperOrderClient,
)
from src.infrastructure.paper.swing_paper_models import PaperOrder
from tests.swing_builders import SyntheticBusinessCalendar, code, make_bar, make_business_days
from tests.test_swing_session_usecase import Steps


DAYS = make_business_days(12)
SYMBOL = code(1)
GROUPS = {SYMBOL: TickGroup.STANDARD}
LIMITS = {SYMBOL: (Decimal("1"), Decimal("1000"))}


def intent(key, side, order_type, price, *, quantity=100, day=DAYS[0], expires=None):
    details = IntentDetails(order_type, Decimal(price), day, expires or day, Phase.PRE_OPEN,
                            datetime(2030, 1, 1, tzinfo=timezone.utc))
    return IntentSnapshot(key, SYMBOL, side, quantity, OrderStatus.INTENT_SAVED, details)


def client(state=None):
    return SwingPaperOrderClient(state or PaperBrokerState(Decimal("20000")), fee_rate=Decimal("0.00105"))


def simulate(broker, stage, day, bar, **kwargs):
    broker.simulate(stage=stage, day=day, bars={SYMBOL: bar}, business_days=DAYS,
                    tick_groups=GROUPS, price_limits=LIMITS, **kwargs)


def test_deterministic_buy_and_same_day_sell_with_fees():
    broker = client()
    result = broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    assert result.outcome is SendOutcome.ACCEPTED
    bar = replace(make_bar(SYMBOL, DAYS[0], "100"), high=Decimal("105"))
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    assert broker.snapshot().cash == Decimal("9989.50000")
    assert broker.snapshot().positions[0].target_price == Decimal("103")
    sell = intent("sell", Side.SELL, OrderType.LIMIT, "103", expires=DAYS[8])
    assert broker.send(sell).outcome is SendOutcome.ACCEPTED
    simulate(broker, PaperStage.INTRADAY, DAYS[0], bar)
    assert broker.snapshot().positions == ()
    assert broker.snapshot().cash == Decimal("20278.68500")
    assert [order.status for order in broker.snapshot().orders] == [OrderStatus.FILLED, OrderStatus.FILLED]
    restored = client(broker.snapshot())
    simulate(restored, PaperStage.INTRADAY, DAYS[0], bar)
    assert restored.snapshot() == broker.snapshot()


def test_rejects_insufficient_funds_or_shares_and_missing_bars_are_atomic():
    broker = client(PaperBrokerState(Decimal("999")))
    assert broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100")).outcome is SendOutcome.REJECTED
    assert broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "100")).outcome is SendOutcome.REJECTED
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: make_bar(SYMBOL, DAYS[0], "100")},
                       tick_groups=GROUPS, price_limits=LIMITS)
    original = broker.snapshot()
    with pytest.raises(ValueError, match="bar"):
        broker.simulate(stage=PaperStage.OPEN, day=DAYS[0], bars={}, business_days=DAYS, tick_groups=GROUPS)
    assert broker.snapshot() == original


def test_normal_paper_broker_rejects_research_exit_order_and_state():
    broker = client(PaperBrokerState(
        Decimal("0"), positions=(PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),),
    ))
    simulated = intent("research", Side.SELL, OrderType.REPLAY_RESEARCH_EXIT, "103.01")
    with pytest.raises(ValueError, match="requires replay policy"):
        broker.send(simulated)
    assert not broker.snapshot().orders
    with pytest.raises(ValueError, match="invalid paper state"):
        client(replace(broker.snapshot(), orders=(PaperOrder("paper-00000001", simulated),),
                       next_order_number=2))


def test_reverse_split_expires_order_and_credits_fraction_only_at_close():
    state = PaperBrokerState(
        Decimal("0"), positions=(PaperPosition(SYMBOL, 101, DAYS[0], Decimal("100"), Decimal("103")),),
    )
    broker = client(state)
    sell = intent("sell", Side.SELL, OrderType.LIMIT, "103", quantity=101, expires=DAYS[8])
    broker.send(sell)
    bar = replace(make_bar(SYMBOL, DAYS[1], "201"), adj_factor=Decimal("2"))
    assert broker.prepare_day(day=DAYS[1], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS) == frozenset()
    assert broker.snapshot().orders[0].status is OrderStatus.EXPIRED
    assert broker.snapshot().positions[0].quantity == 50
    assert broker.snapshot().cash == 0
    before = broker.snapshot()
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    assert broker.snapshot() == before
    simulate(broker, PaperStage.OPEN, DAYS[1], bar)
    simulate(broker, PaperStage.INTRADAY, DAYS[1], bar)
    simulate(broker, PaperStage.CLOSE, DAYS[1], bar)
    assert broker.snapshot().cash == Decimal("100")
    ledger = apply_account_events(
        PaperLedger(Decimal("0"), {SYMBOL: 101}), broker.snapshot().account_events,
    )
    assert ledger.cash == Decimal("100")
    assert ledger.positions == {SYMBOL: 50}
    assert ledger.applied_sequence == 2
    simulate(broker, PaperStage.CLOSE, DAYS[1], bar)
    assert broker.snapshot().cash == Decimal("100")


def test_reverse_split_without_close_holds_symbol():
    state = PaperBrokerState(Decimal("0"), positions=(
        PaperPosition(SYMBOL, 101, DAYS[0], Decimal("100"), Decimal("103")),
    ))
    broker = client(state)
    bar = replace(make_bar(SYMBOL, DAYS[1], None), adj_factor=Decimal("2"))
    assert broker.prepare_day(day=DAYS[1], bars={SYMBOL: bar}, tick_groups=GROUPS,
                              price_limits=LIMITS) == frozenset({SYMBOL})
    assert broker.snapshot().positions[0].quantity == 101
    assert broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "103", day=DAYS[1])).outcome is SendOutcome.REJECTED


def test_fraction_hold_reaches_real_session_before_planning():
    broker = client(PaperBrokerState(Decimal("0"), positions=(
        PaperPosition(SYMBOL, 101, DAYS[0], Decimal("100"), Decimal("103")),
    )))
    bar = replace(make_bar(SYMBOL, DAYS[1], None), adj_factor=Decimal("2"))
    steps = Steps()
    steps.exits = []
    steps.results = steps.results * 4
    simulate_day(day=DAYS[1], today=DAYS[1], broker=broker,
                 session=SwingSessionUseCase(steps, lambda _: None),
                 bars={SYMBOL: bar}, business_days=DAYS, calendar=SyntheticBusinessCalendar(), tick_groups=GROUPS,
                 price_limits=LIMITS, checkpoint=lambda: None)
    assert SYMBOL in steps.state.manual_symbols
    assert "plan-entries" not in steps.events


def test_missing_bar_holds_working_order_without_blocking_other_fills():
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    other = code(2)
    other_position = replace(position, symbol=other)
    broker = client(PaperBrokerState(Decimal("0"), positions=(position, other_position)))
    broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "103"))
    broker.send(replace(intent("other", Side.SELL, OrderType.LIMIT, "103"), symbol=other))
    broker = client(replace(broker.snapshot(), manual_symbols=frozenset({SYMBOL})))
    bar = replace(make_bar(other, DAYS[0], "100"), high=Decimal("105"))
    bars = {other: bar}
    groups = {other: TickGroup.STANDARD}
    limits = {other: LIMITS[SYMBOL]}
    broker.prepare_day(day=DAYS[0], bars=bars, tick_groups=groups, price_limits=limits)
    assert (SYMBOL, DAYS[0]) in broker.snapshot().unverified_action_days
    for stage in PaperStage:
        broker.simulate(stage=stage, day=DAYS[0], bars=bars, business_days=DAYS,
                        tick_groups=groups, price_limits=limits)
    assert broker.snapshot().orders[0].status is OrderStatus.WORKING
    assert broker.snapshot().orders[1].status is OrderStatus.FILLED
    broker = client(replace(broker.snapshot(), manual_symbols=frozenset()))
    assert broker.send(intent("new", Side.SELL, OrderType.LIMIT, "103")).outcome is SendOutcome.REJECTED
    with pytest.raises(ValueError, match="manual intervention"):
        broker.cancel(broker.snapshot().orders[0].order_id)
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "100")},
                       tick_groups=GROUPS, price_limits=LIMITS)
    assert SYMBOL in broker.snapshot().manual_symbols
    broker.simulate(stage=PaperStage.OPEN, day=DAYS[1], bars={}, business_days=DAYS, tick_groups={})
    assert broker.snapshot().orders[0].status is OrderStatus.WORKING


def test_action_expired_buy_cannot_be_chased_even_after_restore():
    broker = client()
    broker.send(intent("old", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100", day=DAYS[1]))
    bar = replace(make_bar(SYMBOL, DAYS[1], "201"), adj_factor=Decimal("2"))
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    broker = client(broker.snapshot())
    assert broker.snapshot().orders[0].status is OrderStatus.EXPIRED
    assert broker.send(intent("new", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "201",
                              day=DAYS[1])).outcome is SendOutcome.REJECTED


def test_new_action_day_order_after_preparation_can_fill():
    broker = client()
    bar = replace(make_bar(SYMBOL, DAYS[0], "100"), adj_factor=Decimal("2"))
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    assert broker.send(intent("new", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100")).outcome is SendOutcome.ACCEPTED
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    assert broker.snapshot().orders[0].status is OrderStatus.FILLED


def test_expired_yesterday_sell_does_not_reserve_next_day():
    broker = client(PaperBrokerState(
        Decimal("0"), positions=(PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),),
    ))
    broker.send(intent("old", Side.SELL, OrderType.LIMIT, "103", expires=DAYS[8]))
    assert broker.send(intent("early", Side.SELL, OrderType.FUNARI_AFTERNOON, "103",
                              day=DAYS[9])).outcome is SendOutcome.REJECTED
    bar = make_bar(SYMBOL, DAYS[9], "100")
    broker.prepare_day(day=DAYS[9], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    assert broker.snapshot().orders[0].status is OrderStatus.EXPIRED
    assert broker.send(intent("new", Side.SELL, OrderType.FUNARI_AFTERNOON, "103",
                              day=DAYS[9])).outcome is SendOutcome.ACCEPTED


def test_new_order_after_preparation_rejects_invalid_adjustment_factor():
    broker = client()
    broker.prepare_day(day=DAYS[0], bars={}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.send(intent("new", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    bar = replace(make_bar(SYMBOL, DAYS[0], "100"), adj_factor=Decimal("0"))
    before = broker.snapshot()
    with pytest.raises(ValueError, match="adjustment factor"):
        simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    assert broker.snapshot() == before


def test_replaying_open_does_not_fill_order_created_after_open():
    state = PaperBrokerState(
        Decimal("0"), positions=(PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),),
    )
    broker = client(state)
    bar = make_bar(SYMBOL, DAYS[1], "110")
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[1], bar)
    broker.send(intent("late-sell", Side.SELL, OrderType.LIMIT, "103", day=DAYS[1], expires=DAYS[8]))
    simulate(broker, PaperStage.OPEN, DAYS[1], bar)
    assert broker.snapshot().orders[0].status is OrderStatus.WORKING


def test_normal_day_and_catchup_use_same_broker_without_retroactive_orders():
    class Session:
        def __init__(self, broker):
            self.broker = broker
            self.missed = []

        def run_phase(self, phase, day):
            if phase is Phase.AFTER_OPEN and self.broker.snapshot().positions:
                if not any(order.intent.intent_id == "sell" for order in self.broker.snapshot().orders):
                    self.broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "103", expires=DAYS[8]))

        def record_missed_day(self, day):
            self.missed.append(day)

        def hold_symbols(self, symbols):
            raise AssertionError("unexpected manual symbol")

        def held_symbols(self):
            return frozenset()

        def record_catchup_close(self, day):
            pass

        def validate_simulation_day(self, day):
            pass

        def is_valuation_recorded(self, day):
            return True

    bar = replace(make_bar(SYMBOL, DAYS[0], "100"), high=Decimal("105"))
    normal = client()
    normal.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    normal_session = Session(normal)
    simulate_day(day=DAYS[0], today=DAYS[0], broker=normal, session=normal_session,
                 bars={SYMBOL: bar}, business_days=DAYS, calendar=SyntheticBusinessCalendar(), tick_groups=GROUPS,
                 price_limits=LIMITS, checkpoint=lambda: None)
    assert normal.snapshot().positions == ()

    catchup = client()
    catchup.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    catchup_session = Session(catchup)
    simulate_day(day=DAYS[0], today=DAYS[1], broker=catchup, session=catchup_session,
                 bars={SYMBOL: bar}, business_days=DAYS, calendar=SyntheticBusinessCalendar(), tick_groups=GROUPS,
                 price_limits=LIMITS, checkpoint=lambda: None)
    assert catchup_session.missed == [DAYS[0]]
    assert catchup.snapshot().positions[0].quantity == 100
    assert len(catchup.snapshot().orders) == 1


def test_shadow_survives_actual_exit_and_does_not_change_account():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    bar = replace(make_bar(SYMBOL, DAYS[0], "100"), high=Decimal("105"))
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "103", expires=DAYS[8]))
    simulate(broker, PaperStage.INTRADAY, DAYS[0], bar)
    simulate(broker, PaperStage.CLOSE, DAYS[0], bar)
    assert broker.snapshot().positions == ()
    assert len(broker.snapshot().shadow_positions) == 1
    assert broker.snapshot().trades[0].closed_on == DAYS[0]
    assert broker.snapshot().trades[0].assumption_dependent
    assert broker.snapshot().trades[0].proceeds == Decimal("10300") * Decimal("0.99895")
    assert broker.comparisons().incomplete_trade_ids == ("buy",)
    cash = broker.snapshot().cash

    next_bar = make_bar(SYMBOL, DAYS[1], "105")
    broker = client(broker.snapshot())
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: next_bar}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], next_bar)
    assert broker.snapshot().cash == cash
    assert broker.snapshot().shadow_positions == ()
    assert broker.snapshot().shadow_results[0].proceeds == Decimal("10500") * Decimal("0.99895")
    comparison = broker.comparisons()
    assert comparison.incomplete_trade_ids == ()
    assert comparison.completed[0].shadow_return > comparison.completed[0].actual_return
    assert comparison.completed[0].actual_return == (
        Fraction(Decimal("10300") * Decimal("0.99895"))
        / Fraction(Decimal("10000") * Decimal("1.00105")) - 1
    )


def test_fraction_proceeds_are_added_once_to_actual_and_shadow_trade():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100", quantity=101))
    first = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: first}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[0], first)
    second = replace(make_bar(SYMBOL, DAYS[1], "201"), adj_factor=Decimal("2"))
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: second}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], second)
    assert broker.snapshot().trades[0].proceeds == Decimal("100")
    third = make_bar(SYMBOL, DAYS[2], "210")
    broker.prepare_day(day=DAYS[2], bars={SYMBOL: third}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "206", quantity=50, day=DAYS[2]))
    for stage in PaperStage:
        simulate(broker, stage, DAYS[2], third)
    actual = broker.snapshot().trades[0]
    shadow = broker.snapshot().shadow_results[0]
    assert actual.proceeds == shadow.proceeds == Decimal("10500") * Decimal("0.99895") + Decimal("100")
    assert actual.closed_on == shadow.closed_on == DAYS[2]
    ledger = apply_account_events(PaperLedger(Decimal("20000"), {}), broker.snapshot().account_events)
    assert ledger.cash == broker.snapshot().cash
    assert ledger.positions == {}
    assert apply_account_events(ledger, broker.snapshot().account_events) == ledger


def test_catchup_advances_shadow_and_marks_delayed_actual_exit():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    for index in range(10):
        bar = make_bar(SYMBOL, DAYS[index], "105" if index == 9 else "100")
        broker.prepare_day(day=DAYS[index], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
        if index == 9:
            broker.record_missed_day(DAYS[index])
        for stage in PaperStage:
            simulate(broker, stage, DAYS[index], bar)
    assert broker.snapshot().shadow_results[0].closed_on == DAYS[9]
    assert broker.snapshot().positions[0].quantity == 100
    assert broker.comparisons().incomplete_trade_ids == ("buy",)

    bar = make_bar(SYMBOL, DAYS[10], "110")
    broker.prepare_day(day=DAYS[10], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.send(intent("late-sell", Side.SELL, OrderType.FUNARI_AFTERNOON, "103", day=DAYS[10]))
    for stage in PaperStage:
        simulate(broker, stage, DAYS[10], bar)
    assert broker.comparisons().completed[0].operational_miss
    assert broker.snapshot().trades[0].closed_on == DAYS[10]


def test_working_sell_filled_during_catchup_is_not_marked_missed():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    first = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: first}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], first)
    broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "103", expires=DAYS[8]))
    simulate(broker, PaperStage.INTRADAY, DAYS[0], first)
    simulate(broker, PaperStage.CLOSE, DAYS[0], first)
    second = make_bar(SYMBOL, DAYS[1], "105")
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: second}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.record_missed_day(DAYS[1])
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], second)
    assert broker.comparisons().completed[0].operational_miss is False


def test_missed_buy_day_exit_opportunity_is_marked():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    first = replace(make_bar(SYMBOL, DAYS[0], "100"), high=Decimal("105"))
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: first}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.record_missed_day(DAYS[0])
    for stage in PaperStage:
        simulate(broker, stage, DAYS[0], first)
    assert broker.snapshot().trades[0].operational_miss


def test_unresolved_manual_action_marks_missed_exit_as_unassessed():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100", quantity=101))
    first = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: first}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[0], first)
    split = replace(make_bar(SYMBOL, DAYS[1], None), adj_factor=Decimal("2"))
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: split}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], split)
    trade = broker.snapshot().trades[0]
    assert not trade.operational_miss
    assert trade.unassessed_missed_days == frozenset({DAYS[1]})


def test_actual_split_approximation_is_retained_after_shadow_exit():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    for index, price in ((0, "100"), (1, "105")):
        bar = make_bar(SYMBOL, DAYS[index], price)
        broker.prepare_day(day=DAYS[index], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
        for stage in PaperStage:
            simulate(broker, stage, DAYS[index], bar)
    assert not broker.snapshot().shadow_results[0].factor_approximated
    split = replace(make_bar(SYMBOL, DAYS[2], "10"), adj_factor=Decimal("0.09090909090909091"))
    broker.prepare_day(day=DAYS[2], bars={SYMBOL: split}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.send(intent("sell", Side.SELL, OrderType.LIMIT, "10", quantity=1100, day=DAYS[2]))
    for stage in PaperStage:
        simulate(broker, stage, DAYS[2], split)
    assert broker.comparisons().completed[0].factor_approximated


def test_shadow_arithmetic_failure_does_not_cancel_real_close_fill():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    first = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: first}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[0], first)
    state = broker.snapshot()
    shadow = replace(state.shadow_positions[0], entry_price=Decimal("1." + "1" * 110))
    broker = client(replace(state, shadow_positions=(shadow,)))
    split = replace(make_bar(SYMBOL, DAYS[1], "100"), adj_factor=Decimal("0.5"))
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: split}, tick_groups=GROUPS, price_limits=LIMITS)
    broker.send(intent("sell", Side.SELL, OrderType.CLOSE_AFTERNOON, "0", quantity=200, day=DAYS[1]))
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], split)
    assert broker.snapshot().positions == ()
    assert broker.snapshot().trades[0].closed_on == DAYS[1]
    assert broker.snapshot().shadow_gaps[0].reason == "SHADOW_ARITHMETIC_ERROR"
    assert (DAYS[1], PaperStage.CLOSE) in broker.snapshot().processed_stages


def test_missing_shadow_data_is_recorded_and_recovered_without_account_changes():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    bar = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    simulate(broker, PaperStage.INTRADAY, DAYS[0], bar)
    broker.simulate(stage=PaperStage.CLOSE, day=DAYS[0], bars={}, business_days=DAYS,
                    tick_groups=GROUPS, price_limits=LIMITS)
    before = broker.snapshot()
    assert before.shadow_gaps[0].reason == "MARKET_DATA_MISSING"
    broker = client(before)
    next_bar = make_bar(SYMBOL, DAYS[1], "105")
    broker.prepare_day(day=DAYS[1], bars={SYMBOL: next_bar}, tick_groups=GROUPS, price_limits=LIMITS)
    for stage in PaperStage:
        simulate(broker, stage, DAYS[1], next_bar)
    before = broker.snapshot()
    with pytest.raises(ValueError, match="earliest"):
        broker.recover_shadow_day(trade_id="buy", bar=next_bar, business_days=DAYS,
                                  tick_group=TickGroup.STANDARD, price_limits=LIMITS[SYMBOL])
    broker.recover_shadow_day(trade_id="buy", bar=bar, business_days=DAYS,
                              tick_group=TickGroup.STANDARD, price_limits=LIMITS[SYMBOL])
    assert broker.snapshot().shadow_gaps[0].day == DAYS[1]
    assert broker.snapshot().shadow_gaps[0].reason == "SHADOW_CATCHUP_REQUIRED"
    assert broker.snapshot().shadow_positions[0].last_processed_day == DAYS[0]
    broker.recover_shadow_day(trade_id="buy", bar=next_bar, business_days=DAYS,
                              tick_group=TickGroup.STANDARD, price_limits=LIMITS[SYMBOL])
    assert broker.snapshot().shadow_gaps == ()
    assert broker.snapshot().shadow_results[0].closed_on == DAYS[1]
    assert broker.snapshot().cash == before.cash
    assert broker.snapshot().positions == before.positions
    assert broker.snapshot().orders == before.orders


def test_missing_shadow_calendar_is_recorded_without_affecting_real_account():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    bar = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    simulate(broker, PaperStage.INTRADAY, DAYS[0], bar)
    before = broker.snapshot()
    broker.simulate(stage=PaperStage.CLOSE, day=DAYS[0], bars={SYMBOL: bar}, business_days=DAYS[1:],
                    tick_groups=GROUPS, price_limits=LIMITS)
    after = broker.snapshot()
    assert after.shadow_gaps[0].reason == "SHADOW_CALENDAR_INVALID"
    assert after.cash == before.cash
    assert after.positions == before.positions
    assert after.orders == before.orders
    broker.recover_shadow_day(trade_id="buy", bar=bar, business_days=DAYS,
                              tick_group=TickGroup.STANDARD, price_limits=LIMITS[SYMBOL])
    assert broker.snapshot().shadow_gaps == ()


def test_restore_rejects_missing_or_mismatched_shadow_trade():
    broker = client()
    broker.send(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"))
    bar = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    state = broker.snapshot()
    with pytest.raises(ValueError, match="shadow trades"):
        client(replace(state, shadow_positions=()))
    mismatched = replace(state.shadow_positions[0], entry_cost=Decimal("1"))
    with pytest.raises(ValueError, match="trade tracking"):
        client(replace(state, shadow_positions=(mismatched,)))
