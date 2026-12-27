"""t 時点の調整済み終値（詳細設計20 5.1節）。

本番設定モードは、未調整の終値と `AdjFactor` から自前で調整する。canonical の `AdjC` は取得時点の値で、
後日の分割が過去の世代に反映されないためである。研究互換モードは提供値 `AdjC` を使う。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from src.domain.swing.models import (
    EXACT_DECIMAL_CONTEXT,
    AdjustedClose,
    AdjustedCloseSeries,
    AdjustmentAnomaly,
    AdjustmentAnomalyKind,
    DailyBar,
)
from src.domain.swing.price_limit import calculate_limit_width


def select_days_until(business_days: Sequence[date], signal_date: date) -> tuple[date, ...]:
    """t 以前の営業日（古い順）。t が営業日に含まれなければ例外。"""
    days = tuple(sorted(d for d in business_days if d <= signal_date))
    if not days or days[-1] != signal_date:
        raise ValueError(f"signal date is not a business day in the window: {signal_date}")
    return days


def index_bars_by_date(bars: Sequence[DailyBar], until: date) -> dict[date, DailyBar]:
    """t 以前の日足を日付で引けるようにする。同じ日付が2行あればデータの異常として例外。"""
    by_date: dict[date, DailyBar] = {}
    for bar in bars:
        if bar.date > until:
            continue
        if bar.date in by_date:
            raise ValueError(f"duplicate daily bar: {bar.code} {bar.date}")
        by_date[bar.date] = bar
    return by_date


def _valid_close(bar: DailyBar | None) -> Decimal | None:
    if bar is None or bar.close is None or bar.close <= 0:
        return None
    return bar.close


def _find_anomaly(
    code: str, days: tuple[date, ...], by_date: dict[date, DailyBar]
) -> tuple[AdjustmentAnomaly | None, int]:
    """AdjFactor の欠けと、調整係数のない値幅超えの変化を探す。

    基準となる直前の有効な終値がある場合は、その終値を使う。売買のない日が続いても基準を失わず、
    基準がまったく存在しない上場初日だけ検査を飛ばす。
    """
    skipped = 0
    last_valid_close: Decimal | None = None
    for day in days:
        bar = by_date.get(day)
        close = _valid_close(bar)
        factor = bar.adj_factor if bar is not None else None
        if factor is not None and factor <= 0:
            return AdjustmentAnomaly(code, day, AdjustmentAnomalyKind.ADJ_FACTOR_MISSING), skipped
        if close is not None and factor is None:
            return AdjustmentAnomaly(code, day, AdjustmentAnomalyKind.ADJ_FACTOR_MISSING), skipped
        if close is not None:
            if last_valid_close is None:
                skipped += 1
            elif factor == 1:
                with localcontext(EXACT_DECIMAL_CONTEXT):
                    change = abs(close - last_valid_close)
                if change > calculate_limit_width(last_valid_close):
                    return AdjustmentAnomaly(code, day, AdjustmentAnomalyKind.UNEXPLAINED_PRICE_JUMP), skipped
            last_valid_close = close
    return None, skipped


def calculate_adjusted_closes(
    code: str,
    bars: Sequence[DailyBar],
    business_days: Sequence[date],
    signal_date: date,
) -> AdjustedCloseSeries:
    """窓内の終値を、t 時点の基準に調整する（本番設定モード）。

    調整済み終値(d) = C(d) × F(d)。F(d) は d より後で t 以前の日の `AdjFactor` の積。
    終値も `AdjFactor` もない日は係数1とする。終値があるのに `AdjFactor` がない銘柄は外す。
    """
    days = select_days_until(business_days, signal_date)
    by_date = index_bars_by_date(bars, signal_date)
    anomaly, skipped = _find_anomaly(code, days, by_date)
    if anomaly is not None:
        return AdjustedCloseSeries(code=code, closes=(), anomaly=anomaly, skipped_limit_checks=skipped)

    points: list[AdjustedClose] = []
    cumulative = Decimal(1)
    with localcontext(EXACT_DECIMAL_CONTEXT):
        for day in reversed(days):
            bar = by_date.get(day)
            close = _valid_close(bar)
            if close is not None:
                points.append(AdjustedClose(date=day, close=close, adjusted_close=close * cumulative))
            if bar is not None and bar.adj_factor is not None:
                cumulative *= bar.adj_factor
    points.reverse()
    return AdjustedCloseSeries(code=code, closes=tuple(points), skipped_limit_checks=skipped)


def extract_provided_adjusted_closes(
    code: str, bars: Sequence[DailyBar], signal_date: date
) -> AdjustedCloseSeries:
    """提供値 `AdjC` の系列（研究互換モード）。研究と同じく、C があり AdjC が正の日だけを使う。"""
    by_date = index_bars_by_date(bars, signal_date)
    points = tuple(
        AdjustedClose(date=day, close=bar.close, adjusted_close=bar.adj_close)
        for day, bar in sorted(by_date.items())
        if bar.close is not None and bar.close > 0 and bar.adj_close is not None and bar.adj_close > 0
    )
    return AdjustedCloseSeries(code=code, closes=points)


def validate_research_adjustment_consistency(
    code: str, bars: Sequence[DailyBar], business_days: Sequence[date],
) -> None:
    """Check necessary internal consistency, not provenance or completeness of corporate actions."""
    days = tuple(business_days)
    if (
        not isinstance(code, str) or not code or not days
        or days != tuple(sorted(set(days))) or len(bars) != len(days)
        or any(bar.code != code or bar.date != day for bar, day in zip(bars, days))
    ):
        raise ValueError("invalid research adjustment series")
    previous_ratio: Fraction | None = None
    pending_factor = Fraction(1)
    for bar in bars:
        if bar.close is None:
            raw_values = (bar.open, bar.high, bar.low)
            adj_values = (bar.adj_open, bar.adj_high, bar.adj_low)
            if all(value is None for value in (*raw_values, *adj_values, bar.close, bar.adj_close)):
                factor = bar.adj_factor
                if factor is not None:
                    if not isinstance(factor, Decimal) or not factor.is_finite() or factor <= 0:
                        raise ValueError("research adjustment data is incomplete or invalid")
                    pending_factor *= Fraction(factor)
                continue
            raise ValueError("research adjustment data is incomplete or invalid")
        factor = bar.adj_factor
        if not isinstance(factor, Decimal) or not factor.is_finite() or factor <= 0:
            raise ValueError("research adjustment data is incomplete or invalid")
        pairs = (
            (bar.open, bar.adj_open), (bar.high, bar.adj_high),
            (bar.low, bar.adj_low), (bar.close, bar.adj_close),
        )
        ratios = []
        for raw, adjusted in pairs:
            if (
                not isinstance(raw, Decimal) or not raw.is_finite() or raw <= 0
                or not isinstance(adjusted, Decimal) or not adjusted.is_finite() or adjusted <= 0
            ):
                raise ValueError("research adjustment data is incomplete or invalid")
            ratios.append(Fraction(adjusted) / Fraction(raw))
        if any(ratio != ratios[0] for ratio in ratios[1:]):
            raise ValueError("research adjusted prices use inconsistent daily ratios")
        if previous_ratio is not None and previous_ratio != ratios[0] * Fraction(factor) * pending_factor:
            raise ValueError("research adjusted prices use inconsistent dates")
        previous_ratio = ratios[0] * Fraction(factor) * pending_factor
        pending_factor = Fraction(1)
