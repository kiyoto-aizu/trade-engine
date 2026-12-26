import ast
import os
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src.application.swing.composition import PaperRuntimeSnapshot, compose_paper, compose_replay
from src.application.swing.paper_session_models import PaperSessionState
from src.application.swing.simulated_day import simulate_day
from src.application.swing.steps.order_dispatch import DispatchFrozen
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import OrderStatus, OrderType, PaperStage, SendOutcome, SendResult, Side
from src.domain.swing.order_reject_reasons import RejectCategory
from src.domain.swing.paper_account_events import PaperLedger
from src.domain.swing.safety import StopState, TradingMode
from src.infrastructure.paper.swing_paper_order_client import PaperBrokerState, PaperPosition
from tests.swing_builders import SyntheticBusinessCalendar, make_bar
from tests.test_swing_paper_order_client import intent
from tests.test_swing_paper_planning import DAYS, FEE, LIMITS, SYMBOL, market


class Journal:
    def __init__(self):
        self.records = []

    def append(self, item, event, order_id=None):
        self.records.append((item, event, order_id))
        return len(self.records)


def arguments(saved=None):
    numbers = iter(range(100))
    snapshots = [] if saved is None else saved
    return dict(
        mode=TradingMode.PAPER, state_mode=TradingMode.PAPER, enable_live_ordering=False,
        is_demo=True, cli_live=False, legacy_live=False,
        state=PaperRuntimeSnapshot(PaperBrokerState(Decimal("300000")),
                                   PaperSessionState(PaperLedger(Decimal("300000"), {}), Decimal("300000")),
                                   TradingMode.PAPER),
        fee_rate=FEE, market_input=lambda phase, day: market(), limits=LIMITS, journal=Journal(),
        calendar=SyntheticBusinessCalendar(),
        make_id=lambda: f"intent-{next(numbers)}", save=snapshots.append,
        external_stop=StopState, sleep=lambda _: None,
    )


def completed_broker_day(state, day):
    return replace(
        state, prepared_days=state.prepared_days | {day},
        processed_stages=state.processed_stages | {(day, stage) for stage in PaperStage},
    )


def prepare_buy_day(composition, day):
    composition.broker.prepare_day(
        day=day, bars={SYMBOL: make_bar(SYMBOL, day, "100")},
        tick_groups=market().tick_groups, price_limits=market().price_limits,
    )


def test_paper_composition_uses_only_in_memory_broker():
    composition = compose_paper(**arguments())
    assert composition.broker.snapshot().cash == Decimal("300000")


@pytest.mark.parametrize("option", ["replay_exit_planner", "replay_exit_policy"])
def test_replay_exit_requires_planner_and_policy_together(option):
    args = arguments()
    replay_args = {key: args[key] for key in ("state", "fee_rate", "market_input", "limits", "calendar", "make_id")}
    replay_args[option] = lambda *values: None
    with pytest.raises(ValueError, match="configured together"):
        compose_replay(**replay_args)


def test_paper_composition_rejects_research_replay_session_state():
    args = arguments()
    replay_intent = intent("research", Side.SELL, OrderType.REPLAY_RESEARCH_EXIT, "103.01")
    session = replace(args["state"].session, intents=(replay_intent,))
    args["state"] = replace(args["state"], session=session)
    with pytest.raises(ValueError, match="research replay state"):
        compose_paper(**args)


def test_paper_composition_does_not_accept_replay_policy():
    with pytest.raises(TypeError, match="replay_exit_policy"):
        compose_paper(**arguments(), replay_exit_policy=lambda *values: None)


def test_paper_composition_import_does_not_load_config_or_market_store():
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH") if key in os.environ}
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; import src.application.swing.composition; "
         "assert 'src.config.config' not in sys.modules; "
         "assert 'src.infrastructure.market_data.jquants_canonical_store' not in sys.modules"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_live_guard_fails_before_creating_steps():
    args = arguments()
    args.update(mode=TradingMode.LIVE, state_mode=TradingMode.LIVE, enable_live_ordering=True,
                is_demo=False, cli_live=True, legacy_live=False,
                state=replace(args["state"], mode=TradingMode.LIVE))
    with pytest.raises(NotImplementedError):
        compose_paper(**args)


