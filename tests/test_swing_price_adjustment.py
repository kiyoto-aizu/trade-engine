from dataclasses import replace
from decimal import Decimal

import pytest

from src.domain.swing.models import AdjustmentAnomalyKind
from src.domain.swing.price_adjustment import (
    calculate_adjusted_closes, extract_provided_adjusted_closes, validate_research_adjustment_consistency,
)
from tests.swing_builders import code, make_bar, make_bars, make_business_days

D = Decimal
DAYS = make_business_days(6)
T = DAYS[-1]
STOCK = code(1)


def adjusted(series):
    return [(point.date, point.adjusted_close) for point in series.closes]


def test_split_in_window_is_adjusted_to_signal_date_basis():
    bars = make_bars(STOCK, DAYS, ["200", "200", "100", "100", "102", "104"])
    bars[2] = replace(bars[2], adj_factor=D("0.5"))

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is None
    assert [value for _, value in adjusted(series)] == [D("100"), D("100"), D("100"), D("100"), D("102"), D("104")]


def test_split_after_signal_date_is_not_applied():
    bars = make_bars(STOCK, DAYS, ["200", "200", "200", "200", "200", "200"])
    future_day = make_business_days(7)[-1]
    future = replace(make_bar(STOCK, future_day, "100"), adj_factor=D("0.5"))

    series = calculate_adjusted_closes(STOCK, [*bars, future], DAYS, T)

    assert [value for _, value in adjusted(series)] == [D("200")] * 6


def test_close_with_missing_adj_factor_excludes_the_stock():
    bars = make_bars(STOCK, DAYS, ["100"] * 6)
    bars[3] = replace(bars[3], adj_factor=None)

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly.kind is AdjustmentAnomalyKind.ADJ_FACTOR_MISSING
    assert series.anomaly.date == DAYS[3]
    assert series.closes == ()


def test_no_close_and_no_adj_factor_is_treated_as_factor_one():
    bars = make_bars(STOCK, DAYS, ["100", "100", None, "100", "100", "100"])
    bars[2] = replace(bars[2], adj_factor=None)

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is None
    assert [day for day, _ in adjusted(series)] == [DAYS[0], DAYS[1], DAYS[3], DAYS[4], DAYS[5]]
    assert all(value == D("100") for _, value in adjusted(series))


def test_non_positive_adj_factor_is_an_anomaly():
    bars = make_bars(STOCK, DAYS, ["100"] * 6)
    bars[4] = replace(bars[4], adj_factor=D("0"))

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly.kind is AdjustmentAnomalyKind.ADJ_FACTOR_MISSING


def test_change_beyond_price_limit_without_factor_excludes_the_stock():
    bars = make_bars(STOCK, DAYS, ["100", "100", "100", "49.9", "49.9", "49.9"])

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly.kind is AdjustmentAnomalyKind.UNEXPLAINED_PRICE_JUMP
    assert series.anomaly.date == DAYS[3]


def test_change_exactly_at_price_limit_is_allowed():
    bars = make_bars(STOCK, DAYS, ["100", "100", "100", "150", "100", "100"])

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is None


def test_change_beyond_price_limit_with_factor_is_a_split():
    bars = make_bars(STOCK, DAYS, ["100", "100", "100", "40", "40", "40"])
    bars[3] = replace(bars[3], adj_factor=D("0.4"))

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is None
    assert [value for _, value in adjusted(series)] == [D("40")] * 6


def test_listing_day_is_not_checked_and_is_counted():
    bars = make_bars(STOCK, DAYS[3:], ["100", "100", "100"])

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is None
    assert series.skipped_limit_checks == 1

def test_day_after_suspension_uses_last_valid_close_and_detects_jump():
    bars = make_bars(STOCK, DAYS, ["100", "100", None, "40", "40", "40"])

    series = calculate_adjusted_closes(STOCK, bars, DAYS, T)

    assert series.anomaly is not None
    assert series.anomaly.kind is AdjustmentAnomalyKind.UNEXPLAINED_PRICE_JUMP
    assert series.anomaly.date == DAYS[3]


def test_signal_date_must_be_a_business_day_in_the_window():
    with pytest.raises(ValueError):
        calculate_adjusted_closes(STOCK, [], DAYS[:-1], T)


