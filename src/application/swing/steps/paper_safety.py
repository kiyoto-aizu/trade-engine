"""ペーパーの発注前検査へ現在の引き当てと送信回数を渡す。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Protocol

from src.application.swing.paper_session_models import (
    PaperPhaseInput, PaperRiskLimits, PaperSellRejection, PaperSendCount, PaperSessionState,
)
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.order_reject_reasons import RejectCategory
from src.domain.swing.safety import (
    OrderSafetyContext, OrderSafetyInput, ReservedSell, SafetyDecision, StopState,
    check_order_safety, stop_reason, submit_operation,
)


def validate_paper_session_configuration(
    state: PaperSessionState, limits: PaperRiskLimits, fee_rate: Decimal,
) -> None:
    if (
        limits.max_positions <= 0 or limits.max_new_entries <= 0 or limits.max_symbol_sends <= 0
        or limits.max_total_sends <= 0 or not limits.max_order_amount.is_finite()
        or limits.max_order_amount <= 0 or not fee_rate.is_finite() or not 0 <= fee_rate < 1
        or not limits.halt_drawdown_ratio.is_finite() or not 0 < limits.halt_drawdown_ratio <= 1
        or not state.peak_equity.is_finite() or state.peak_equity <= 0
        or (state.initial_phase_day is None) != (state.initial_phase is None)
        or (state.initial_phase is not None and not isinstance(state.initial_phase, Phase))
        or len({intent.intent_id for intent in state.intents}) != len(state.intents)
        or len({(count.day, count.symbol) for count in state.send_counts}) != len(state.send_counts)
        or any(not count.symbol or count.count <= 0 for count in state.send_counts)
        or tuple(item.day for item in state.pending_valuations) != tuple(sorted({
            item.day for item in state.pending_valuations
        }))
        or any(
            not item.cash.is_finite() or item.cash < 0
            or len({symbol for symbol, _ in item.positions}) != len(item.positions)
            or any(not symbol or quantity <= 0 for symbol, quantity in item.positions)
            for item in state.pending_valuations
        )
        or bool(state.valued_days & {item.day for item in state.pending_valuations})
        or bool(state.pending_valuations and state.valued_days and
                min(item.day for item in state.pending_valuations) <= max(state.valued_days))
    ):
        raise ValueError("invalid paper session configuration")


class PaperGuardHost(Protocol):
    @property
    def limits(self) -> PaperRiskLimits: ...

    def stop_state(self) -> StopState: ...

    def snapshot(self) -> PaperSessionState: ...

    def hold_symbols(self, symbols: frozenset[str]) -> None: ...

    def halt_new_entries(self) -> None: ...

    def reserve_send(self, intent: IntentSnapshot) -> None: ...


class PaperGuard:
    def __init__(
        self, steps: PaperGuardHost, market: PaperPhaseInput, *, allow_replay_exit: bool = False,
    ) -> None:
        self._steps = steps
        self._market = market
        self._checks = 0
        self._allow_replay_exit = allow_replay_exit

    def check(self, intent: IntentSnapshot) -> ReasonCode | None:
        self._checks += 1
        reason = stop_reason(self._steps.stop_state(), intent.symbol, submit_operation(intent.side))
        if reason is not None:
            return reason
        decision = check_paper_order(
            intent, self._steps.snapshot(), self._market, self._steps.limits,
            allow_replay_exit=self._allow_replay_exit,
        )
        if decision.is_manual_required:
            self._steps.hold_symbols(frozenset({intent.symbol}))
        if decision.is_halt_new_entries:
            self._steps.halt_new_entries()
        if decision.reason is not None:
            return decision.reason
        if self._checks == 2:
            self._steps.reserve_send(intent)
            return stop_reason(self._steps.stop_state(), intent.symbol, submit_operation(intent.side))
        return None


def record_paper_sell_result(
    state: PaperSessionState, intent: IntentSnapshot, category: RejectCategory | None, day: date | None,
) -> PaperSessionState:
    if intent.status is OrderStatus.WORKING:
        return replace(state, sell_rejections=tuple(
            item for item in state.sell_rejections if item.symbol != intent.symbol
        ))
    if intent.status is not OrderStatus.REJECTED or category is RejectCategory.INSUFFICIENT_QUANTITY:
        return state
    if intent.details is None or day is None:
        raise ValueError("paper sell rejection lacks phase")
    rejection = PaperSellRejection(intent.symbol, intent.details.planned_phase, day)
    if rejection not in state.sell_rejections:
        state = replace(state, sell_rejections=(*state.sell_rejections, rejection))
    if sum(item.symbol == intent.symbol for item in state.sell_rejections) >= 2:
        state = replace(state, stop=replace(state.stop, manual_symbols=state.stop.manual_symbols | {intent.symbol}))
    return state


def send_counts(counts: Sequence[PaperSendCount], day: date, symbol: str) -> tuple[int, int]:
    return (
        sum(item.count for item in counts if item.day == day and item.symbol == symbol),
        sum(item.count for item in counts if item.day == day),
    )


def check_paper_order(
    intent: IntentSnapshot, state: PaperSessionState, market: PaperPhaseInput, limits: PaperRiskLimits,
    *, allow_replay_exit: bool = False,
) -> SafetyDecision:
    details = intent.details
    if details is None:
        raise ValueError("paper intent lacks details")
    bounds = market.price_limits.get(intent.symbol)
    group = market.tick_groups.get(intent.symbol)
    if bounds is None or group is None:
        return SafetyDecision(ReasonCode.NO_TRADE_DATA_MISSING)
    other_intents = tuple(item for item in state.intents if item.intent_id != intent.intent_id)
    pending = frozenset(
        item.symbol for item in other_intents if item.side is Side.BUY
        and item.status in {OrderStatus.INTENT_SAVED, OrderStatus.WORKING, OrderStatus.UNKNOWN}
    )
    buys = tuple(
        item for item in other_intents if item.side is Side.BUY and item.details is not None
        and item.details.target_day == details.target_day
        and item.status not in {OrderStatus.PLANNED, OrderStatus.NOT_SENT}
    )
    sells = tuple(
        ReservedSell(item.symbol, item.quantity, item.status, item.details.expires_on)
        for item in other_intents if item.side is Side.SELL and item.details is not None
    )
    symbol_count, total_count = send_counts(state.send_counts, details.target_day, intent.symbol)
    order = OrderSafetyInput(
        intent.symbol, intent.side, details.order_type, intent.quantity, details.price,
        details.target_day, details.expires_on, group, bounds[0], bounds[1],
    )
    if details.order_type is OrderType.REPLAY_RESEARCH_EXIT and allow_replay_exit:
        if intent.side is not Side.SELL or not details.price.is_finite() or details.price <= 0:
            return SafetyDecision(ReasonCode.LIMIT_VIOLATION)
        # A simulated order has no exchange tick; retain position, reservation and send-count checks.
        order = replace(order, order_type=OrderType.CLOSE_AFTERNOON, price=Decimal(0))
    context = OrderSafetyContext(
        target_day=details.target_day, held_quantities=state.ledger.positions,
        pending_buy_symbols=pending, bought_today=frozenset(item.symbol for item in buys),
        excluded_symbols=frozenset(), reserved_sells=sells,
        new_entries_today=len(buys), symbol_send_count=symbol_count, total_send_count=total_count,
        max_positions=limits.max_positions, max_new_entries=limits.max_new_entries,
        max_order_amount=limits.max_order_amount, max_symbol_sends=limits.max_symbol_sends,
        max_total_sends=limits.max_total_sends,
    )
    return check_order_safety(order, context)