def test_snapshot_mode_cannot_be_overridden_by_call_arguments():
    args = arguments()
    args["state"] = replace(args["state"], mode=TradingMode.LIVE)
    with pytest.raises(ValueError, match="state metadata"):
        compose_paper(**args)


def test_composed_paper_executes_and_reconciles_a_synthetic_day():
    snapshots = []
    composition = compose_paper(**arguments(snapshots))
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert len(composition.broker.snapshot().orders) == 1
    bar = make_bar(SYMBOL, DAYS[1], "100")
    bar = replace(bar, high=Decimal("105"))
    simulate_day(
        day=DAYS[1], today=DAYS[1], broker=composition.broker, session=composition.session,
        bars={SYMBOL: bar}, business_days=DAYS, calendar=SyntheticBusinessCalendar(), tick_groups=market().tick_groups,
        price_limits=market().price_limits, checkpoint=composition.checkpoint,
    )
    assert composition.broker.snapshot().positions == ()
    assert len(composition.broker.snapshot().trades) == 1
    assert composition.steps.snapshot().ledger.cash == composition.broker.snapshot().cash
    assert composition.steps.snapshot().ledger.positions == {}
    assert len(composition.broker.snapshot().shadow_positions) == 1
    assert snapshots[-1].broker == composition.broker.snapshot()
    assert snapshots[-1].session == composition.steps.snapshot()


