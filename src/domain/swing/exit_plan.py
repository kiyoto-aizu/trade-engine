"""保有日番号と対象営業日の決済注文（詳細設計20 5.6節）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal, localcontext

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1, ReasonCode
from src.domain.swing.order_models import ActiveSell, ExitOrder, OrderStatus, OrderType
from src.domain.swing.tick_size import TickGroup, is_on_tick, round_up_to_tick


def holding_day(entry_day: date, target_day: date, business_days: Sequence[date]) -> int:
    days = tuple(business_days)
    if days != tuple(sorted(set(days))) or entry_day not in days or target_day not in days:
        raise ValueError("business calendar must be sorted, unique and contain both dates")
    entry_index = days.index(entry_day)
    target_index = days.index(target_day)
    if target_index < entry_index:
        raise ValueError("target day precedes entry")
    return target_index - entry_index + 1


def take_profit_price(entry_price: Decimal, tick_group: TickGroup) -> Decimal:
    if not entry_price.is_finite() or entry_price <= 0:
        raise ValueError("entry price must be finite and positive")
    with localcontext(EXACT_DECIMAL_CONTEXT):
        target = entry_price * (1 + F2_PARAMS_V1.take_profit_ratio)
    return round_up_to_tick(target, tick_group)


def has_effective_sell(orders: Sequence[ActiveSell], target_day: date) -> bool:
    for order in orders:
        if order.status in {OrderStatus.UNKNOWN, OrderStatus.MANUAL_REQUIRED}:
            return True
        if order.status in {
            OrderStatus.INTENT_SAVED, OrderStatus.WORKING, OrderStatus.CANCEL_PENDING
        } and order.expires_on >= target_day:
            return True
    return False


def plan_exit(
    *, entry_day: date, target_day: date, business_days: Sequence[date],
    target_price: Decimal, lower_limit: Decimal, upper_limit: Decimal,
    tick_group: TickGroup, is_half_day: bool, active_sells: Sequence[ActiveSell] = (),
) -> tuple[ExitOrder | None, ReasonCode | None]:
    day_number = holding_day(entry_day, target_day, business_days)
    if (
        not all(value.is_finite() and value > 0 for value in (target_price, lower_limit, upper_limit))
        or lower_limit > upper_limit
        or not all(is_on_tick(value, tick_group) for value in (target_price, lower_limit, upper_limit))
    ):
        raise ValueError("invalid target or price limits")
    if has_effective_sell(active_sells, target_day):
        return None, None
    if day_number < F2_PARAMS_V1.max_holding_days:
        if target_price > upper_limit:
            return None, ReasonCode.TP_OUT_OF_RANGE
        end_index = tuple(business_days).index(entry_day) + F2_PARAMS_V1.max_holding_days - 2
        if end_index >= len(business_days):
            raise ValueError("calendar does not contain D9")
        return ExitOrder(OrderType.LIMIT, max(target_price, lower_limit), business_days[end_index]), None
    if target_price > upper_limit:
        kind = OrderType.CLOSE_MORNING if is_half_day else OrderType.CLOSE_AFTERNOON
        return ExitOrder(kind, Decimal(0), target_day), None
    kind = OrderType.FUNARI_MORNING if is_half_day else OrderType.FUNARI_AFTERNOON
    return ExitOrder(kind, max(target_price, lower_limit), target_day), None

