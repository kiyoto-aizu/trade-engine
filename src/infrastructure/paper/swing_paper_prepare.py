"""ペーパーの寄付前に値幅と権利落ちを反映する。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal

from src.domain.swing.corporate_action import FractionSettlementUnavailable, adjust_position
from src.domain.swing.models import DailyBar
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.tick_size import TickGroup, is_on_tick
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, PaperOrder, PendingFraction


def _validate_market(
    symbol: str, day: date, bars: Mapping[str, DailyBar], tick_groups: Mapping[str, TickGroup],
    price_limits: Mapping[str, tuple[Decimal, Decimal]],
) -> tuple[DailyBar, TickGroup, tuple[Decimal, Decimal]]:
    bar, bounds, group = bars.get(symbol), price_limits.get(symbol), tick_groups.get(symbol)
    if bar is None or bar.code != symbol or bar.date != day:
        raise ValueError("missing or mismatched paper daily bar")
    if (
        bounds is None or group is None
        or not all(value.is_finite() and value > 0 for value in bounds)
        or bounds[0] > bounds[1] or not all(is_on_tick(value, group) for value in bounds)
    ):
        raise ValueError("missing or invalid paper price limits")
    return bar, group, bounds


def _expire_out_of_range(
    orders: tuple[PaperOrder, ...], symbol: str, day: date, bounds: tuple[Decimal, Decimal],
) -> tuple[PaperOrder, ...]:
    result = []
    for order in orders:
        details = order.intent.details
        if (
            order.status is OrderStatus.WORKING and order.intent.symbol == symbol
            and details is not None
            and (
                details.expires_on < day
                or (
                    details.target_day <= day
                    and details.order_type in {
                        OrderType.OPEN_LIMIT_MORNING, OrderType.LIMIT,
                        OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON,
                    }
                    and not bounds[0] <= details.price <= bounds[1]
                )
            )
        ):
            order = replace(order, status=OrderStatus.EXPIRED)
        result.append(order)
    return tuple(result)


def _apply_action(state: PaperBrokerState, symbol: str, day: date, bar: DailyBar, group: TickGroup) -> PaperBrokerState:
    factor = bar.adj_factor
    if factor is None:
        if bar.close is not None:
            raise ValueError("paper adjustment factor is missing")
        return state
    if not factor.is_finite() or factor <= 0:
        raise ValueError("invalid paper adjustment factor")
    if factor == 1 or (symbol, day) in state.processed_actions:
        return state
    expired_buys = state.action_expired_buys | {
        (symbol, day) for order in state.orders
        if order.status is OrderStatus.WORKING and order.intent.symbol == symbol
        and order.intent.side is Side.BUY
        and order.intent.details is not None and order.intent.details.expires_on >= day
    }
    orders = tuple(
        replace(order, status=OrderStatus.EXPIRED)
        if order.status is OrderStatus.WORKING and order.intent.symbol == symbol else order
        for order in state.orders
    )
    positions = {position.symbol: position for position in state.positions}
    position = positions.get(symbol)
    fractions = state.pending_fractions
    manual = state.manual_symbols
    approximated = state.approximated_actions
    if position is not None:
        try:
            adjusted = adjust_position(
                quantity=position.quantity, price_factor=factor, entry_price=position.entry_price,
                target_price=position.target_price, tick_group=group, close_price=bar.close,
            )
        except FractionSettlementUnavailable:
            manual = manual | {symbol}
        else:
            if adjusted.is_approximation:
                approximated = approximated | {(symbol, day)}
            if adjusted.quantity:
                positions[symbol] = replace(
                    position, quantity=adjusted.quantity, entry_price=adjusted.entry_price,
                    target_price=adjusted.target_price,
                )
            else:
                del positions[symbol]
            if adjusted.fractional_quantity:
                fractions = (*fractions, PendingFraction(
                    symbol, day, adjusted.fractional_cash, position.trade_id, adjusted.quantity == 0,
                ))
    return replace(
        state, orders=orders, positions=tuple(positions.values()), pending_fractions=fractions,
        manual_symbols=manual, processed_actions=state.processed_actions | {(symbol, day)},
        action_expired_buys=expired_buys, approximated_actions=approximated,
    )


def prepare_paper_day(
    state: PaperBrokerState, *, day: date, bars: Mapping[str, DailyBar],
    tick_groups: Mapping[str, TickGroup], price_limits: Mapping[str, tuple[Decimal, Decimal]],
    manual_symbols: frozenset[str] = frozenset(),
) -> PaperBrokerState:
    if day in state.prepared_days:
        return state
    symbols = {position.symbol for position in state.positions} | {
        order.intent.symbol for order in state.orders if order.status is OrderStatus.WORKING
    }
    for symbol in sorted(symbols):
        manual = symbol in state.manual_symbols or symbol in manual_symbols
        unresolved = any(code == symbol for code, _ in state.unverified_action_days)
        missing = symbol not in bars or symbol not in tick_groups or symbol not in price_limits
        if unresolved or (manual and missing):
            state = replace(
                state, manual_symbols=state.manual_symbols | {symbol},
                unverified_action_days=state.unverified_action_days | {(symbol, day)},
            )
            continue
        bar, group, bounds = _validate_market(symbol, day, bars, tick_groups, price_limits)
        state = _apply_action(state, symbol, day, bar, group)
        state = replace(state, orders=_expire_out_of_range(state.orders, symbol, day, bounds))
    return replace(state, prepared_days=state.prepared_days | {day})
