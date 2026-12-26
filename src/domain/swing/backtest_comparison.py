"""Local, trade-level comparison against a research reference."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction


class ExitReason(StrEnum):
    OPEN_TAKE_PROFIT = "open_take_profit"
    INTRADAY_TAKE_PROFIT = "intraday_take_profit"
    TIME_EXIT = "time_exit"
    CORPORATE_ACTION_CASH = "corporate_action_cash"


class DifferenceField(StrEnum):
    MISSING_ACTUAL = "missing_actual"
    UNEXPECTED_ACTUAL = "unexpected_actual"
    ENTRY_PRICE = "entry_price"
    EXIT_DATE = "exit_date"
    EXIT_REASON = "exit_reason"
    RETURN = "return"


@dataclass(frozen=True)
class BacktestTrade:
    symbol: str
    entry_date: date
    entry_price: Decimal
    exit_date: date
    exit_reason: ExitReason
    return_rate: Decimal | Fraction

    def __post_init__(self) -> None:
        if (
            not isinstance(self.symbol, str) or not self.symbol
            or not isinstance(self.entry_date, date) or isinstance(self.entry_date, datetime)
            or not isinstance(self.exit_date, date) or isinstance(self.exit_date, datetime)
            or self.exit_date < self.entry_date
            or not isinstance(self.entry_price, Decimal) or not self.entry_price.is_finite()
            or self.entry_price <= 0
            or not isinstance(self.return_rate, (Decimal, Fraction))
            or (isinstance(self.return_rate, Decimal) and not self.return_rate.is_finite())
            or not isinstance(self.exit_reason, ExitReason)
        ):
            raise ValueError("invalid backtest trade")


@dataclass(frozen=True)
class TradeDifference:
    symbol: str
    entry_date: date
    fields: tuple[DifferenceField, ...]


@dataclass(frozen=True)
class BacktestComparison:
    reference_count: int
    actual_count: int
    matched_count: int
    differences: tuple[TradeDifference, ...]


def compare_backtest_trades(
    reference: Sequence[BacktestTrade], actual: Sequence[BacktestTrade],
    *, return_tolerance: Decimal = Decimal("0.000001"),
) -> BacktestComparison:
    """Compare by symbol and entry date; report differences without inferring their causes."""
    if not isinstance(return_tolerance, Decimal) or not return_tolerance.is_finite() or return_tolerance < 0:
        raise ValueError("invalid return tolerance")

    def index(trades: Sequence[BacktestTrade]) -> dict[tuple[str, date], BacktestTrade]:
        result: dict[tuple[str, date], BacktestTrade] = {}
        for trade in trades:
            if not isinstance(trade, BacktestTrade):
                raise ValueError("invalid backtest trade")
            key = (trade.symbol, trade.entry_date)
            if key in result:
                raise ValueError("duplicate trade identity")
            result[key] = trade
        return result

    expected, observed = index(reference), index(actual)
    differences = []
    matched = 0
    for symbol, entry_date in sorted(expected.keys() | observed.keys()):
        key = (symbol, entry_date)
        left, right = expected.get(key), observed.get(key)
        if left is None:
            fields = (DifferenceField.UNEXPECTED_ACTUAL,)
        elif right is None:
            fields = (DifferenceField.MISSING_ACTUAL,)
        else:
            fields = tuple(field for field, differs in (
                (DifferenceField.ENTRY_PRICE, left.entry_price != right.entry_price),
                (DifferenceField.EXIT_DATE, left.exit_date != right.exit_date),
                (DifferenceField.EXIT_REASON, left.exit_reason != right.exit_reason),
                (DifferenceField.RETURN, abs(Fraction(left.return_rate) - Fraction(right.return_rate))
                 > Fraction(return_tolerance)),
            ) if differs)
        if fields:
            differences.append(TradeDifference(symbol, entry_date, fields))
        else:
            matched += 1
    return BacktestComparison(len(reference), len(actual), matched, tuple(differences))