def test_stop_during_send_reservation_prevents_order_and_releases_count():
    args = arguments()
    stopped = [False]
    saved = []

    def save(snapshot):
        saved.append(snapshot)
        if snapshot.session.reserved_sends:
            stopped[0] = True

    args["save"] = save
    args["external_stop"] = lambda: StopState(is_emergency_stop=stopped[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert composition.broker.snapshot().orders == ()
    assert composition.steps.snapshot().intents[0].status is OrderStatus.NOT_SENT
    assert composition.steps.snapshot().send_counts == ()
    assert composition.steps.snapshot().reserved_sends == frozenset()


def test_failed_post_send_checkpoint_restores_paper_without_duplicate():
    snapshots = []
    args = arguments()

    def save(snapshot):
        if snapshot.broker.orders:
            raise OSError("synthetic checkpoint failure")
        snapshots.append(snapshot)

    args["save"] = save
    composition = compose_paper(**args)
    with pytest.raises(DispatchFrozen):
        composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert snapshots[-1].broker.orders == ()
    assert snapshots[-1].session.reserved_sends
    assert composition.steps.stop_state().is_frozen

    restored_snapshots = []
    args["state"] = snapshots[-1]
    args["save"] = restored_snapshots.append
    restored = compose_paper(**args)
    restored.broker.prepare_day(day=DAYS[1], bars={}, tick_groups={}, price_limits={})
    restored.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert len(restored.broker.snapshot().orders) == 1
    assert len(restored.steps.snapshot().send_counts) == 1
    assert restored.steps.snapshot().send_counts[0].count == 1
    assert restored.steps.snapshot().reserved_sends == frozenset()


def test_unexpected_checkpoint_failure_freezes_without_sending():
    args = arguments()

    def save(snapshot):
        raise ValueError("synthetic serialization failure")

    args["save"] = save
    composition = compose_paper(**args)
    with pytest.raises(ValueError, match="serialization"):
        composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert composition.steps.stop_state().is_frozen
    assert composition.broker.snapshot().orders == ()


def test_journal_failure_persists_freeze_across_restart():
    snapshots = []
    args = arguments(snapshots)

    class FailedJournal:
        def append(self, item, event, order_id=None):
            raise OSError("synthetic journal failure")

    args["journal"] = FailedJournal()
    composition = compose_paper(**args)
    with pytest.raises(DispatchFrozen, match="journal"):
        composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert snapshots[-1].session.stop.is_frozen
    args["state"] = snapshots[-1]
    restored = compose_paper(**args)
    restored.session.run_phase(Phase.EVENING, DAYS[0])
    assert restored.broker.snapshot().orders == ()


def test_freeze_save_failure_preserves_original_journal_error():
    args = arguments()

    class FailedJournal:
        def append(self, item, event, order_id=None):
            raise OSError("synthetic journal failure")

    def save(snapshot):
        if snapshot.session.stop.is_frozen:
            raise OSError("synthetic freeze persistence failure")

    args["journal"] = FailedJournal()
    args["save"] = save
    composition = compose_paper(**args)
    with pytest.raises(DispatchFrozen, match="journal") as caught:
        composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert any("freeze persistence failure" in note for note in caught.value.__notes__)
    assert composition.steps.stop_state().is_frozen


def test_failed_checkpoint_retries_snapshot_when_already_frozen():
    snapshots = []
    args = arguments()
    session = args["state"].session
    args["state"] = replace(args["state"], session=replace(
        session, stop=replace(session.stop, is_frozen=True),
    ))
    calls = []

    def save(snapshot):
        calls.append(snapshot)
        if len(calls) == 1:
            raise OSError("synthetic checkpoint failure")
        snapshots.append(snapshot)

    args["save"] = save
    composition = compose_paper(**args)
    with pytest.raises(DispatchFrozen, match="state write"):
        composition.steps.hold_symbols(frozenset({SYMBOL}))
    assert snapshots[-1].session.stop.is_frozen
    assert SYMBOL in snapshots[-1].session.stop.manual_symbols


def test_emergency_cancels_existing_buy_and_records_both_sends():
    args = arguments()
    emergency = [False]
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    prepare_buy_day(composition, DAYS[1])
    emergency[0] = True
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert composition.broker.snapshot().orders[0].status is OrderStatus.CANCELLED
    assert composition.steps.snapshot().intents[0].status is OrderStatus.CANCELLED
    assert composition.steps.snapshot().send_counts[0].count == 2
    assert composition.steps.snapshot().pending_cancels == ()


def test_emergency_cancel_does_not_depend_on_calendar_read():
    args = arguments()
    emergency = [False]
    fail_calendar = [False]

    class Calendar(SyntheticBusinessCalendar):
        def categories(self, start, end):
            if fail_calendar[0]:
                raise OSError("synthetic calendar outage")
            return super().categories(start, end)

    args["calendar"] = Calendar()
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    emergency[0] = True
    fail_calendar[0] = True
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert composition.broker.snapshot().orders[0].status is OrderStatus.CANCELLED


def test_clearing_emergency_mid_phase_does_not_allow_unprepared_orders():
    args = arguments()
    calls = [0]

    def stop():
        calls[0] += 1
        return StopState(is_emergency_stop=calls[0] == 1)

    args["external_stop"] = stop
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert composition.broker.snapshot().orders == ()


def test_emergency_cannot_cancel_buy_before_missed_day_is_simulated():
    args = arguments()
    emergency = [False]
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    emergency[0] = True
    with pytest.raises(ValueError, match="catch-up before cancellation"):
        composition.session.run_phase(Phase.PRE_OPEN, DAYS[2])
    assert composition.broker.snapshot().orders[0].status is OrderStatus.WORKING
    simulate_day(
        day=DAYS[1], today=DAYS[2], broker=composition.broker, session=composition.session,
        bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "120")}, business_days=DAYS,
        calendar=SyntheticBusinessCalendar(), tick_groups=market().tick_groups,
        price_limits=market().price_limits, checkpoint=composition.checkpoint,
    )
    assert composition.broker.snapshot().orders[0].status is OrderStatus.EXPIRED


def test_emergency_cannot_cancel_before_order_creation_day():
    args = arguments()
    emergency = [False]
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    emergency[0] = True
    with pytest.raises(ValueError, match="cancellation day is out of order"):
        composition.session.run_phase(Phase.PRE_OPEN, DAYS[0] - timedelta(days=1))
    assert composition.broker.snapshot().orders[0].status is OrderStatus.WORKING


