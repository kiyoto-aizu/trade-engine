"""シグナル条件 C1〜C7 と優先順位（詳細設計20 5.1〜5.3節）。

本番設定モードは Decimal の整数倍で比較し、境界ちょうどを確実に「可」にする。
研究互換モードは研究と同じ浮動小数の式で比較する。研究は乖離（C4）と比率（C5）を float32 に変換した値で
判定・並べ替えしていたため、その2つは float32 に丸めて比較する（2026-12-14 人間が決定）。
"""

from __future__ import annotations

import struct
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from src.domain.swing.indicators import calculate_breadth, calculate_sma, calculate_turnover_average, is_above_sma
from src.domain.swing.models import (
    EXACT_DECIMAL_CONTEXT,
    AdjustedCloseSeries,
    AdjustmentAnomaly,
    BreadthResult,
    Candidate,
    DailyBar,
    F2Params,
    F2_PARAMS_V1,
    ListedPeriod,
    MasterRow,
    ReasonCode,
    SignalDecision,
    SignalInput,
    SignalMode,
    WindowSum,
)
from src.domain.swing.price_adjustment import (
    calculate_adjusted_closes,
    extract_provided_adjusted_closes,
    index_bars_by_date,
    select_days_until,
)
from src.domain.swing.universe import (
    determine_tick_group,
    is_target_scale_category,
    select_master_snapshot,
    select_production_universe,
    select_research_universe,
)

# 異常として外した銘柄が U(t) のこの割合を超えたら、データ全体の異常として取引しない（ちょうどは可）。
ADJ_ANOMALY_NO_TRADE_RATIO = Decimal("0.01")


def to_float32(value: float) -> float:
    """float32 に丸めた値（研究の dataset.parquet の精度）。"""
    return struct.unpack("f", struct.pack("f", value))[0]


def _no_trade(
    signal_input: SignalInput,
    reason: ReasonCode,
    universe_size: int,
    anomalies: Sequence[AdjustmentAnomaly] = (),
    skipped_limit_checks: int = 0,
) -> SignalDecision:
    return SignalDecision(
        signal_date=signal_input.signal_date,
        mode=signal_input.mode,
        params_version=signal_input.params.version,
        no_trade_reason=reason,
        universe_size=universe_size,
        breadth=None,
        is_breadth_satisfied=False,
        candidates=(),
        anomalies=tuple(anomalies),
        skipped_limit_checks=skipped_limit_checks,
    )


def _adjusted_values(series: AdjustedCloseSeries, mode: SignalMode) -> list[Decimal] | list[float]:
    if mode is SignalMode.PRODUCTION:
        return [point.adjusted_close for point in series.closes]
    return [float(point.adjusted_close) for point in series.closes]


def _latest_adjusted(series: AdjustedCloseSeries, mode: SignalMode) -> Decimal | float:
    latest = series.closes[-1].adjusted_close
    return latest if mode is SignalMode.PRODUCTION else float(latest)


def is_breadth_satisfied(breadth: BreadthResult, params: F2Params, mode: SignalMode) -> bool:
    """C5（比率 ≤ 0.40）。本番は 分子 ≤ 0.40 × 分母（5 × 分子 ≤ 2 × 分母 と同じ）。"""
    if breadth.denominator <= 0:
        raise ValueError("breadth denominator must be positive")
    if mode is SignalMode.PRODUCTION:
        with localcontext(EXACT_DECIMAL_CONTEXT):
            return breadth.numerator <= params.max_breadth_ratio * breadth.denominator
    ratio = breadth.numerator / breadth.denominator
    return to_float32(ratio) <= to_float32(float(params.max_breadth_ratio))


