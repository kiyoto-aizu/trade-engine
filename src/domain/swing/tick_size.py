"""呼値の表と、呼値の刻みへの丸め（詳細設計20 5.5節）。

表は JPX「呼値の単位」の現行制度（TOPIX500 採用かどうかで決まる）による。
2027-03-01 から、呼値の単位は銘柄ごとの流動性（STR）で決まる制度に変わる（詳細設計20 10.2節）。
そのため、どの表を使うかは呼び出し側が `TickGroup` で渡す。
"""

from __future__ import annotations

import math
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction


class TickGroup(StrEnum):
    """呼値グループ。値は kabu `/symbol` の `PriceRangeGroup` と同じ。"""

    STANDARD = "10000"
    TOPIX500 = "10003"


# (価格帯の上限（この値以下）, 呼値)。上限が None の行は、それより上のすべて。
_TICK_TABLES: dict[TickGroup, tuple[tuple[Decimal | None, Decimal], ...]] = {
    TickGroup.TOPIX500: (
        (Decimal("1000"), Decimal("0.1")),
        (Decimal("3000"), Decimal("0.5")),
        (Decimal("5000"), Decimal("1")),
        (Decimal("10000"), Decimal("1")),
        (Decimal("30000"), Decimal("5")),
        (Decimal("50000"), Decimal("10")),
        (Decimal("100000"), Decimal("10")),
        (Decimal("300000"), Decimal("50")),
        (Decimal("500000"), Decimal("100")),
        (Decimal("1000000"), Decimal("100")),
        (Decimal("3000000"), Decimal("500")),
        (Decimal("5000000"), Decimal("1000")),
        (Decimal("10000000"), Decimal("1000")),
        (Decimal("30000000"), Decimal("5000")),
        (Decimal("50000000"), Decimal("10000")),
        (None, Decimal("10000")),
    ),
    TickGroup.STANDARD: (
        (Decimal("1000"), Decimal("1")),
        (Decimal("3000"), Decimal("1")),
        (Decimal("5000"), Decimal("5")),
        (Decimal("10000"), Decimal("10")),
        (Decimal("30000"), Decimal("10")),
        (Decimal("50000"), Decimal("50")),
        (Decimal("100000"), Decimal("100")),
        (Decimal("300000"), Decimal("100")),
        (Decimal("500000"), Decimal("500")),
        (Decimal("1000000"), Decimal("1000")),
        (Decimal("3000000"), Decimal("1000")),
        (Decimal("5000000"), Decimal("5000")),
        (Decimal("10000000"), Decimal("10000")),
        (Decimal("30000000"), Decimal("10000")),
        (Decimal("50000000"), Decimal("50000")),
        (None, Decimal("100000")),
    ),
}


def _to_positive_fraction(price: Decimal | Fraction) -> Fraction:
    value = Fraction(price)
    if value <= 0:
        raise ValueError(f"price must be positive: {price}")
    return value


def get_tick_size(price: Decimal | Fraction, group: TickGroup) -> Decimal:
    """その価格が属する価格帯の呼値。"""
    value = _to_positive_fraction(price)
    for upper, tick in _TICK_TABLES[group]:
        if upper is None or value <= Fraction(upper):
            return tick
    raise AssertionError("tick table must end with an unbounded row")


def get_minimum_price(group: TickGroup) -> Decimal:
    """付けられる最も低い価格（最も低い価格帯の呼値）。"""
    return _TICK_TABLES[group][0][1]


def round_up_to_tick(price: Decimal | Fraction, group: TickGroup) -> Decimal:
    """price 以上で最小の有効な価格。例: TOPIX500 で 1,000.05 → 1,000.5。"""
    value = _to_positive_fraction(price)
    tick = get_tick_size(value, group)
    return tick * math.ceil(value / Fraction(tick))


def round_down_to_tick(price: Decimal | Fraction, group: TickGroup) -> Decimal:
    """price 以下で最大の有効な価格（price の価格帯の刻みで切り捨てる）。"""
    value = _to_positive_fraction(price)
    tick = get_tick_size(value, group)
    return tick * math.floor(value / Fraction(tick))


def is_on_tick(price: Decimal | Fraction, group: TickGroup) -> bool:
    """price が、最小の有効価格を含む呼値グリッド上にあるか。"""
    value = _to_positive_fraction(price)
    tick = get_tick_size(value, group)
    return Fraction(value) % Fraction(tick) == 0