def test_emergency_cannot_cancel_evening_order_at_same_days_preopen():
    args = arguments()
    emergency = [False]
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    emergency[0] = True
    with pytest.raises(ValueError, match="cancellation phase is out of order"):
        composition.session.run_phase(Phase.PRE_OPEN, DAYS[0])
    assert composition.broker.snapshot().orders[0].status is OrderStatus.WORKING


def test_freeze_during_cancel_reservation_prevents_cancel():
    args = arguments()
    emergency = [False]
    frozen = [False]

    def save(snapshot):
        if snapshot.session.pending_cancels:
            frozen[0] = True

    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0], is_frozen=frozen[0])
    args["save"] = save
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    prepare_buy_day(composition, DAYS[1])
    emergency[0] = True
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert composition.broker.snapshot().orders[0].status is OrderStatus.WORKING
    assert composition.steps.snapshot().send_counts[0].count == 1
    assert composition.steps.snapshot().pending_cancels == ()


def test_replaying_completed_day_does_not_send_orders_after_stop_is_cleared():
    args = arguments()
    stopped = [True]
    args["external_stop"] = lambda: StopState(is_emergency_stop=stopped[0])
    composition = compose_paper(**args)
    kwargs = dict(
        day=DAYS[1], today=DAYS[1], broker=composition.broker, session=composition.session,
        bars={}, business_days=DAYS, calendar=SyntheticBusinessCalendar(), tick_groups=market().tick_groups,
        price_limits=market().price_limits, checkpoint=composition.checkpoint,
    )
    simulate_day(**kwargs)
    stopped[0] = False
    simulate_day(**kwargs)
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert composition.broker.snapshot().orders == ()


def test_catchup_day_rejects_later_direct_order_phase():
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")),
        TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), signal=None)
    composition = compose_paper(**args)
    simulate_day(
        day=DAYS[1], today=DAYS[2], broker=composition.broker, session=composition.session,
        bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "100")}, business_days=DAYS,
        calendar=SyntheticBusinessCalendar(), tick_groups=market().tick_groups,
        price_limits=market().price_limits, checkpoint=composition.checkpoint,
    )
    with pytest.raises(ValueError, match="missed"):
        composition.session.run_phase(Phase.EVENING, DAYS[1])
    assert composition.broker.snapshot().orders == ()


def test_expired_buy_releases_unsent_cancel_reservation_on_restart():
    args = arguments()
    saved = []
    emergency = [False]

    def save(snapshot):
        saved.append(snapshot)
        if snapshot.session.pending_cancels:
            raise OSError("synthetic crash after reservation")

    args["save"] = save
    args["external_stop"] = lambda: StopState(is_emergency_stop=emergency[0])
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    prepare_buy_day(composition, DAYS[1])
    emergency[0] = True
    with pytest.raises(DispatchFrozen):
        composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert saved[-1].session.stop.is_frozen
    args["state"] = replace(
        saved[-1], session=replace(saved[-1].session, stop=replace(saved[-1].session.stop, is_frozen=False)),
    )
    args["save"] = lambda snapshot: None
    restored = compose_paper(**args)
    simulate_day(
        day=DAYS[1], today=DAYS[2], broker=restored.broker, session=restored.session,
        bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "120")}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
        tick_groups=market().tick_groups, price_limits=market().price_limits, checkpoint=restored.checkpoint,
    )
    assert restored.broker.snapshot().orders[0].status is OrderStatus.EXPIRED
    assert restored.steps.snapshot().pending_cancels == ()
    assert restored.steps.snapshot().send_counts[0].count == 1
    assert not restored.steps.stop_state().is_frozen


def test_missing_signal_and_entry_halt_do_not_block_d10_exit():
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")), TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), signal=None)
    args["external_stop"] = lambda: StopState(is_halt_new_entries=True)
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[8])
    order = composition.broker.snapshot().orders[0]
    assert order.intent.side is Side.SELL
    assert order.intent.details.target_day == DAYS[9]