def is_sma_deviation_satisfied(
    adjusted_close: Decimal | float, sma: WindowSum, params: F2Params, mode: SignalMode
) -> bool:
    """C4（終値 ÷ SMA25 − 1 ≤ −0.10）。本番は n × 終値 ≤ 0.90 × 合計。"""
    if mode is SignalMode.PRODUCTION:
        with localcontext(EXACT_DECIMAL_CONTEXT):
            return adjusted_close * sma.count <= (1 + params.max_sma_deviation) * sma.total
    return to_float32(_research_deviation(adjusted_close, sma)) <= to_float32(float(params.max_sma_deviation))


def is_turnover_satisfied(turnover: WindowSum | None, params: F2Params, mode: SignalMode) -> bool:
    """C6（直近20本の Va の平均 ≥ 5,000万円）。本番は 合計 ≥ 5,000万円 × n。"""
    if turnover is None:
        return False
    if mode is SignalMode.PRODUCTION:
        with localcontext(EXACT_DECIMAL_CONTEXT):
            return turnover.total >= params.min_turnover_average * turnover.count
    return float(turnover.total) / turnover.count >= float(params.min_turnover_average)


def is_close_price_satisfied(close: Decimal, params: F2Params, mode: SignalMode) -> bool:
    """C7（0 < 未調整終値 ≤ 2,000円）。"""
    if mode is SignalMode.PRODUCTION:
        return 0 < close <= params.max_close_price
    return 0 < float(close) <= float(params.max_close_price)


def _research_deviation(adjusted_close: Decimal | float, sma: WindowSum) -> float:
    return float(adjusted_close) / (float(sma.total) / sma.count) - 1


def _has_complete_prices(bar: DailyBar) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    return all(price is not None and price > 0 for price in prices)


def _has_research_complete_prices(bar: DailyBar) -> bool:
    # 研究の nbar と同じ条件（調整済み四本値と、未調整の始値・終値が正）。
    prices = (bar.adj_open, bar.adj_high, bar.adj_low, bar.adj_close, bar.open, bar.close)
    return all(price is not None and price > 0 for price in prices)


def count_history_bars(
    bars_by_date: dict[date, DailyBar], days: Sequence[date], signal_date: date, mode: SignalMode
) -> int:
    """C3 の本数。本番は窓内で四本値が揃った日。研究互換はデータ開始からの累計（t の日足が揃っている場合だけ）。"""
    if mode is SignalMode.PRODUCTION:
        return sum(1 for day in days if day in bars_by_date and _has_complete_prices(bars_by_date[day]))
    latest = bars_by_date.get(signal_date)
    if latest is None or not _has_research_complete_prices(latest):
        return 0
    return sum(1 for bar in bars_by_date.values() if _has_research_complete_prices(bar))


def _turnover_values(
    series: AdjustedCloseSeries, bars_by_date: dict[date, DailyBar], mode: SignalMode
) -> list[Decimal | None] | list[float | None]:
    values = [bars_by_date[point.date].turnover_value for point in series.closes]
    if mode is SignalMode.PRODUCTION:
        return values
    return [None if value is None else float(value) for value in values]


