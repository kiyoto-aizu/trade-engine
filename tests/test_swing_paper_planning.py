from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.application.swing.paper_session_models import PaperPhaseInput, PaperRiskLimits, PaperSessionState
from src.application.swing.steps.paper_planning import plan_paper_entries, plan_paper_exits
from src.application.swing.steps.paper_safety import check_paper_order
from src.domain.swing.models import (
    Candidate, Phase, ReasonCode, SignalDecision, SignalMode, WindowSum,
)
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.paper_account_events import PaperLedger
from src.domain.swing.safety import StopState
from src.domain.swing.tick_size import TickGroup
from tests.swing_builders import code, make_business_days
from tests.test_swing_paper_order_client import client, intent
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, PaperPosition


DAYS = make_business_days(12)
SYMBOL = code(1)
FEE = Decimal("0.00105")
LIMITS = PaperRiskLimits(3, 3, Decimal("200000"), 4, 20)


def market():
    candidate = Candidate(
        SYMBOL, Decimal("100"), Decimal("100"), WindowSum(Decimal("2500"), 25),
        WindowSum(Decimal("1200000000"), 20), 60, -0.1, "TOPIX Small 1", TickGroup.STANDARD,
    )
    signal = SignalDecision(DAYS[0], SignalMode.PRODUCTION, "f2-v1", None, 1, None, True,
                            (candidate,), (), 0)
    return PaperPhaseInput(
        DAYS, {SYMBOL: TickGroup.STANDARD}, {SYMBOL: (Decimal("80"), Decimal("130"))},
        {SYMBOL: Decimal("100")}, signal, datetime(2030, 1, 7, tzinfo=timezone.utc),
    )


def test_entry_plan_uses_reconciled_ledger_and_does_not_chase_prior_order():
    broker = client(PaperBrokerState(Decimal("300000")))
    state = PaperSessionState(PaperLedger(Decimal("300000"), {}), Decimal("300000"))
    planned, skipped = plan_paper_entries(
        state, broker.snapshot(), phase=Phase.EVENING, day=DAYS[0], market=market(),
        limits=LIMITS, fee_rate=FEE, make_id=lambda: "entry",
    )
    assert len(planned) == 1 and not skipped
    prior = replace(intent("old", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100", day=DAYS[1]),
                    status=OrderStatus.EXPIRED)
    planned, _ = plan_paper_entries(
        replace(state, intents=(prior,)), broker.snapshot(), phase=Phase.EVENING, day=DAYS[0],
        market=market(), limits=LIMITS, fee_rate=FEE, make_id=lambda: "entry",
    )
    assert planned == ()


def test_stale_signal_is_not_used_for_new_entry():
    broker = client(PaperBrokerState(Decimal("300000")))
    state = PaperSessionState(PaperLedger(Decimal("300000"), {}), Decimal("300000"))
    planned, skipped = plan_paper_entries(
        state, broker.snapshot(), phase=Phase.PRE_OPEN, day=DAYS[2], market=market(),
        limits=LIMITS, fee_rate=FEE, make_id=lambda: "entry",
    )
    assert planned == ()
    assert skipped == (("", ReasonCode.NO_TRADE_DATA_MISSING),)


def test_paper_rejects_research_signal_mode_and_unapproved_parameter_version():
    broker = client(PaperBrokerState(Decimal("300000")))
    state = PaperSessionState(PaperLedger(Decimal("300000"), {}), Decimal("300000"))
    data = market()
    data = replace(data, signal=replace(data.signal, mode=SignalMode.RESEARCH))
    with pytest.raises(ValueError, match="signal mode"):
        plan_paper_entries(
            state, broker.snapshot(), phase=Phase.EVENING, day=DAYS[0], market=data,
            limits=LIMITS, fee_rate=FEE, make_id=lambda: "entry",
        )
    data = replace(data, signal=replace(data.signal, mode=SignalMode.PRODUCTION, params_version="unapproved"))
    with pytest.raises(ValueError, match="parameter version"):
        plan_paper_entries(
            state, broker.snapshot(), phase=Phase.EVENING, day=DAYS[0], market=data,
            limits=LIMITS, fee_rate=FEE, make_id=lambda: "entry",
        )


def test_research_exit_safety_requires_explicit_replay_and_enforces_holdings():
    state = PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("20000"))
    simulated = intent("research", Side.SELL, OrderType.REPLAY_RESEARCH_EXIT, "103.01", quantity=100)
    assert check_paper_order(simulated, state, market(), LIMITS).reason is ReasonCode.LIMIT_VIOLATION
    assert check_paper_order(simulated, state, market(), LIMITS, allow_replay_exit=True).reason is None
    oversized = replace(simulated, quantity=200)
    assert check_paper_order(oversized, state, market(), LIMITS, allow_replay_exit=True).reason is ReasonCode.MANUAL_REQUIRED
    buy = replace(simulated, side=Side.BUY)
    assert check_paper_order(buy, state, market(), LIMITS, allow_replay_exit=True).reason is ReasonCode.LIMIT_VIOLATION


