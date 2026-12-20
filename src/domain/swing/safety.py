"""停止段階とモードの判定（詳細設計20 5.11節）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from enum import StrEnum

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1, ReasonCode
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.tick_size import TickGroup, is_on_tick


class TradingMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class Operation(StrEnum):
    SUBMIT_BUY = "SUBMIT_BUY"
    SUBMIT_SELL = "SUBMIT_SELL"
    CANCEL_BUY = "CANCEL_BUY"
    CANCEL_SELL = "CANCEL_SELL"


@dataclass(frozen=True)
class StopState:
    is_frozen: bool = False
    is_emergency_stop: bool = False
    is_halt_new_entries: bool = False
    manual_symbols: frozenset[str] = frozenset()


def stop_reason(state: StopState, symbol: str, operation: Operation) -> ReasonCode | None:
    if not isinstance(operation, Operation) or not symbol:
        raise ValueError("invalid operation or symbol")
    if state.is_frozen:
        return ReasonCode.FREEZE
    if symbol in state.manual_symbols:
        return ReasonCode.MANUAL_REQUIRED
    if state.is_emergency_stop:
        return None if operation is Operation.CANCEL_BUY else ReasonCode.EMERGENCY_STOP
    if operation is Operation.SUBMIT_BUY and (state.is_halt_new_entries or state.manual_symbols):
        return ReasonCode.HALT_NEW_ENTRIES
    return None


def submit_operation(side: Side) -> Operation:
    if side is Side.BUY:
        return Operation.SUBMIT_BUY
    if side is Side.SELL:
        return Operation.SUBMIT_SELL
    raise ValueError("invalid order side")


def validate_mode(
    *, mode: TradingMode, state_mode: TradingMode, enable_live_ordering: bool,
    is_demo: bool, cli_live: bool, legacy_live: bool,
) -> None:
    if not isinstance(mode, TradingMode) or not isinstance(state_mode, TradingMode):
        raise ValueError("invalid trading mode")
    if mode is not state_mode:
        raise ValueError("state and execution modes differ")
    if mode is TradingMode.PAPER:
        return
    if not (enable_live_ordering and not is_demo and cli_live and not legacy_live):
        raise ValueError("live trading guard rejected")
    raise NotImplementedError("live trading adapter is not implemented")


@dataclass(frozen=True)
class ReservedSell:
    symbol: str
    quantity: int
    status: OrderStatus
    expires_on: date


@dataclass(frozen=True)
class OrderSafetyInput:
    symbol: str
    side: Side
    order_type: OrderType
    quantity: int
    price: Decimal
    target_day: date
    expires_on: date
    tick_group: TickGroup
    lower_limit: Decimal
    upper_limit: Decimal


@dataclass(frozen=True)
class OrderSafetyContext:
    target_day: date
    held_quantities: Mapping[str, int]
    pending_buy_symbols: frozenset[str]
    bought_today: frozenset[str]
    excluded_symbols: frozenset[str]
    reserved_sells: tuple[ReservedSell, ...]
    new_entries_today: int
    symbol_send_count: int
    total_send_count: int
    max_positions: int
    max_new_entries: int
    max_order_amount: Decimal
    max_symbol_sends: int
    max_total_sends: int


@dataclass(frozen=True)
class SafetyDecision:
    reason: ReasonCode | None = None
    is_manual_required: bool = False
    is_halt_new_entries: bool = False


def check_send_count(
    *, operation: Operation, symbol_send_count: int, total_send_count: int,
    max_symbol_sends: int, max_total_sends: int,
) -> SafetyDecision:
    if (
        not isinstance(operation, Operation) or symbol_send_count < 0 or total_send_count < 0
        or max_symbol_sends <= 0 or max_total_sends <= 0
    ):
        raise ValueError("invalid send count")
    if symbol_send_count >= max_symbol_sends:
        return SafetyDecision(ReasonCode.MANUAL_REQUIRED, is_manual_required=True)
    halt = total_send_count >= max_total_sends
    if halt and operation is Operation.SUBMIT_BUY:
        return SafetyDecision(ReasonCode.HALT_NEW_ENTRIES, is_halt_new_entries=True)
    return SafetyDecision(is_halt_new_entries=halt)


def drawdown_halt(equity: Decimal, peak_equity: Decimal, halt_ratio: Decimal) -> bool:
    if (
        not all(value.is_finite() for value in (equity, peak_equity, halt_ratio))
        or equity < 0 or peak_equity <= 0 or not 0 < halt_ratio <= 1
    ):
        raise ValueError("invalid equity or drawdown threshold")
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return equity <= peak_equity * (1 - halt_ratio)


def _sell_is_reserved(sell: ReservedSell, day: date) -> bool:
    if sell.status in {OrderStatus.UNKNOWN, OrderStatus.MANUAL_REQUIRED}:
        return True
    return sell.status in {
        OrderStatus.INTENT_SAVED, OrderStatus.WORKING, OrderStatus.CANCEL_PENDING,
    } and sell.expires_on >= day


def _validate_order_input(order: OrderSafetyInput, context: OrderSafetyContext) -> None:
    if (
        not order.symbol or not isinstance(order.side, Side) or not isinstance(order.order_type, OrderType)
        or not isinstance(order.tick_group, TickGroup) or order.quantity <= 0
        or order.target_day != context.target_day or order.expires_on < order.target_day
        or not all(value.is_finite() for value in (order.price, order.lower_limit, order.upper_limit))
        or order.lower_limit <= 0 or order.upper_limit < order.lower_limit
        or context.max_positions <= 0 or context.max_new_entries <= 0
        or context.max_symbol_sends <= 0 or context.max_total_sends <= 0
        or not context.max_order_amount.is_finite() or context.max_order_amount <= 0
        or min(context.new_entries_today, context.symbol_send_count, context.total_send_count) < 0
        or any(not symbol or qty <= 0 for symbol, qty in context.held_quantities.items())
        or any(not sell.symbol or sell.quantity <= 0 or not isinstance(sell.status, OrderStatus)
               for sell in context.reserved_sells)
    ):
        raise ValueError("invalid safety input")
    if not is_on_tick(order.lower_limit, order.tick_group) or not is_on_tick(order.upper_limit, order.tick_group):
        raise ValueError("price limits must be on tick")


def _check_buy(order: OrderSafetyInput, context: OrderSafetyContext, halt: bool) -> SafetyDecision | None:
    if order.order_type is not OrderType.OPEN_LIMIT_MORNING or order.quantity % F2_PARAMS_V1.lot_size:
        return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    if order.symbol in context.excluded_symbols:
        return SafetyDecision(ReasonCode.EXCLUDED_HOLDING, is_halt_new_entries=halt)
    if order.symbol in context.held_quantities or order.symbol in context.pending_buy_symbols or order.symbol in context.bought_today:
        return SafetyDecision(ReasonCode.ALREADY_HELD, is_halt_new_entries=halt)
    if (
        len(set(context.held_quantities) | context.pending_buy_symbols) >= context.max_positions
        or context.new_entries_today >= context.max_new_entries
    ):
        return SafetyDecision(ReasonCode.SLOT_FULL, is_halt_new_entries=halt)
    with localcontext(EXACT_DECIMAL_CONTEXT):
        if order.price * order.quantity > context.max_order_amount:
            return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    return None


def _check_sell(order: OrderSafetyInput, context: OrderSafetyContext, halt: bool) -> SafetyDecision | None:
    if order.order_type not in {
        OrderType.LIMIT, OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON,
        OrderType.CLOSE_MORNING, OrderType.CLOSE_AFTERNOON,
    }:
        return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    active = [sell for sell in context.reserved_sells
              if sell.symbol == order.symbol and _sell_is_reserved(sell, order.target_day)]
    if order.quantity > context.held_quantities.get(order.symbol, 0) - sum(sell.quantity for sell in active):
        return SafetyDecision(ReasonCode.MANUAL_REQUIRED, is_manual_required=True, is_halt_new_entries=halt)
    if active:
        return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    return None


def check_order_safety(order: OrderSafetyInput, context: OrderSafetyContext) -> SafetyDecision:
    """発注を意図する前の操作別上限。送信直前の停止確認は別途必須。"""
    _validate_order_input(order, context)
    count_result = check_send_count(
        operation=submit_operation(order.side),
        symbol_send_count=context.symbol_send_count, total_send_count=context.total_send_count,
        max_symbol_sends=context.max_symbol_sends, max_total_sends=context.max_total_sends,
    )
    if count_result.reason is not None:
        return count_result
    halt = count_result.is_halt_new_entries
    specific = _check_buy(order, context, halt) if order.side is Side.BUY else _check_sell(order, context, halt)
    if specific is not None:
        return specific
    if order.order_type in {OrderType.CLOSE_MORNING, OrderType.CLOSE_AFTERNOON}:
        if order.price != 0:
            return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    elif (
        order.price <= 0 or not order.lower_limit <= order.price <= order.upper_limit
        or not is_on_tick(order.price, order.tick_group)
    ):
        return SafetyDecision(ReasonCode.LIMIT_VIOLATION, is_halt_new_entries=halt)
    return SafetyDecision(is_halt_new_entries=halt)
