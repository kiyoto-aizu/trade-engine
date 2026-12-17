from decimal import Decimal

import pytest

from src.domain.swing.indicators import calculate_breadth, calculate_sma, calculate_turnover_average, is_above_sma
from src.domain.swing.models import SignalMode, WindowSum

D = Decimal
PRODUCTION = SignalMode.PRODUCTION
RESEARCH = SignalMode.RESEARCH


def test_sma_uses_latest_period_values():
    values = [D(v) for v in range(1, 31)]
    assert calculate_sma(values, 25) == WindowSum(total=sum(D(v) for v in range(6, 31)), count=25)


def test_sma_uses_all_values_when_fewer_than_period():
    assert calculate_sma([D("10"), D("20"), D("33")], 25) == WindowSum(total=D("63"), count=3)


def test_sma_adds_floats_in_order_without_compensation():
    values = [1e16, 1.0, -1e16]
    assert calculate_sma(values, 25).total == 0.0


@pytest.mark.parametrize("period", [0, -1])
def test_sma_rejects_non_positive_period(period):
    with pytest.raises(ValueError):
        calculate_sma([D("1")], period)


def test_sma_rejects_empty_values():
    with pytest.raises(ValueError):
        calculate_sma([], 25)


def test_turnover_average_production_requires_all_values():
    values = [D("50000000")] * 19 + [None]
    assert calculate_turnover_average(values, 20, PRODUCTION) is None
    assert calculate_turnover_average(values[:-1], 20, PRODUCTION) == WindowSum(D("950000000"), 19)


def test_turnover_average_production_ignores_missing_values_outside_window():
    values = [None] + [D("1")] * 20
    assert calculate_turnover_average(values, 20, PRODUCTION) == WindowSum(D("20"), 20)


def test_turnover_average_research_skips_missing_like_sql_avg():
    values = [6e7] * 19 + [None]
    assert calculate_turnover_average(values, 20, RESEARCH) == WindowSum(6e7 * 19, 19)
    assert calculate_turnover_average([None, None], 20, RESEARCH) is None


def test_turnover_average_rejects_non_positive_period():
    with pytest.raises(ValueError):
        calculate_turnover_average([D("1")], 0, PRODUCTION)


@pytest.mark.parametrize("mode", [PRODUCTION, RESEARCH])
def test_close_equal_to_sma_is_not_above(mode):
    sma = WindowSum(total=D("300"), count=3)
    assert not is_above_sma(D("100"), sma, mode)
    assert is_above_sma(D("100.1"), sma, mode)


def test_above_sma_production_uses_count_times_close_with_fewer_than_25_bars():
    sma = WindowSum(total=D("299.9"), count=3)
    assert is_above_sma(D("100"), sma, PRODUCTION)


def test_breadth_counts_numerator_and_denominator():
    breadth = calculate_breadth([True, False, True, False, False])
    assert (breadth.numerator, breadth.denominator, breadth.ratio) == (2, 5, 0.4)