def test_missing_candidate_market_data_does_not_consume_available_slot():
    broker = client(PaperBrokerState(Decimal("300000")))
    state = PaperSessionState(PaperLedger(Decimal("300000"), {}), Decimal("300000"))
    data = market()
    other = code(2)
    candidate = replace(data.signal.candidates[0], code=other)
    data = replace(
        data, signal=replace(data.signal, candidates=(data.signal.candidates[0], candidate)),
        tick_groups={other: TickGroup.STANDARD}, price_limits={other: (Decimal("80"), Decimal("130"))},
    )
    planned, skipped = plan_paper_entries(
        state, broker.snapshot(), phase=Phase.EVENING, day=DAYS[0], market=data,
        limits=replace(LIMITS, max_positions=1), fee_rate=FEE, make_id=lambda: "entry",
    )
    assert [item.symbol for item in planned] == [other]
    assert (SYMBOL, ReasonCode.NO_TRADE_DATA_MISSING) in skipped


def test_missing_signal_or_held_symbol_does_not_block_other_exits():
    other = code(2)
    state = PaperSessionState(
        PaperLedger(Decimal("0"), {SYMBOL: 100, other: 100}), Decimal("20000"),
        stop=StopState(manual_symbols=frozenset({SYMBOL})),
    )
    account = client(PaperBrokerState(Decimal("0"), positions=(
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),
        PaperPosition(other, 100, DAYS[0], Decimal("100"), Decimal("103")),
    ))).snapshot()
    data = replace(
        market(), signal=None, tick_groups={other: TickGroup.STANDARD},
        price_limits={other: (Decimal("80"), Decimal("130"))},
    )
    planned, _, _ = plan_paper_exits(state, account, phase=Phase.PRE_OPEN, day=DAYS[1],
                                     market=data, make_id=lambda: "sell")
    assert len(planned) == 1 and planned[0].symbol == other


def test_exit_target_is_rounded_to_current_tick_group():
    state = PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("123750"))
    account = client(PaperBrokerState(Decimal("0"), positions=(
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("1200"), Decimal("1237.5")),
    ))).snapshot()
    data = replace(market(), price_limits={SYMBOL: (Decimal("1000"), Decimal("1500"))})
    planned, skipped, manual = plan_paper_exits(
        state, account, phase=Phase.PRE_OPEN, day=DAYS[1], market=data, make_id=lambda: "sell",
    )
    assert planned[0].details.price == Decimal("1238")
    assert skipped == () and not manual


def test_invalid_symbol_limits_hold_only_that_symbol():
    other = code(2)
    state = PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100, other: 100}), Decimal("20000"))
    account = client(PaperBrokerState(Decimal("0"), positions=(
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),
        PaperPosition(other, 100, DAYS[0], Decimal("100"), Decimal("103")),
    ))).snapshot()
    data = replace(
        market(), tick_groups={SYMBOL: TickGroup.STANDARD, other: TickGroup.STANDARD},
        price_limits={SYMBOL: (Decimal("80.5"), Decimal("130")), other: (Decimal("80"), Decimal("130"))},
    )
    planned, skipped, manual = plan_paper_exits(
        state, account, phase=Phase.PRE_OPEN, day=DAYS[1], market=data, make_id=lambda: "sell",
    )
    assert [item.symbol for item in planned] == [other]
    assert manual == frozenset({SYMBOL})
    assert (SYMBOL, ReasonCode.MANUAL_REQUIRED) in skipped