def test_invalid_exit_input_holds_one_symbol_and_sends_other_exit():
    args = arguments()
    other = "SYNTHETIC-OTHER"
    positions = (
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),
        PaperPosition(other, 100, DAYS[0], Decimal("100"), Decimal("103")),
    )
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=positions),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100, other: 100}), Decimal("20000")),
        TradingMode.PAPER,
    )
    data = market()
    args["market_input"] = lambda phase, day: replace(
        data, signal=None, tick_groups={symbol: data.tick_groups[SYMBOL] for symbol in (SYMBOL, other)},
        price_limits={SYMBOL: (Decimal("80.5"), Decimal("130")), other: data.price_limits[SYMBOL]},
    )
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert SYMBOL in composition.steps.stop_state().manual_symbols
    assert [order.intent.symbol for order in composition.broker.snapshot().orders] == [other]


def test_drawdown_threshold_halts_entries_at_exact_boundary():
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        completed_broker_day(PaperBrokerState(Decimal("0"), positions=(position,)), DAYS[1]),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("20000")), TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), mark_prices={SYMBOL: Decimal("150")})
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[1])
    assert composition.steps.stop_state().is_halt_new_entries
    assert composition.steps.snapshot().peak_equity == Decimal("20000")


@pytest.mark.parametrize(
    ("peak", "catchup_price", "expected_peak", "halt"),
    [(Decimal("50000"), Decimal("300"), Decimal("50000"), True),
     (Decimal("20000"), Decimal("300"), Decimal("30000"), False)],
)
def test_catchup_close_updates_drawdown_without_submitting_orders(peak, catchup_price, expected_peak, halt):
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), peak), TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), mark_prices={SYMBOL: catchup_price})
    composition = compose_paper(**args)
    simulate_day(
        day=DAYS[1], today=DAYS[2], broker=composition.broker, session=composition.session,
        bars={SYMBOL: make_bar(SYMBOL, DAYS[1], "300")}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
        tick_groups=market().tick_groups, price_limits={SYMBOL: (Decimal("80"), Decimal("400"))},
        checkpoint=composition.checkpoint,
    )
    assert composition.broker.snapshot().orders == ()
    assert composition.steps.snapshot().peak_equity == expected_peak
    assert composition.steps.stop_state().is_halt_new_entries is halt


@pytest.mark.parametrize("manual", [False, True])
def test_unreliable_valuation_halts_entries_without_updating_peak(manual):
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    stop = StopState(manual_symbols=frozenset({SYMBOL}) if manual else frozenset())
    args["state"] = PaperRuntimeSnapshot(
        completed_broker_day(PaperBrokerState(Decimal("0"), positions=(position,)), DAYS[1]),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("20000"), stop=stop),
        TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(
        market(), mark_prices={SYMBOL: Decimal("300")} if manual else {},
    )
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[1])
    state = composition.steps.snapshot()
    assert state.peak_equity == Decimal("20000")
    assert state.stop.is_halt_new_entries
    assert state.pending_valuations[0].day == DAYS[1]
    assert DAYS[1] not in state.valued_days
    assert state.skipped[-1][-1] is (
        ReasonCode.MANUAL_REQUIRED if manual else ReasonCode.NO_TRADE_DATA_MISSING
    )


