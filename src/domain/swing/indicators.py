"""移動平均・売買代金の平均・市場全体の比率（詳細設計20 5.2節・5.3節）。

平均は「直近 min(N, 本数) 本」の合計と本数で返す。本番設定モードは割り算を避けて整数倍で比較するためである。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal, localcontext
from typing import overload

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, BreadthResult, SignalMode, WindowSum


@overload
def _sum_in_order(values: Sequence[Decimal]) -> Decimal: ...


@overload
def _sum_in_order(values: Sequence[float]) -> float: ...


def _sum_in_order(values: Sequence[Decimal] | Sequence[float]) -> Decimal | float:
    # 研究互換は先頭から順に足す（Python 3.12 以降の sum() は float を補正付きで足すため使わない）。
    total = values[0]
    for value in values[1:]:
        total += value
    return total


def calculate_sma(values: Sequence[Decimal] | Sequence[float], period: int) -> WindowSum:
    """直近 min(period, 本数) 本の合計と本数。本数の下限はない（研究と同じ）。"""
    if period <= 0:
        raise ValueError(f"period must be positive: {period}")
    if not values:
        raise ValueError("values must not be empty")
    window = values[-period:]
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return WindowSum(total=_sum_in_order(window), count=len(window))


def calculate_turnover_average(
    values: Sequence[Decimal | None] | Sequence[float | None],
    period: int,
    mode: SignalMode,
) -> WindowSum | None:
    """直近 min(period, 本数) 本の `Va` の合計と本数。

    本番設定モードは、1本でも欠けていれば None（推測で補わない）。
    研究互換モードは、SQL の AVG と同じく欠けを除いて数える。すべて欠けていれば None。
    """
    if period <= 0:
        raise ValueError(f"period must be positive: {period}")
    window = values[-period:]
    if mode is SignalMode.PRODUCTION:
        if not window or any(value is None for value in window):
            return None
        present = list(window)
    else:
        present = [value for value in window if value is not None]
        if not present:
            return None
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return WindowSum(total=_sum_in_order(present), count=len(present))


def is_above_sma(close: Decimal | float, sma: WindowSum, mode: SignalMode) -> bool:
    """比率の分子の判定（終値 > SMA）。本番は n × 終値 > 合計、研究互換は 終値 ÷ SMA − 1 > 0。"""
    if mode is SignalMode.PRODUCTION:
        with localcontext(EXACT_DECIMAL_CONTEXT):
            return close * sma.count > sma.total
    return float(close) / (float(sma.total) / sma.count) - 1 > 0


def calculate_breadth(above_flags: Iterable[bool]) -> BreadthResult:
    """分母は対象銘柄の数、分子は SMA を上回る銘柄の数。"""
    flags = list(above_flags)
    return BreadthResult(numerator=sum(1 for flag in flags if flag), denominator=len(flags))
