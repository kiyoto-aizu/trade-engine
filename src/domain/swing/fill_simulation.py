"""日足からの決定的な約定判定（詳細設計20 5.8節）。"""

from __future__ import annotations

from decimal import Decimal, localcontext

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1
from src.domain.swing.order_models import Fill, OrderType


def _validate(price: Decimal | None, quantity: int) -> None:
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    if price is not None and (not price.is_finite() or price <= 0):
        raise ValueError("market price must be finite and positive")


def simulate_open_buy(open_price: Decimal | None, limit_price: Decimal, quantity: int) -> Fill | None:
    _validate(open_price, quantity)
    _validate(limit_price, quantity)
    if open_price is None or open_price > limit_price:
        return None
    return Fill(open_price, quantity)


def simulate_open_sell(
    open_price: Decimal | None, limit_price: Decimal, quantity: int, holding_day: int,
    *, is_time_exit: bool = False, allow_d10_morning_take_profit: bool = True,
) -> Fill | None:
    _validate(open_price, quantity)
    _validate(limit_price, quantity)
    if holding_day < 1:
        raise ValueError("holding day must be positive")
    if holding_day == 1 or (
        is_time_exit and holding_day == F2_PARAMS_V1.max_holding_days and not allow_d10_morning_take_profit
    ):
        return None
    if open_price is not None and open_price >= limit_price:
        return Fill(open_price, quantity)
    return None


def simulate_intraday_sell(
    high: Decimal | None, limit_price: Decimal, quantity: int, holding_day: int,
    *, is_time_exit: bool = False, allow_d1_take_profit: bool = True,
    allow_d10_morning_take_profit: bool = True,
) -> Fill | None:
    _validate(high, quantity)
    _validate(limit_price, quantity)
    if holding_day < 1:
        raise ValueError("holding day must be positive")
    if (holding_day == 1 and not allow_d1_take_profit) or (
        is_time_exit and holding_day == F2_PARAMS_V1.max_holding_days and not allow_d10_morning_take_profit
    ):
        return None
    if high is not None:
        with localcontext(EXACT_DECIMAL_CONTEXT):
            if high >= limit_price + Decimal(1):
                return Fill(limit_price, quantity)
    return None


def simulate_close_sell(
    close: Decimal | None, quantity: int, order_type: OrderType,
) -> Fill | None:
    _validate(close, quantity)
    if order_type not in {
        OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON,
        OrderType.CLOSE_MORNING, OrderType.CLOSE_AFTERNOON,
    }:
        raise ValueError("order type does not execute at close")
    return None if close is None else Fill(close, quantity)


def has_exit_opportunity(
    *, open_price: Decimal | None, high: Decimal | None, close: Decimal | None,
    target_price: Decimal, lower_limit: Decimal, upper_limit: Decimal, holding_day: int,
    allow_d1_take_profit: bool, allow_d10_morning_take_profit: bool,
) -> bool:
    """必要な注文があれば、その日の日足で決済できたか。"""
    if lower_limit <= 0 or upper_limit < lower_limit:
        raise ValueError("invalid price limits")
    is_time_exit = holding_day >= F2_PARAMS_V1.max_holding_days
    if target_price <= upper_limit:
        limit = max(target_price, lower_limit)
        if simulate_open_sell(
            open_price, limit, 1, holding_day, is_time_exit=is_time_exit,
            allow_d10_morning_take_profit=allow_d10_morning_take_profit,
        ) is not None:
            return True
        if simulate_intraday_sell(
            high, limit, 1, holding_day, is_time_exit=is_time_exit,
            allow_d1_take_profit=allow_d1_take_profit,
            allow_d10_morning_take_profit=allow_d10_morning_take_profit,
        ) is not None:
            return True
    return is_time_exit and simulate_close_sell(close, 1, OrderType.CLOSE_AFTERNOON) is not None
