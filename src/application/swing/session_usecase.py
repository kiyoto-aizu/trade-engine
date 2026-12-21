"""各フェーズの照合・決済・新規買付を順序づける。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date

from src.application.swing.ports import SwingSessionStepsPort
from src.application.swing.steps.settlement import reconcile_with_retries
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase
from src.domain.swing.order_models import Side
from src.domain.swing.safety import Operation, stop_reason


class SwingSessionUseCase:
    def __init__(self, steps: SwingSessionStepsPort, sleep: Callable[[float], None]) -> None:
        self._steps = steps
        self._sleep = sleep

    def _cancel_buys(self, day: date) -> None:
        for order_id, symbol in self._steps.working_buy_orders():
            if stop_reason(self._steps.stop_state(), symbol, Operation.CANCEL_BUY) is None:
                self._steps.cancel_buy(order_id, symbol, day)

    def _dispatch(self, intents: Sequence[IntentSnapshot], side: Side) -> None:
        operation = Operation.SUBMIT_BUY if side is Side.BUY else Operation.SUBMIT_SELL
        for intent in intents:
            if intent.side is not side:
                raise ValueError("planner returned an order on the wrong side")
            if stop_reason(self._steps.stop_state(), intent.symbol, operation) is None:
                self._steps.dispatch(intent)

    def record_missed_day(self, day: date) -> None:
        self._steps.record_missed_day(day)

    def hold_symbols(self, symbols: frozenset[str]) -> None:
        if symbols:
            self._steps.hold_symbols(symbols)

    def held_symbols(self) -> frozenset[str]:
        return self._steps.stop_state().manual_symbols

    def validate_simulation_day(self, day: date) -> None:
        self._steps.validate_simulation_day(day)

    def is_valuation_recorded(self, day: date) -> bool:
        return self._steps.is_valuation_recorded(day)

    def record_catchup_close(self, day: date) -> None:
        if self._steps.stop_state().is_frozen:
            return
        mismatch = reconcile_with_retries(lambda: self._steps.reconcile(day), self._sleep)
        if mismatch.freeze:
            self._steps.freeze()
            return
        if mismatch.manual_symbols:
            self._steps.hold_symbols(mismatch.manual_symbols)
        if not self._steps.stop_state().is_frozen:
            self._steps.finish_catchup_day(day)

    def run_phase(self, phase: Phase, day: date) -> None:
        if not isinstance(phase, Phase):
            raise ValueError("invalid session phase")
        initial_stop = self._steps.stop_state()
        if initial_stop.is_frozen:
            return
        emergency_cancel_only = phase is Phase.PRE_OPEN and initial_stop.is_emergency_stop
        if not emergency_cancel_only:
            self._steps.validate_phase(phase, day)
        mismatch = reconcile_with_retries(lambda: self._steps.reconcile(day), self._sleep)
        if mismatch.freeze:
            self._steps.freeze()
            return
        if mismatch.manual_symbols:
            self._steps.hold_symbols(mismatch.manual_symbols)
        state = self._steps.stop_state()
        if state.is_frozen:
            return
        if state.is_emergency_stop or emergency_cancel_only:
            if phase is Phase.PRE_OPEN:
                self._cancel_buys(day)
            self._steps.finish_phase(phase, day)
            return
        if phase in {Phase.EVENING, Phase.PRE_OPEN, Phase.AFTER_OPEN, Phase.PRE_CLOSE}:
            self._dispatch(self._steps.plan_exits(phase, day), Side.SELL)
        state = self._steps.stop_state()
        if phase in {Phase.EVENING, Phase.PRE_OPEN} and not (
            state.is_frozen or state.is_emergency_stop or state.is_halt_new_entries or state.manual_symbols
        ):
            self._dispatch(self._steps.plan_entries(phase, day), Side.BUY)
        if self._steps.stop_state().is_frozen:
            return
        if phase is Phase.PRE_OPEN and self._steps.stop_state().is_emergency_stop:
            self._cancel_buys(day)
        self._steps.finish_phase(phase, day)