def test_missing_historical_price_recovers_peak_in_order_after_restart():
    args = arguments()
    snapshots = []
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        completed_broker_day(PaperBrokerState(Decimal("0"), positions=(position,)), DAYS[1]),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")), TradingMode.PAPER,
    )
    args["save"] = snapshots.append
    prices = {}
    args["market_input"] = lambda phase, day: replace(market(), mark_prices=prices.get(day, {}))
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[1])
    assert composition.steps.snapshot().pending_valuations
    prices[DAYS[1]] = {SYMBOL: Decimal("200")}
    prices[DAYS[2]] = {SYMBOL: Decimal("140")}
    args["state"] = replace(snapshots[-1], broker=completed_broker_day(snapshots[-1].broker, DAYS[2]))
    restored = compose_paper(**args)
    restored.session.run_phase(Phase.AFTER_CLOSE, DAYS[2])
    assert restored.steps.snapshot().peak_equity == Decimal("20000")
    assert restored.steps.snapshot().valued_days == frozenset({DAYS[1], DAYS[2]})
    assert not restored.steps.snapshot().pending_valuations
    assert restored.steps.stop_state().is_halt_new_entries


def test_unresolved_valuation_does_not_block_other_symbol_exit():
    args = arguments()
    other = "SYNTHETIC-OTHER"
    positions = (
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),
        PaperPosition(other, 100, DAYS[0], Decimal("100"), Decimal("103")),
    )
    args["state"] = PaperRuntimeSnapshot(
        completed_broker_day(PaperBrokerState(Decimal("0"), positions=positions), DAYS[8]),
        PaperSessionState(
            PaperLedger(Decimal("0"), {SYMBOL: 100, other: 100}), Decimal("20000"),
            stop=StopState(manual_symbols=frozenset({SYMBOL})),
        ), TradingMode.PAPER,
    )
    data = market()
    args["market_input"] = lambda phase, day: replace(
        data, signal=None, tick_groups={other: data.tick_groups[SYMBOL]},
        price_limits={other: data.price_limits[SYMBOL]}, mark_prices={other: Decimal("100")},
    )
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[8])
    assert composition.steps.snapshot().pending_valuations
    composition.broker.prepare_day(
        day=DAYS[9], bars={symbol: make_bar(symbol, DAYS[9], "100") for symbol in (SYMBOL, other)},
        tick_groups={symbol: data.tick_groups[SYMBOL] for symbol in (SYMBOL, other)},
        price_limits={symbol: data.price_limits[SYMBOL] for symbol in (SYMBOL, other)},
    )
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[9])
    assert [order.intent.symbol for order in composition.broker.snapshot().orders] == [other]


def test_missing_bar_for_held_symbol_does_not_block_other_exit():
    args = arguments()
    other = "SYNTHETIC-OTHER"
    positions = (
        PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103")),
        PaperPosition(other, 100, DAYS[0], Decimal("100"), Decimal("103")),
    )
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=positions),
        PaperSessionState(
            PaperLedger(Decimal("0"), {SYMBOL: 100, other: 100}), Decimal("20000"),
            stop=StopState(manual_symbols=frozenset({SYMBOL})),
        ), TradingMode.PAPER,
    )
    data = market()
    args["market_input"] = lambda phase, day: replace(
        data, signal=None, tick_groups={other: data.tick_groups[SYMBOL]},
        price_limits={other: data.price_limits[SYMBOL]}, mark_prices={other: Decimal("100")},
    )
    composition = compose_paper(**args)
    simulate_day(
        day=DAYS[9], today=DAYS[9], broker=composition.broker, session=composition.session,
        bars={other: make_bar(other, DAYS[9], "100")}, business_days=DAYS,
        calendar=SyntheticBusinessCalendar(), tick_groups={other: data.tick_groups[SYMBOL]},
        price_limits={other: data.price_limits[SYMBOL]}, checkpoint=composition.checkpoint,
    )
    broker = composition.broker.snapshot()
    assert {position.symbol for position in broker.positions} == {SYMBOL}
    assert (SYMBOL, DAYS[9]) in broker.unverified_action_days
    assert SYMBOL in broker.manual_symbols
    assert any(order.intent.symbol == other and order.status is OrderStatus.FILLED for order in broker.orders)


def test_past_simulation_rejected_before_broker_or_checkpoint_changes():
    args = arguments()
    saved = []
    args["save"] = saved.append
    args["state"] = replace(args["state"], broker=completed_broker_day(args["state"].broker, DAYS[2]))
    composition = compose_paper(**args)
    composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[2])
    before = composition.broker.snapshot()
    count = len(saved)
    with pytest.raises(ValueError, match="out of order"):
        simulate_day(
            day=DAYS[1], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
            tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
        )
    assert composition.broker.snapshot() == before
    assert len(saved) == count