def _evaluate_stock(
    signal_input: SignalInput,
    series: AdjustedCloseSeries,
    sma: WindowSum,
    master_row: MasterRow | None,
    days: Sequence[date],
    research_history_counts: dict[str, int] | None = None,
) -> tuple[object, Candidate] | None:
    """C2・C3・C4・C6・C7 を判定する。満たせば（並び順のキー, 候補）を返す。"""
    mode, params, code = signal_input.mode, signal_input.params, series.code
    scale_category = master_row.scale_category if master_row is not None else None
    if not is_target_scale_category(scale_category, params):
        return None
    latest = series.closes[-1]
    if not is_close_price_satisfied(latest.close, params, mode):
        return None
    bars_by_date = index_bars_by_date(signal_input.bars_by_code.get(code, ()), signal_input.signal_date)
    if research_history_counts is None:
        history_bars = count_history_bars(bars_by_date, days, signal_input.signal_date, mode)
    else:
        current = bars_by_date.get(signal_input.signal_date)
        history_bars = (
            research_history_counts[code] if current is not None and _has_research_complete_prices(current) else 0
        )
    if history_bars < params.min_history_bars:
        return None
    adjusted_close = _latest_adjusted(series, mode)
    if not is_sma_deviation_satisfied(adjusted_close, sma, params, mode):
        return None
    turnover = calculate_turnover_average(
        _turnover_values(series, bars_by_date, mode), params.turnover_period, mode
    )
    if not is_turnover_satisfied(turnover, params, mode):
        return None
    if turnover is None:
        return None
    if scale_category is None:
        return None
    if mode is SignalMode.PRODUCTION:
        ratio = Fraction(latest.adjusted_close) * sma.count / Fraction(sma.total)
        sort_key: object = ratio
        deviation = float(ratio - 1)
    else:
        deviation = _research_deviation(adjusted_close, sma)
        sort_key = to_float32(deviation)
    candidate = Candidate(
        code=code,
        close=latest.close,
        adjusted_close=latest.adjusted_close,
        sma=sma,
        turnover=turnover,
        history_bars=history_bars,
        sma_deviation=deviation,
        scale_category=scale_category,
        tick_group=determine_tick_group(scale_category),
    )
    return sort_key, candidate


def _build_series(
    signal_input: SignalInput, universe: frozenset[str], days: Sequence[date]
) -> tuple[dict[str, AdjustedCloseSeries], list[AdjustmentAnomaly], int]:
    series_by_code: dict[str, AdjustedCloseSeries] = {}
    anomalies: list[AdjustmentAnomaly] = []
    skipped = 0
    for code in sorted(universe):
        bars = signal_input.bars_by_code.get(code, ())
        if signal_input.mode is SignalMode.PRODUCTION:
            series = calculate_adjusted_closes(code, bars, days, signal_input.signal_date)
        else:
            series = extract_provided_adjusted_closes(code, bars, signal_input.signal_date)
        skipped += series.skipped_limit_checks
        if series.anomaly is not None:
            anomalies.append(series.anomaly)
        else:
            series_by_code[code] = series
    return series_by_code, anomalies, skipped


def decide_candidates(signal_input: SignalInput) -> SignalDecision:
    """シグナル日 t の候補を、25日線乖離の深い順（同じ値ならコード順）に返す。t より後の入力は使わない。"""
    return _decide_candidates(signal_input, None)


def _decide_candidates(
    signal_input: SignalInput, research_history_counts: dict[str, int] | None,
) -> SignalDecision:
    mode, params, signal_date = signal_input.mode, signal_input.params, signal_input.signal_date
    days = select_days_until(signal_input.business_days, signal_date)
    snapshot = select_master_snapshot(signal_input.master_rows, signal_date, mode)
    if mode is SignalMode.PRODUCTION:
        if not snapshot:
            return _no_trade(signal_input, ReasonCode.DATA_MASTER_MISSING, universe_size=0)
        universe = select_production_universe(snapshot)
    else:
        # 研究の母集団は、t 以前に日足がある銘柄から作る。t より後の日足しかない銘柄は数えない（先読みの防止）。
        traded_codes = [
            code
            for code, bars in signal_input.bars_by_code.items()
            if any(bar.date <= signal_date for bar in bars)
        ]
        universe = select_research_universe(traded_codes, signal_input.listed_periods, signal_date)

    series_by_code, anomalies, skipped = _build_series(signal_input, universe, days)
    with localcontext(EXACT_DECIMAL_CONTEXT):
        is_anomaly_excessive = len(anomalies) > ADJ_ANOMALY_NO_TRADE_RATIO * len(universe)
    if is_anomaly_excessive:
        return _no_trade(signal_input, ReasonCode.DATA_ADJ_FACTOR_MISSING, len(universe), anomalies, skipped)

    eligible = {
        code: series
        for code, series in series_by_code.items()
        if series.closes and series.closes[-1].date == signal_date
    }
    smas = {code: calculate_sma(_adjusted_values(series, mode), params.sma_period) for code, series in eligible.items()}
    breadth = calculate_breadth(
        is_above_sma(_latest_adjusted(series, mode), smas[code], mode) for code, series in eligible.items()
    )
    if breadth.denominator == 0:
        return _no_trade(signal_input, ReasonCode.BREADTH_DENOMINATOR_ZERO, len(universe), anomalies, skipped)

    is_satisfied = is_breadth_satisfied(breadth, params, mode)
    ranked: list[tuple[object, str, Candidate]] = []
    if is_satisfied:
        for code in sorted(eligible):
            evaluated = _evaluate_stock(
                signal_input, eligible[code], smas[code], snapshot.get(code), days, research_history_counts,
            )
            if evaluated is not None:
                ranked.append((evaluated[0], code, evaluated[1]))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return SignalDecision(
        signal_date=signal_date,
        mode=mode,
        params_version=params.version,
        no_trade_reason=None,
        universe_size=len(universe),
        breadth=breadth,
        is_breadth_satisfied=is_satisfied,
        candidates=tuple(candidate for _, _, candidate in ranked),
        anomalies=tuple(anomalies),
        skipped_limit_checks=skipped,
    )


