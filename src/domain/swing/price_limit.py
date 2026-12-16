"""制限値幅の表と、値幅の上限・下限（詳細設計20 5.5節・5.1節）。

表は JPX「制限値幅」による。臨時の値幅の拡大は扱わない。
本番は kabu `/symbol` の `UpperLimit`・`LowerLimit` を優先し、この計算はペーパー・バックテストで使う。
"""

from __future__ import annotations

from decimal import Decimal, localcontext

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT
from src.domain.swing.tick_size import TickGroup, get_minimum_price, round_down_to_tick, round_up_to_tick

# (基準値段の上限（この値未満）, 制限値幅)。上限が None の行は、それより上のすべて。
_LIMIT_WIDTHS: tuple[tuple[Decimal | None, Decimal], ...] = (
    (Decimal("100"), Decimal("30")),
    (Decimal("200"), Decimal("50")),
    (Decimal("500"), Decimal("80")),
    (Decimal("700"), Decimal("100")),
    (Decimal("1000"), Decimal("150")),
    (Decimal("1500"), Decimal("300")),
    (Decimal("2000"), Decimal("400")),
    (Decimal("3000"), Decimal("500")),
    (Decimal("5000"), Decimal("700")),
    (Decimal("7000"), Decimal("1000")),
    (Decimal("10000"), Decimal("1500")),
    (Decimal("15000"), Decimal("3000")),
    (Decimal("20000"), Decimal("4000")),
    (Decimal("30000"), Decimal("5000")),
    (Decimal("50000"), Decimal("7000")),
    (Decimal("70000"), Decimal("10000")),
    (Decimal("100000"), Decimal("15000")),
    (Decimal("150000"), Decimal("30000")),
    (Decimal("200000"), Decimal("40000")),
    (Decimal("300000"), Decimal("50000")),
    (Decimal("500000"), Decimal("70000")),
    (Decimal("700000"), Decimal("100000")),
    (Decimal("1000000"), Decimal("150000")),
    (Decimal("1500000"), Decimal("300000")),
    (Decimal("2000000"), Decimal("400000")),
    (Decimal("3000000"), Decimal("500000")),
    (Decimal("5000000"), Decimal("700000")),
    (Decimal("7000000"), Decimal("1000000")),
    (Decimal("10000000"), Decimal("1500000")),
    (Decimal("15000000"), Decimal("3000000")),
    (Decimal("20000000"), Decimal("4000000")),
    (Decimal("30000000"), Decimal("5000000")),
    (Decimal("50000000"), Decimal("7000000")),
    (None, Decimal("10000000")),
)


def calculate_limit_width(base_price: Decimal) -> Decimal:
    """基準値段（通常は前日の終値）に対する制限値幅。"""
    if base_price <= 0:
        raise ValueError(f"base price must be positive: {base_price}")
    for upper, width in _LIMIT_WIDTHS:
        if upper is None or base_price < upper:
            return width
    raise AssertionError("limit width table must end with an unbounded row")


def calculate_upper_limit(base_price: Decimal, group: TickGroup) -> Decimal:
    """値幅の上限。呼値の刻みに合わない場合は、刻みに切り下げる（内側に丸める）。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        raw = base_price + calculate_limit_width(base_price)
    return round_down_to_tick(raw, group)


def calculate_lower_limit(base_price: Decimal, group: TickGroup) -> Decimal:
    """値幅の下限。呼値の刻みに切り上げる（内側に丸める）。最も低い呼値を下回らない。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        raw = base_price - calculate_limit_width(base_price)
    minimum = get_minimum_price(group)
    if raw < minimum:
        return minimum
    return round_up_to_tick(raw, group)
