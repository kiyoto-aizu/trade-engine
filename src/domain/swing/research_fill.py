"""Research-only adjusted-price exit calculation for verified synthetic inputs."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

from src.domain.swing.backtest_comparison import ExitReason
from src.domain.swing.models import F2_PARAMS_V1


@dataclass(frozen=True)
class ResearchExitFill:
    adjusted_price: Fraction
    gross_proceeds: Fraction
    reason: ExitReason


def simulate_research_exit(
    *, quantity: int, entry_price: Decimal, entry_adjusted_open: Decimal,
    holding_day: int, adjusted_open: Decimal | None, adjusted_high: Decimal | None,
    adjusted_close: Decimal | None, close: Decimal | None,
    allow_d1_take_profit: bool = True, allow_d10_morning_take_profit: bool = True,
) -> ResearchExitFill | None:
    """Evaluate one day using a common adjusted-price basis supplied by the caller."""
    if (
        type(quantity) is not int or quantity <= 0
        or type(holding_day) is not int or holding_day < 1
        or type(allow_d1_take_profit) is not bool
        or type(allow_d10_morning_take_profit) is not bool
    ):
        raise ValueError("invalid research exit settings")
    values = (entry_price, entry_adjusted_open, adjusted_open, adjusted_high, adjusted_close, close)
    if any(value is not None and (
        not isinstance(value, Decimal) or not value.is_finite() or value <= 0
    ) for value in values):
        raise ValueError("invalid research exit price")
    if entry_price is None or entry_adjusted_open is None:
        raise ValueError("research entry prices are required")
    target = Fraction(entry_adjusted_open) * (1 + Fraction(F2_PARAMS_V1.take_profit_ratio))
    time_exit = holding_day >= F2_PARAMS_V1.max_holding_days
    take_profit = not (time_exit and not allow_d10_morning_take_profit)
    selected: Fraction | None = None
    reason: ExitReason | None = None
    if take_profit and holding_day > 1 and adjusted_open is not None and Fraction(adjusted_open) >= target:
        selected, reason = Fraction(adjusted_open), ExitReason.OPEN_TAKE_PROFIT
    elif take_profit and (holding_day > 1 or allow_d1_take_profit) and adjusted_high is not None:
        if adjusted_close is None or close is None:
            raise ValueError("research intraday adjustment ratio is missing")
        if Fraction(adjusted_high) >= target + Fraction(adjusted_close) / Fraction(close):
            selected, reason = target, ExitReason.INTRADAY_TAKE_PROFIT
    if selected is None and time_exit and adjusted_close is not None:
        selected, reason = Fraction(adjusted_close), ExitReason.TIME_EXIT
    if selected is None or reason is None:
        return None
    proceeds = quantity * Fraction(entry_price) * selected / Fraction(entry_adjusted_open)
    return ResearchExitFill(selected, proceeds, reason)
