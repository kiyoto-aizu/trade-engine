"""ペーパーの株式分割・併合に伴う数量と端数の計算。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT
from src.domain.swing.tick_size import TickGroup, round_up_to_tick


class FractionSettlementUnavailable(ValueError):
    """端数の換算に必要な当日終値がない。"""


@dataclass(frozen=True)
class CorporateActionAdjustment:
    quantity: int
    entry_price: Decimal
    target_price: Decimal
    fractional_quantity: Fraction
    fractional_cash: Decimal
    factor_used: Fraction
    is_approximation: bool


def _paper_factor(value: Decimal) -> Fraction:
    exact = Fraction(value)
    candidate = exact.limit_denominator(1000)
    if candidate > 0 and (candidate != 1 or exact == 1) and abs(exact - candidate) <= Fraction(1, 100000000):
        return candidate
    return exact


def adjust_position(
    *, quantity: int, price_factor: Decimal, entry_price: Decimal,
    target_price: Decimal, tick_group: TickGroup, close_price: Decimal | None,
) -> CorporateActionAdjustment:
    """調整後の整数株と、当日終値を使った仮想端数精算額を返す。"""
    if (
        quantity <= 0 or not isinstance(tick_group, TickGroup)
        or not all(value.is_finite() and value > 0 for value in (price_factor, entry_price, target_price))
        or (close_price is not None and (not close_price.is_finite() or close_price <= 0))
    ):
        raise ValueError("invalid corporate action input")
    factor = _paper_factor(price_factor)
    adjusted_quantity = Fraction(quantity) / factor
    whole_quantity = math.floor(adjusted_quantity)
    fractional_quantity = adjusted_quantity - whole_quantity
    if fractional_quantity and close_price is None:
        raise FractionSettlementUnavailable("fractional settlement requires close price")
    cash = 0 if close_price is None else math.floor(fractional_quantity * Fraction(close_price))
    with localcontext(EXACT_DECIMAL_CONTEXT):
        adjusted_entry = entry_price * price_factor
    return CorporateActionAdjustment(
        quantity=whole_quantity,
        entry_price=adjusted_entry,
        target_price=round_up_to_tick(Fraction(target_price) * factor, tick_group),
        fractional_quantity=fractional_quantity,
        fractional_cash=Decimal(cash),
        factor_used=factor,
        is_approximation=factor != Fraction(price_factor),
    )