@dataclass
class _ResearchHistory:
    last_seen: DailyBar
    recent: deque[DailyBar] = field(default_factory=lambda: deque(maxlen=max(
        F2_PARAMS_V1.sma_period, F2_PARAMS_V1.turnover_period,
    )))
    complete_count: int = 0


class ResearchSignalAccumulator:
    """Incrementally reproduce research decisions without retaining the complete bar history."""

    def __init__(self, business_days: Sequence[date]) -> None:
        days = tuple(business_days)
        if (
            not days or any(type(day) is not date for day in days)
            or days != tuple(sorted(set(days)))
        ):
            raise ValueError("invalid research signal calendar")
        self._days = days
        self._next_day = 0
        self._histories: dict[str, _ResearchHistory] = {}

    def advance(self, day: date, bars: Iterable[DailyBar]) -> None:
        if self._next_day >= len(self._days) or day != self._days[self._next_day]:
            raise ValueError("research signal days must follow the calendar")
        prepared = []
        seen: set[str] = set()
        for bar in bars:
            if (
                type(bar) is not DailyBar or bar.date != day
                or not isinstance(bar.code, str) or not bar.code or bar.code in seen
            ):
                raise ValueError("invalid research signal daily bar")
            seen.add(bar.code)
            valid = (
                bar.close is not None and bar.close > 0
                and bar.adj_close is not None and bar.adj_close > 0
            )
            prepared.append((bar, valid, _has_research_complete_prices(bar)))
        for bar, valid, complete in prepared:
            history = self._histories.get(bar.code)
            if history is None:
                history = _ResearchHistory(bar)
                self._histories[bar.code] = history
            history.last_seen = bar
            history.complete_count += int(complete)
            if valid:
                history.recent.append(bar)
        self._next_day += 1

    def decide(
        self, *, master_rows: Sequence[MasterRow], listed_periods: Sequence[ListedPeriod],
    ) -> SignalDecision:
        if self._next_day == 0:
            raise ValueError("research signal history is empty")
        bars_by_code = {
            code: tuple(history.recent) if history.recent else (history.last_seen,)
            for code, history in self._histories.items()
        }
        inputs = SignalInput(
            mode=SignalMode.RESEARCH,
            signal_date=self._days[self._next_day - 1],
            business_days=self._days[:self._next_day],
            bars_by_code=bars_by_code,
            master_rows=master_rows,
            listed_periods=listed_periods,
        )
        counts = {code: history.complete_count for code, history in self._histories.items()}
        return _decide_candidates(inputs, counts)