def test_duplicate_bar_is_rejected():
    bars = make_bars(STOCK, DAYS, ["100"] * 6)
    with pytest.raises(ValueError):
        calculate_adjusted_closes(STOCK, [*bars, bars[0]], DAYS, T)


def test_provided_series_uses_adj_close_and_skips_non_trading_days():
    bars = make_bars(STOCK, DAYS, ["100", None, "100", "100", "100", "100"])
    bars[0] = replace(bars[0], adj_close=D("50"))
    future = make_bar(STOCK, make_business_days(7)[-1], "999")

    series = extract_provided_adjusted_closes(STOCK, [*bars, future], T)

    assert [day for day, _ in adjusted(series)] == [DAYS[0], *DAYS[2:]]
    assert adjusted(series)[0][1] == D("50")


def test_research_adjustment_checks_split_across_dates():
    bars = make_bars(STOCK, DAYS[:2], ["200", "100"])
    bars[0] = replace(bars[0], adj_open=D("100"), adj_high=D("100"),
                      adj_low=D("100"), adj_close=D("100"))
    bars[1] = replace(bars[1], adj_factor=D("0.5"))
    validate_research_adjustment_consistency(STOCK, bars, DAYS[:2])

    stale = [make_bar(STOCK, DAYS[0], "200"), bars[1]]
    with pytest.raises(ValueError, match="inconsistent dates"):
        validate_research_adjustment_consistency(STOCK, stale, DAYS[:2])


def test_research_adjustment_rejects_mixed_intraday_basis_and_missing_values():
    bar = make_bar(STOCK, DAYS[0], "100")
    with pytest.raises(ValueError, match="daily ratios"):
        validate_research_adjustment_consistency(STOCK, [replace(bar, adj_high=D("99"))], DAYS[:1])
    with pytest.raises(ValueError, match="incomplete"):
        validate_research_adjustment_consistency(STOCK, [replace(bar, adj_factor=None)], DAYS[:1])
    with pytest.raises(ValueError, match="incomplete"):
        validate_research_adjustment_consistency(STOCK, [replace(bar, adj_open=None)], DAYS[:1])
    with pytest.raises(ValueError, match="series"):
        validate_research_adjustment_consistency(STOCK, [bar], DAYS[:2])


def test_research_adjustment_ignores_no_close_halt_day():
    bar = make_bar(STOCK, DAYS[0], None, adj_factor=None)
    validate_research_adjustment_consistency(STOCK, [bar], DAYS[:1])


def test_research_adjustment_ignores_no_close_but_keeps_corporate_factor():
    bar = make_bar(STOCK, DAYS[0], None, adj_factor="0.5")
    validate_research_adjustment_consistency(STOCK, [bar], DAYS[:1])


def test_research_adjustment_accumulates_factor_across_missing_close():
    bars = make_bars(STOCK, DAYS[:4], ["200", None, "50", "50"])
    bars[0] = replace(bars[0], adj_open=D("100"), adj_high=D("100"),
                      adj_low=D("100"), adj_close=D("100"))
    bars[1] = replace(bars[1], adj_factor=D("0.5"))
    bars[2] = replace(bars[2], adj_open=D("50"), adj_high=D("50"),
                      adj_low=D("50"), adj_close=D("50"), adj_factor=D("1"))
    bars[3] = replace(bars[3], adj_factor=D("1"))
    validate_research_adjustment_consistency(STOCK, bars, DAYS[:4])


def test_research_adjustment_accepts_split_then_later_normal_day():
    bars = make_bars(STOCK, DAYS[:3], ["200", "100", "100"])
    bars[0] = replace(bars[0], adj_open=D("100"), adj_high=D("100"),
                      adj_low=D("100"), adj_close=D("100"))
    bars[1] = replace(bars[1], adj_factor=D("0.5"))
    bars[2] = replace(bars[2], adj_factor=D("1"))
    validate_research_adjustment_consistency(STOCK, bars, DAYS[:3])


def test_research_adjustment_rejects_partial_missing_ohlc():
    bar = replace(make_bar(STOCK, DAYS[0], "100"), close=None)
    with pytest.raises(ValueError, match="incomplete"):
        validate_research_adjustment_consistency(STOCK, [bar], DAYS[:1])
