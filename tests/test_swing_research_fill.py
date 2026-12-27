from decimal import Decimal
from fractions import Fraction

import pytest

from src.domain.swing.backtest_comparison import ExitReason
from src.domain.swing.research_fill import simulate_research_exit


def exit_on(**changes):
    values = dict(
        quantity=100, entry_price=Decimal("100"), entry_adjusted_open=Decimal("50"),
        holding_day=1, adjusted_open=Decimal("50"), adjusted_high=Decimal("52"),
        adjusted_close=Decimal("50"), close=Decimal("100"),
    )
    values.update(changes)
    return simulate_research_exit(**values)


def test_intraday_threshold_uses_adjusted_one_yen_and_exact_proceeds():
    assert exit_on(adjusted_high=Decimal("51.999")) is None
    result = exit_on(adjusted_high=Decimal("52"))
    assert result.reason is ExitReason.INTRADAY_TAKE_PROFIT
    assert result.adjusted_price == Fraction(103, 2)
    assert result.gross_proceeds == 10300


def test_open_precedes_intraday_except_on_entry_day():
    assert exit_on(adjusted_open=Decimal("53"), adjusted_high=None) is None
    result = exit_on(holding_day=2, adjusted_open=Decimal("53"), adjusted_high=Decimal("54"))
    assert result.reason is ExitReason.OPEN_TAKE_PROFIT
    assert result.gross_proceeds == 10600


def test_sensitivity_and_d10_close():
    assert exit_on(allow_d1_take_profit=False) is None
    result = exit_on(
        holding_day=10, adjusted_open=Decimal("53"), adjusted_high=Decimal("54"),
        adjusted_close=Decimal("49"), allow_d10_morning_take_profit=False,
    )
    assert result.reason is ExitReason.TIME_EXIT
    assert result.gross_proceeds == 9800
    assert exit_on(
        holding_day=10, adjusted_open=None, adjusted_high=None, adjusted_close=None,
    ) is None
    overdue = exit_on(
        holding_day=11, adjusted_open=Decimal("50"), adjusted_high=None,
        adjusted_close=Decimal("49"),
    )
    assert overdue.reason is ExitReason.TIME_EXIT


def test_intraday_cannot_assume_a_missing_adjustment_ratio():
    with pytest.raises(ValueError, match="ratio is missing"):
        exit_on(adjusted_close=None)
    with pytest.raises(ValueError, match="price"):
        exit_on(entry_adjusted_open=Decimal("NaN"))
    with pytest.raises(ValueError, match="settings"):
        exit_on(holding_day=0)
