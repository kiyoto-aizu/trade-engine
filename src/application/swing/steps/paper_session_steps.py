"""ペーパー口座に対するフェーズ内の照合・計画・発注。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta, timezone
from decimal import Decimal
from typing import Iterator

from src.application.swing.calendar_validation import BusinessCalendarPort, validate_business_days
from src.application.swing.paper_session_models import (
    PaperPhaseInput, PaperRiskLimits, PaperSendCount, PaperSessionState,
)
from src.application.swing.paper_session_ports import (
    PaperAccountView, PaperExitPlanner, PaperPhaseInputProvider, PaperSessionBrokerPort, PaperSessionSave,
)
from src.application.swing.steps.order_dispatch import (
    DispatchFrozen, DispatchJournalPort, dispatch_intent,
)
from src.application.swing.steps.paper_planning import plan_paper_entries, plan_paper_exits, target_day
from src.application.swing.steps.paper_reconciliation import reconcile_paper_account
from src.application.swing.steps.paper_safety import (
    PaperGuard, record_paper_sell_result, send_counts, validate_paper_session_configuration,
)
from src.application.swing.steps.paper_valuation import mark_paper_equity, queue_paper_valuation, validate_valuation_day
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import OrderStatus, PaperStage, SendOutcome, SendResult, Side
from src.domain.swing.order_reject_reasons import RejectCategory
from src.domain.swing.reconciliation import ReconciliationMismatch
from src.domain.swing.safety import Operation, StopState, check_send_count, stop_reason


class PaperSessionSteps:
    def __init__(
        self, *, state: PaperSessionState, broker: PaperSessionBrokerPort, journal: DispatchJournalPort,
        market_input: PaperPhaseInputProvider, limits: PaperRiskLimits, fee_rate: Decimal,
        calendar: BusinessCalendarPort,
        make_id: Callable[[], str], save: PaperSessionSave, external_stop: Callable[[], StopState],
        entry_planner: Callable[
            [PaperSessionState, PaperAccountView, Phase, date, PaperPhaseInput],
            tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...]],
        ] | None = None,
        exit_planner: PaperExitPlanner | None = None,
    ) -> None:
        validate_paper_session_configuration(state, limits, fee_rate)
        self._state = state
        self._broker = broker
        self._journal = journal
        self._market_input = market_input
        self._calendar = calendar
        self.limits = limits
        self._fee_rate = fee_rate
        self._make_id = make_id
        self._save = save
        self._external_stop = external_stop
        self._entry_planner = entry_planner
        self._exit_planner = exit_planner
        self._market: PaperPhaseInput | None = None
        self._plan_day: date | None = None
        self._last_reject_category: RejectCategory | None = None

    def snapshot(self) -> PaperSessionState:
        return self._state

    def _freeze_after_failure(self, error: Exception) -> None:
        self._state = replace(self._state, stop=replace(self._state.stop, is_frozen=True))
        try:
            self._save(self._state)
        except Exception as save_error:
            error.add_note(f"Failed to persist frozen paper state: {type(save_error).__name__}: {save_error}")

    @contextmanager
    def _freeze_on_failure(self) -> Iterator[None]:
        try:
            yield
        except Exception as error:
            self._freeze_after_failure(error)
            raise

    def validate_phase(self, phase: Phase, day: date) -> None:
        if day in self._state.missed_days:
            raise ValueError("paper phase was missed and cannot be replayed")
        latest = self._broker.latest_prepared_day()
        if latest is None:
            if self._state.initial_phase_day is not None and self._state.initial_phase_day != day:
                raise ValueError("paper phase requires a prepared day")
        if latest is not None and latest != day:
            raise ValueError("paper phase does not match the prepared day")
        prerequisite = {
            Phase.AFTER_OPEN: PaperStage.OPEN, Phase.PRE_CLOSE: PaperStage.INTRADAY,
            Phase.AFTER_CLOSE: PaperStage.CLOSE,
        }.get(phase)
        if prerequisite is not None and not self._broker.is_stage_processed(day, prerequisite):
            raise ValueError("paper phase requires its preceding stage")
        if latest is None and phase is Phase.PRE_OPEN:
            raise ValueError("paper phase requires a prepared day")
        if latest is not None and phase is Phase.EVENING and (
            not self._broker.is_stage_processed(day, PaperStage.CLOSE) or not self.is_valuation_recorded(day)
        ):
            raise ValueError("paper evening requires a completed day")
        if latest is None and self._state.initial_phase_day is None:
            validate_business_days((day,), self._calendar)
            self._state = replace(self._state, initial_phase_day=day, initial_phase=phase)
            self.checkpoint()

    def checkpoint(self) -> None:
        try:
            self._save(self._state)
        except Exception as error:
            self._freeze_after_failure(error)
            if isinstance(error, OSError):
                raise DispatchFrozen("paper state write failed") from error
            raise

    def stop_state(self) -> StopState:
        with self._freeze_on_failure():
            try:
                outside = self._external_stop()
            except OSError as error:
                raise DispatchFrozen("paper stop state read failed") from error
        state = self._state.stop
        return StopState(
            state.is_frozen or outside.is_frozen, state.is_emergency_stop or outside.is_emergency_stop,
            state.is_halt_new_entries or outside.is_halt_new_entries or bool(self._state.pending_valuations),
            state.manual_symbols | outside.manual_symbols,
        )

    def freeze(self) -> None:
        self._state = replace(self._state, stop=replace(self._state.stop, is_frozen=True))
        self.checkpoint()

    def hold_symbols(self, symbols: frozenset[str]) -> None:
        self._state = replace(self._state, stop=replace(
            self._state.stop, manual_symbols=self._state.stop.manual_symbols | symbols,
        ))
        self.checkpoint()

    def halt_new_entries(self) -> None:
        self._state = replace(self._state, stop=replace(self._state.stop, is_halt_new_entries=True))
        self.checkpoint()

    def _change_count(self, day: date, symbol: str, amount: int) -> None:
        counts = {(item.day, item.symbol): item.count for item in self._state.send_counts}
        key = (day, symbol)
        count = counts.get(key, 0) + amount
        if count < 0:
            raise ValueError("paper send count cannot be negative")
        if count:
            counts[key] = count
        else:
            counts.pop(key, None)
        self._state = replace(self._state, send_counts=tuple(
            PaperSendCount(key_day, key_symbol, value)
            for (key_day, key_symbol), value in sorted(counts.items())
        ))

    def reserve_send(self, intent: IntentSnapshot) -> None:
        if intent.details is None or intent.intent_id in self._state.reserved_sends:
            raise ValueError("invalid paper send reservation")
        self._change_count(intent.details.target_day, intent.symbol, 1)
        self._state = replace(self._state, reserved_sends=self._state.reserved_sends | {intent.intent_id})
        self.checkpoint()

    def has_conflict(self, intent: IntentSnapshot) -> bool:
        return any(item.intent_id == intent.intent_id for item in self._state.intents)

    def save_intent(self, intent: IntentSnapshot) -> None:
        if intent.intent_id in self._state.reserved_sends and intent.status is not OrderStatus.INTENT_SAVED:
            if intent.status is OrderStatus.NOT_SENT:
                if intent.details is None:
                    raise ValueError("reserved paper intent lacks details")
                self._change_count(intent.details.target_day, intent.symbol, -1)
            self._state = replace(self._state, reserved_sends=self._state.reserved_sends - {intent.intent_id})
        intents = tuple(item for item in self._state.intents if item.intent_id != intent.intent_id) + (intent,)
        self._state = replace(self._state, intents=intents)
        if intent.side is Side.SELL and intent.status in {OrderStatus.WORKING, OrderStatus.REJECTED}:
            self._state = record_paper_sell_result(
                self._state, intent, self._last_reject_category, self._plan_day,
            )
        self.checkpoint()

    def send(self, intent: IntentSnapshot) -> SendResult:
        reply = self._broker.send(intent)
        self._last_reject_category = (
            (reply.reject_category or RejectCategory.OTHER) if reply.outcome is SendOutcome.REJECTED else None
        )
        return reply

    def reconcile(self, day: date) -> ReconciliationMismatch:
        with self._freeze_on_failure():
            validate_valuation_day(self._state, day)
            updated, mismatch = reconcile_paper_account(
                self._state, self._broker.snapshot(), day=day, journal=self._journal,
            )
            if not mismatch.freeze:
                self._state = updated
                for intent in self._state.intents:
                    if intent.intent_id in self._state.reserved_sends and intent.status is OrderStatus.NOT_SENT:
                        if intent.details is None:
                            raise ValueError("reserved paper intent lacks details")
                        self._change_count(intent.details.target_day, intent.symbol, -1)
                        self._state = replace(
                            self._state, reserved_sends=self._state.reserved_sends - {intent.intent_id},
                        )
                self._restore_cancels()
                self.checkpoint()
            return mismatch

    def _restore_cancels(self) -> None:
        orders = {order.order_id: order for order in self._broker.snapshot().orders}
        for order_id, day, symbol in self._state.pending_cancels:
            order = orders.get(order_id)
            if (
                order is None or order.intent.symbol != symbol or order.intent.side is not Side.BUY
                or order.status not in {
                    OrderStatus.WORKING, OrderStatus.EXPIRED, OrderStatus.FILLED,
                    OrderStatus.CLOSED_PARTIAL, OrderStatus.CANCELLED,
                }
            ):
                raise ValueError("invalid pending paper cancellation")
            self._change_count(day, symbol, -1)
        self._state = replace(self._state, pending_cancels=())

    def working_buy_orders(self) -> Sequence[tuple[str, str]]:
        return tuple(
            (order.order_id, order.intent.symbol) for order in self._broker.snapshot().orders
            if order.status is OrderStatus.WORKING and order.intent.side is Side.BUY
        )

    def cancel_buy(self, order_id: str, symbol: str, day: date) -> None:
        if day in self._state.missed_days:
            raise ValueError("paper phase was missed and cannot be replayed")
        order = next((item for item in self._broker.snapshot().orders if item.order_id == order_id), None)
        if order is None or order.intent.symbol != symbol or order.intent.side is not Side.BUY:
            raise ValueError("invalid paper buy cancellation")
        details = order.intent.details
        if details is None:
            raise ValueError("paper order lacks details")
        if details.saved_at.utcoffset() is None:
            raise ValueError("paper order timestamp lacks timezone")
        created_day = details.saved_at.astimezone(timezone(timedelta(hours=9))).date()
        latest = self._broker.latest_prepared_day()
        initial = self._state.initial_phase_day
        if day < created_day or (latest is not None and day < latest) or (initial is not None and day < initial):
            raise ValueError("paper cancellation day is out of order")
        if (
            (latest == day and self._broker.is_stage_processed(day, PaperStage.OPEN))
            or (details.planned_phase is Phase.EVENING and (day == created_day or day == initial))
        ):
            raise ValueError("paper cancellation phase is out of order")
        if details.target_day < day:
            raise ValueError("paper buy requires catch-up before cancellation")
        if stop_reason(self.stop_state(), symbol, Operation.CANCEL_BUY) is not None:
            return
        symbol_count, total_count = send_counts(self._state.send_counts, details.target_day, symbol)
        decision = check_send_count(
            operation=Operation.CANCEL_BUY, symbol_send_count=symbol_count, total_send_count=total_count,
            max_symbol_sends=self.limits.max_symbol_sends, max_total_sends=self.limits.max_total_sends,
        )
        if decision.is_manual_required:
            self.hold_symbols(frozenset({symbol}))
            return
        if decision.is_halt_new_entries:
            self.halt_new_entries()
        self._change_count(details.target_day, symbol, 1)
        self._state = replace(self._state, pending_cancels=(
            *self._state.pending_cancels, (order_id, details.target_day, symbol),
        ))
        self.checkpoint()
        if stop_reason(self.stop_state(), symbol, Operation.CANCEL_BUY) is not None:
            self._change_count(details.target_day, symbol, -1)
            self._state = replace(
                self._state, pending_cancels=tuple(item for item in self._state.pending_cancels
                                                  if item[0] != order_id),
            )
            self.checkpoint()
            return
        with self._freeze_on_failure():
            self._broker.cancel(order_id)
        self._state = replace(self._state, pending_cancels=())
        self.checkpoint()
        self.reconcile(day)

    def _plan(self, phase: Phase, day: date, *, entries: bool) -> Sequence[IntentSnapshot]:
        market = self._market_input(phase, day)
        validate_business_days(market.business_days, self._calendar)
        if not self._broker.required_history_days().issubset(market.business_days):
            raise ValueError("paper business calendar lacks position history")
        self._market = market
        self._plan_day = day
        following = {
            Phase.EVENING: PaperStage.OPEN, Phase.PRE_OPEN: PaperStage.OPEN,
            Phase.AFTER_OPEN: PaperStage.INTRADAY, Phase.PRE_CLOSE: PaperStage.CLOSE,
        }.get(phase)
        target = target_day(phase, day, market.business_days)
        if following is not None and self._broker.is_stage_processed(target, following):
            self._state = replace(self._state, skipped=(
                *self._state.skipped, (day, phase, "", ReasonCode.MISSED_PHASE),
            ))
            return ()
        if entries:
            latest = self._broker.latest_prepared_day()
            if latest is not None and latest < target and (
                not self._broker.is_stage_processed(latest, PaperStage.CLOSE)
                or not self.is_valuation_recorded(latest)
            ):
                self.halt_new_entries()
                self._state = replace(self._state, skipped=(
                    *self._state.skipped, (day, phase, "", ReasonCode.NO_TRADE_DATA_MISSING),
                ))
                return ()
            if self._entry_planner is None:
                intents, skipped = plan_paper_entries(
                    self._state, self._broker.snapshot(), phase=phase, day=day, market=market,
                    limits=self.limits, fee_rate=self._fee_rate, make_id=self._make_id,
                )
            else:
                intents, skipped = self._entry_planner(
                    self._state, self._broker.snapshot(), phase, day, market,
                )
        else:
            if self._exit_planner is None:
                intents, skipped, manual = plan_paper_exits(
                    self._state, self._broker.snapshot(), phase=phase, day=day, market=market,
                    make_id=self._make_id,
                )
            else:
                intents, skipped, manual = self._exit_planner(
                    self._state, self._broker.snapshot(), phase, day, market,
                )
            if manual:
                self.hold_symbols(manual)
        self._state = replace(self._state, skipped=(
            *self._state.skipped, *((day, phase, symbol, reason) for symbol, reason in skipped),
        ))
        return intents

    def plan_exits(self, phase: Phase, day: date) -> Sequence[IntentSnapshot]:
        return self._plan(phase, day, entries=False)

    def plan_entries(self, phase: Phase, day: date) -> Sequence[IntentSnapshot]:
        return self._plan(phase, day, entries=True)

    def dispatch(self, intent: IntentSnapshot) -> None:
        if self._market is None:
            raise ValueError("paper market input is missing")
        with self._freeze_on_failure():
            result = dispatch_intent(
                intent, state=self, journal=self._journal, client=self,
                guard=PaperGuard(self, self._market, allow_replay_exit=self._exit_planner is not None),
            )
        if result.stop_reason is not None and intent.details is not None:
            self._state = replace(self._state, skipped=(
                *self._state.skipped,
                (intent.details.target_day, intent.details.planned_phase, intent.symbol, result.stop_reason),
            ))
            self.checkpoint()

    def finish_phase(self, phase: Phase, day: date) -> None:
        with self._freeze_on_failure():
            if phase is Phase.AFTER_CLOSE:
                self._mark_to_market(day)
            self.checkpoint()

    def record_missed_day(self, day: date) -> None:
        self._state = replace(self._state, missed_days=self._state.missed_days | {day})
        self.checkpoint()

    def finish_catchup_day(self, day: date) -> None:
        self.finish_phase(Phase.AFTER_CLOSE, day)

    def validate_simulation_day(self, day: date) -> None:
        validate_valuation_day(self._state, day)
        first = self._state.initial_phase_day
        if self._broker.latest_prepared_day() is None and first is not None:
            if self._state.initial_phase is Phase.EVENING:
                if day <= first:
                    raise ValueError("paper simulation must follow the initial evening")
                validate_business_days((first, day), self._calendar)
            elif day != first:
                raise ValueError("paper simulation must resume the initial day")

    def is_valuation_recorded(self, day: date) -> bool:
        return day in self._state.valued_days or any(item.day == day for item in self._state.pending_valuations)

    def _mark_to_market(self, day: date) -> None:
        self._state = queue_paper_valuation(self._state, day)
        self.checkpoint()
        self._state = mark_paper_equity(
            self._state, self._market_input, self.stop_state().manual_symbols, self.limits.halt_drawdown_ratio,
        )
