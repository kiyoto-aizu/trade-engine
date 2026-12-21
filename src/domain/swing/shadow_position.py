"""ペーパーの別仮定による影の保有を、日足だけで進める。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext

from src.domain.swing.corporate_action import adjust_position
from src.domain.swing.exit_plan import holding_day
from src.domain.swing.fill_simulation import simulate_close_sell, simulate_intraday_sell, simulate_open_sell
from src.domain.swing.models import DailyBar, EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1
from src.domain.swing.order_models import Fill, OrderType
from src.domain.swing.tick_size import TickGroup, is_on_tick


class ShadowDataError(ValueError):
    """影の保有に必要な当日データが不正。"""


@dataclass(frozen=True)
class ShadowPosition:
    trade_id: str
    symbol: str
    entry_day: date
    quantity: int
    entry_price: Decimal
    target_price: Decimal
    entry_cost: Decimal
    fractional_proceeds: Decimal = Decimal(0)
    last_processed_day: date | None = None
    factor_approximated: bool = False


@dataclass(frozen=True)
class ShadowResult:
    trade_id: str
    symbol: str
    closed_on: date
    entry_cost: Decimal
    proceeds: Decimal
    fractional_proceeds: Decimal
    factor_approximated: bool


@dataclass(frozen=True)
class ShadowDayResult:
    position: ShadowPosition | None
    closed: ShadowResult | None


def _validate_day(
    position: ShadowPosition, bar: DailyBar, business_days: Sequence[date],
    lower_limit: Decimal, upper_limit: Decimal, tick_group: TickGroup, fee_rate: Decimal,
) -> int:
    number = holding_day(position.entry_day, bar.date, business_days)
    if (
        not position.trade_id or not position.symbol or position.quantity <= 0
        or not all(value.is_finite() and value > 0 for value in (
            position.entry_price, position.target_price, position.entry_cost,
        ))
        or not position.fractional_proceeds.is_finite() or position.fractional_proceeds < 0
        or not fee_rate.is_finite() or not 0 <= fee_rate < 1
    ):
        raise ValueError("invalid shadow position or fee rate")
    if (
        position.symbol != bar.code or not isinstance(tick_group, TickGroup)
        or not all(value.is_finite() and value > 0 for value in (lower_limit, upper_limit))
        or lower_limit > upper_limit or not is_on_tick(lower_limit, tick_group)
        or not is_on_tick(upper_limit, tick_group)
        or any(value is not None and (not value.is_finite() or value <= 0)
               for value in (bar.open, bar.high, bar.close))
    ):
        raise ShadowDataError("invalid shadow market data")
    days = tuple(business_days)
    if position.last_processed_day is None:
        if bar.date != position.entry_day:
            raise ValueError("shadow processing must start on entry day")
    elif position.last_processed_day not in days or (
        days.index(position.last_processed_day) + 1 >= len(days)
        or days[days.index(position.last_processed_day) + 1] != bar.date
    ):
        raise ValueError("shadow business days must be processed in order")
    return number


def _adjust(position: ShadowPosition, bar: DailyBar, tick_group: TickGroup) -> ShadowPosition:
    factor = bar.adj_factor
    if factor is None:
        if bar.close is not None:
            raise ShadowDataError("shadow adjustment factor is missing")
        return position
    if not factor.is_finite() or factor <= 0:
        raise ShadowDataError("invalid shadow adjustment factor")
    if bar.date == position.entry_day or factor == 1:
        return position
    adjusted = adjust_position(
        quantity=position.quantity, price_factor=factor, entry_price=position.entry_price,
        target_price=position.target_price, tick_group=tick_group, close_price=bar.close,
    )
    with localcontext(EXACT_DECIMAL_CONTEXT):
        proceeds = position.fractional_proceeds + adjusted.fractional_cash
    return replace(
        position, quantity=adjusted.quantity, entry_price=adjusted.entry_price,
        target_price=adjusted.target_price, fractional_proceeds=proceeds,
        factor_approximated=position.factor_approximated or adjusted.is_approximation,
    )


def _exit_fill(
    position: ShadowPosition, bar: DailyBar, number: int,
    lower_limit: Decimal, upper_limit: Decimal,
) -> Fill | None:
    if number == 1:
        return None
    time_exit = number >= F2_PARAMS_V1.max_holding_days
    if number != F2_PARAMS_V1.max_holding_days and position.target_price <= upper_limit:
        limit = max(position.target_price, lower_limit)
        fill = simulate_open_sell(bar.open, limit, position.quantity, number, is_time_exit=time_exit)
        if fill is None:
            fill = simulate_intraday_sell(bar.high, limit, position.quantity, number, is_time_exit=time_exit)
        if fill is not None:
            return fill
    if time_exit:
        return simulate_close_sell(bar.close, position.quantity, OrderType.CLOSE_AFTERNOON)
    return None


def advance_shadow_day(
    position: ShadowPosition, *, bar: DailyBar, business_days: Sequence[date],
    lower_limit: Decimal, upper_limit: Decimal, tick_group: TickGroup, fee_rate: Decimal,
) -> ShadowDayResult:
    """別仮定では D1 と D10 の場中利確を使わず、残株を D10 以降の大引けで決済する。"""
    number = _validate_day(position, bar, business_days, lower_limit, upper_limit, tick_group, fee_rate)
    position = _adjust(position, bar, tick_group)
    fill = None if position.quantity == 0 else _exit_fill(position, bar, number, lower_limit, upper_limit)
    if position.quantity and fill is None:
        return ShadowDayResult(replace(position, last_processed_day=bar.date), None)
    with localcontext(EXACT_DECIMAL_CONTEXT):
        proceeds = position.fractional_proceeds
        if fill is not None:
            proceeds += fill.price * fill.quantity * (1 - fee_rate)
    return ShadowDayResult(None, ShadowResult(
        position.trade_id, position.symbol, bar.date, position.entry_cost, proceeds,
        position.fractional_proceeds, position.factor_approximated,
    ))