def test_started_later_day_rejects_earlier_day_before_preparation():
    args = arguments()
    composition = compose_paper(**args)
    composition.broker.prepare_day(day=DAYS[2], bars={}, tick_groups={}, price_limits={})
    before = composition.broker.snapshot()
    with pytest.raises(ValueError, match="out of order"):
        simulate_day(
            day=DAYS[1], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
            tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
        )
    assert composition.broker.snapshot() == before


def test_valuation_input_failure_persists_pending_entry_before_restart():
    args = arguments()
    snapshots = []
    args["save"] = snapshots.append
    args["state"] = replace(args["state"], broker=completed_broker_day(args["state"].broker, DAYS[1]))

    def failed_input(phase, day):
        raise OSError("synthetic market failure")

    args["market_input"] = failed_input
    composition = compose_paper(**args)
    with pytest.raises(OSError, match="market failure"):
        composition.session.run_phase(Phase.AFTER_CLOSE, DAYS[1])
    assert snapshots[-1].session.pending_valuations[0].day == DAYS[1]
    args["state"] = snapshots[-1]
    args["market_input"] = lambda phase, day: market()
    restored = compose_paper(**args)
    assert restored.steps.stop_state().is_halt_new_entries
    restored.broker.prepare_day(day=DAYS[2], bars={}, tick_groups={}, price_limits={})
    restored.session.run_phase(Phase.PRE_OPEN, DAYS[2])
    assert restored.broker.snapshot().orders == ()


def test_next_simulation_requires_interrupted_day_valuation():
    args = arguments()
    composition = compose_paper(**args)
    composition.broker.prepare_day(day=DAYS[1], bars={}, tick_groups={}, price_limits={})
    before = composition.broker.snapshot()
    with pytest.raises(ValueError, match="previous paper day"):
        simulate_day(
            day=DAYS[2], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
            tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
        )
    assert composition.broker.snapshot() == before


def test_missing_intermediate_business_day_is_rejected_before_broker_changes():
    args = arguments()
    composition = compose_paper(**args)
    kwargs = dict(
        broker=composition.broker, session=composition.session, bars={}, business_days=DAYS,
        calendar=SyntheticBusinessCalendar(),
        tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
    )
    simulate_day(day=DAYS[0], today=DAYS[0], **kwargs)
    before = composition.broker.snapshot()
    with pytest.raises(ValueError, match="missing business day"):
        simulate_day(day=DAYS[2], today=DAYS[2], **kwargs)
    assert composition.broker.snapshot() == before


def test_incomplete_business_day_list_is_rejected_against_calendar():
    args = arguments()
    composition = compose_paper(**args)
    with pytest.raises(ValueError, match="calendar mismatch"):
        simulate_day(
            day=DAYS[2], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={}, business_days=(DAYS[0], DAYS[2]), calendar=SyntheticBusinessCalendar(),
            tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
        )
    assert composition.broker.snapshot().prepared_days == frozenset()


def test_evening_phase_cannot_skip_unprocessed_days():
    args = arguments()
    composition = compose_paper(**args)
    simulate_day(
        day=DAYS[0], today=DAYS[0], broker=composition.broker, session=composition.session,
        bars={}, business_days=DAYS, calendar=SyntheticBusinessCalendar(),
        tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
    )
    with pytest.raises(ValueError, match="prepared day"):
        composition.session.run_phase(Phase.EVENING, DAYS[2])
    assert composition.broker.snapshot().orders == ()


def test_initial_evening_cannot_skip_to_a_later_unprepared_evening():
    composition = compose_paper(**arguments())
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    before = composition.broker.snapshot()
    with pytest.raises(ValueError, match="requires a prepared day"):
        composition.session.run_phase(Phase.EVENING, DAYS[2])
    assert composition.broker.snapshot() == before


