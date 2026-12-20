from dataclasses import replace
from datetime import date

from src.application.swing.session_usecase import SwingSessionUseCase
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase
from src.domain.swing.order_models import OrderStatus, Side
from src.domain.swing.reconciliation import ReconciliationMismatch
from src.domain.swing.safety import StopState

DAY = date(2030, 1, 7)


def plan(symbol, side):
    return IntentSnapshot(symbol, symbol, side, 100, OrderStatus.PLANNED)


class Steps:
    def validate_phase(self, phase, day):
        pass

    def __init__(self):
        self.state = StopState()
        self.events = []
        self.results = [ReconciliationMismatch(False, frozenset())]
        self.exits = [plan("A", Side.SELL)]
        self.entries = [plan("B", Side.BUY)]
        self.buys = []
        self.stop_after_first = False

    def stop_state(self):
        return self.state

    def reconcile(self, day):
        self.events.append("reconcile")
        return self.results.pop(0)

    def freeze(self):
        self.state = replace(self.state, is_frozen=True)
        self.events.append("freeze")

    def hold_symbols(self, symbols):
        self.state = replace(self.state, manual_symbols=self.state.manual_symbols | symbols)
        self.events.append("hold")

    def working_buy_orders(self):
        return self.buys

    def cancel_buy(self, order_id, symbol, day):
        self.events.append(("cancel", symbol))

    def plan_exits(self, phase, day):
        self.events.append("plan-exits")
        return self.exits

    def plan_entries(self, phase, day):
        self.events.append("plan-entries")
        return self.entries

    def dispatch(self, intent):
        self.events.append(("dispatch", intent.symbol))
        if self.stop_after_first:
            self.state = replace(self.state, is_emergency_stop=True)

    def finish_phase(self, phase, day):
        self.events.append("finish")

    def record_missed_day(self, day):
        self.events.append(("missed", day))

    def finish_catchup_day(self, day):
        self.events.append(("catchup-close", day))

    def validate_simulation_day(self, day):
        pass

    def is_valuation_recorded(self, day):
        return True


def test_missed_day_is_recorded_without_running_a_phase():
    steps = Steps()
    SwingSessionUseCase(steps, lambda _: None).record_missed_day(DAY)
    assert steps.events == [("missed", DAY)]


def test_evening_plans_exits_before_entries():
    steps = Steps()
    SwingSessionUseCase(steps, lambda _: None).run_phase(Phase.EVENING, DAY)
    assert steps.events == [
        "reconcile", "plan-exits", ("dispatch", "A"), "plan-entries", ("dispatch", "B"), "finish",
    ]


def test_manual_hold_blocks_buy_but_not_other_symbol_exit():
    steps = Steps()
    steps.results = [ReconciliationMismatch(False, frozenset({"B"}))] * 3
    waits = []
    SwingSessionUseCase(steps, waits.append).run_phase(Phase.EVENING, DAY)
    assert waits == [30.0, 30.0]
    assert ("dispatch", "A") in steps.events
    assert "plan-entries" not in steps.events


def test_freeze_and_mid_phase_emergency_stop_sending():
    steps = Steps()
    steps.results = [ReconciliationMismatch(True, frozenset())] * 3
    SwingSessionUseCase(steps, lambda _: None).run_phase(Phase.PRE_OPEN, DAY)
    assert steps.events[-1] == "freeze"
    assert "plan-exits" not in steps.events

    steps = Steps()
    steps.exits.append(plan("C", Side.SELL))
    steps.stop_after_first = True
    SwingSessionUseCase(steps, lambda _: None).run_phase(Phase.EVENING, DAY)
    assert ("dispatch", "A") in steps.events
    assert ("dispatch", "C") not in steps.events
    assert "plan-entries" not in steps.events


def test_emergency_cancels_only_nonheld_buy_orders():
    steps = Steps()
    steps.state = StopState(is_emergency_stop=True, manual_symbols=frozenset({"A"}))
    steps.buys = [("one", "A"), ("two", "B")]
    SwingSessionUseCase(steps, lambda _: None).run_phase(Phase.PRE_OPEN, DAY)
    assert ("cancel", "A") not in steps.events
    assert ("cancel", "B") in steps.events
    assert "plan-exits" not in steps.events


def test_emergency_during_pre_open_cancels_working_buys():
    steps = Steps()
    steps.buys = [("one", "B")]
    steps.stop_after_first = True
    SwingSessionUseCase(steps, lambda _: None).run_phase(Phase.PRE_OPEN, DAY)
    assert ("cancel", "B") in steps.events
