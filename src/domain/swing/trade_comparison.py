"""確定した紙上取引と別仮定の結果を比較する。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction

from src.domain.swing.shadow_position import ShadowResult


@dataclass(frozen=True)
class PaperTrade:
    trade_id: str
    symbol: str
    entry_day: date
    entry_cost: Decimal
    proceeds: Decimal = Decimal(0)
    closed_on: date | None = None
    assumption_dependent: bool = False
    operational_miss: bool = False
    factor_approximated: bool = False
    unassessed_missed_days: frozenset[date] = frozenset()
    unmanaged_days: frozenset[date] = frozenset()


@dataclass(frozen=True)
class TradeComparison:
    trade_id: str
    actual_return: Fraction
    shadow_return: Fraction
    assumption_dependent: bool
    operational_miss: bool | None
    factor_approximated: bool


@dataclass(frozen=True)
class ComparisonResult:
    completed: tuple[TradeComparison, ...]
    incomplete_trade_ids: tuple[str, ...]


def compare_paper_trades(
    trades: Sequence[PaperTrade], shadows: Sequence[ShadowResult], *,
    pending_fraction_trade_ids: frozenset[str],
) -> ComparisonResult:
    by_id = {shadow.trade_id: shadow for shadow in shadows}
    trade_ids = {trade.trade_id for trade in trades}
    if len(by_id) != len(shadows) or len(trade_ids) != len(trades) or not set(by_id) <= trade_ids:
        raise ValueError("invalid comparison trade identities")
    completed = []
    incomplete = []
    for trade in trades:
        if (
            not trade.trade_id or not trade.symbol or not trade.entry_cost.is_finite() or trade.entry_cost <= 0
            or not trade.proceeds.is_finite() or trade.proceeds < 0
        ):
            raise ValueError("invalid paper trade")
        shadow = by_id.get(trade.trade_id)
        if trade.closed_on is None or shadow is None or trade.trade_id in pending_fraction_trade_ids:
            incomplete.append(trade.trade_id)
            continue
        if (
            shadow.symbol != trade.symbol or shadow.entry_cost != trade.entry_cost
            or not shadow.proceeds.is_finite() or shadow.proceeds < 0
        ):
            raise ValueError("paper and shadow trade mismatch")
        cost = Fraction(trade.entry_cost)
        completed.append(TradeComparison(
            trade.trade_id, Fraction(trade.proceeds) / cost - 1, Fraction(shadow.proceeds) / cost - 1,
            trade.assumption_dependent,
            None if trade.unassessed_missed_days and not trade.operational_miss else trade.operational_miss,
            trade.factor_approximated or shadow.factor_approximated,
        ))
    return ComparisonResult(tuple(completed), tuple(incomplete))