def test_initial_evening_cannot_skip_the_first_simulation_day():
    composition = compose_paper(**arguments())
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    before = composition.broker.snapshot()
    with pytest.raises(ValueError, match="calendar mismatch"):
        simulate_day(
            day=DAYS[2], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={SYMBOL: make_bar(SYMBOL, DAYS[2], "100")}, business_days=DAYS,
            calendar=SyntheticBusinessCalendar(), tick_groups=market().tick_groups,
            price_limits=market().price_limits, checkpoint=composition.checkpoint,
        )
    assert composition.broker.snapshot() == before


@pytest.mark.parametrize("phase", [Phase.AFTER_OPEN, Phase.PRE_CLOSE, Phase.AFTER_CLOSE])
def test_phase_cannot_run_before_its_required_broker_stage(phase):
    composition = compose_paper(**arguments())
    with pytest.raises(ValueError, match="preceding stage"):
        composition.session.run_phase(phase, DAYS[1])
    assert composition.steps.snapshot().valued_days == frozenset()


def test_business_calendar_must_include_position_entry_day():
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")), TradingMode.PAPER,
    )
    composition = compose_paper(**args)
    with pytest.raises(ValueError, match="lacks position history"):
        simulate_day(
            day=DAYS[2], today=DAYS[2], broker=composition.broker, session=composition.session,
            bars={}, business_days=DAYS[1:], calendar=SyntheticBusinessCalendar(),
            tick_groups={}, price_limits={}, checkpoint=composition.checkpoint,
        )
    assert not composition.broker.snapshot().prepared_days


def test_holiday_initial_phase_does_not_persist_start_day():
    args = arguments()
    snapshots = []
    args["save"] = snapshots.append
    composition = compose_paper(**args)
    with pytest.raises(ValueError, match="calendar mismatch"):
        composition.session.run_phase(Phase.EVENING, DAYS[0] - timedelta(days=1))
    assert composition.steps.snapshot().initial_phase_day is None
    assert snapshots == []


def test_exit_planning_calendar_requires_position_entry_day():
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")), TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), business_days=DAYS[1:], signal=None)
    composition = compose_paper(**args)
    with pytest.raises(ValueError, match="lacks position history"):
        composition.session.run_phase(Phase.EVENING, DAYS[8])
    assert composition.broker.snapshot().orders == ()


@pytest.mark.parametrize("category,held", [
    (RejectCategory.OTHER, True),
    (RejectCategory.INSUFFICIENT_QUANTITY, False),
])
def test_sell_rejection_counts_distinct_phases_only(monkeypatch, category, held):
    args = arguments()
    position = PaperPosition(SYMBOL, 100, DAYS[0], Decimal("100"), Decimal("103"))
    args["state"] = PaperRuntimeSnapshot(
        PaperBrokerState(Decimal("0"), positions=(position,)),
        PaperSessionState(PaperLedger(Decimal("0"), {SYMBOL: 100}), Decimal("10000")), TradingMode.PAPER,
    )
    args["market_input"] = lambda phase, day: replace(market(), signal=None)
    composition = compose_paper(**args)
    monkeypatch.setattr(composition.broker, "send", lambda item: SendResult(
        SendOutcome.REJECTED, reject_category=category,
    ))
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    composition.session.run_phase(Phase.EVENING, DAYS[0])
    assert SYMBOL not in composition.steps.stop_state().manual_symbols
    prepare_buy_day(composition, DAYS[1])
    composition.session.run_phase(Phase.PRE_OPEN, DAYS[1])
    assert (SYMBOL in composition.steps.stop_state().manual_symbols) is held
    assert len(composition.steps.snapshot().sell_rejections) == (2 if held else 0)


def test_composition_does_not_import_live_order_modules():
    source = Path("src", "application", "swing", "composition.py").read_text(encoding="utf-8")
    imports = [node.module for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom)]
    assert all(not name or not name.startswith("src.infrastructure.kabu") for name in imports)
