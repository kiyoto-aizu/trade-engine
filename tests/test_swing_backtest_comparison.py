from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from src.domain.swing.backtest_comparison import (
    BacktestTrade,
    DifferenceField,
    ExitReason,
    compare_backtest_trades,
)


def trade(symbol="X0010"):
    return BacktestTrade(
        symbol, date(2030, 1, 7), Decimal("100"), date(2030, 1, 8),
        ExitReason.TIME_EXIT, Decimal("0.01"),
    )


def test_tolerance_is_inclusive_and_missing_or_extra_trades_are_reported():
    first = trade()
    missing = trade("X0020")
    extra = trade("X0030")
    actual = replace(first, return_rate=first.return_rate + Decimal("0.000001"))
    result = compare_backtest_trades([first, missing], [extra, actual])
    assert (result.reference_count, result.actual_count, result.matched_count) == (2, 2, 1)
    assert [(item.symbol, item.fields) for item in result.differences] == [
        ("X0020", (DifferenceField.MISSING_ACTUAL,)),
        ("X0030", (DifferenceField.UNEXPECTED_ACTUAL,)),
    ]


def test_each_disagreeing_field_is_reported_without_claiming_a_cause():
    expected = trade()
    actual = replace(
        expected, entry_price=Decimal("101"), exit_date=date(2030, 1, 9),
        exit_reason=ExitReason.OPEN_TAKE_PROFIT, return_rate=Decimal("0.01000101"),
    )
    result = compare_backtest_trades([expected], [actual])
    assert result.matched_count == 0
    assert result.differences[0].fields == (
        DifferenceField.ENTRY_PRICE, DifferenceField.EXIT_DATE,
        DifferenceField.EXIT_REASON, DifferenceField.RETURN,
    )


def test_ambiguous_or_invalid_input_is_rejected():
    item = trade()
    with pytest.raises(ValueError, match="duplicate"):
        compare_backtest_trades([item, item], [])
    with pytest.raises(ValueError, match="tolerance"):
        compare_backtest_trades([], [], return_tolerance=Decimal("NaN"))
    with pytest.raises(ValueError, match="trade"):
        replace(item, entry_price=Decimal("NaN"))
    with pytest.raises(ValueError, match="trade"):
        replace(item, exit_date=date(2030, 1, 6))
    with pytest.raises(ValueError, match="trade"):
        replace(item, symbol=["X0010"])
    with pytest.raises(ValueError, match="trade"):
        replace(item, entry_date=datetime(2030, 1, 7))
    with pytest.raises(ValueError, match="trade"):
        replace(item, exit_date=datetime(2030, 1, 8))
