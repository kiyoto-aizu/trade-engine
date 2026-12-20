"""紙上取引の実績と感度比較用の金額を記録する。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, DecimalException, localcontext

from src.domain.swing.exit_plan import holding_day
from src.domain.swing.fill_simulation import has_exit_opportunity
from src.domain.swing.models import DailyBar, EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1
from src.domain.swing.order_models import Fill, PaperStage
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, PaperPosition, PaperTrade, PendingFraction


def validate_paper_tracking(state: PaperBrokerState) -> None:
    trades = {trade.trade_id: trade for trade in state.trades}
    shadows = {item.trade_id: item for item in (*state.shadow_positions, *state.shadow_results)}
    if len(trades) != len(state.trades) or len(shadows) != len(state.shadow_positions) + len(state.shadow_results):
        raise ValueError("duplicate paper trade tracking")
    if set(trades) != set(shadows):
        raise ValueError("paper and shadow trades do not match")
    for trade_id, trade in trades.items():
        shadow = shadows[trade_id]
        if (
            not trade_id or not trade.symbol or not trade.entry_cost.is_finite() or trade.entry_cost <= 0
            or not trade.proceeds.is_finite() or trade.proceeds < 0
            or (trade.closed_on is not None and trade.closed_on < trade.entry_day)
            or shadow.symbol != trade.symbol or shadow.entry_cost != trade.entry_cost
        ):
            raise ValueError("invalid paper trade tracking")
    for position in state.positions:
        if position.trade_id is not None:
            trade = trades.get(position.trade_id)
            if trade is None or trade.symbol != position.symbol or trade.closed_on is not None:
                raise ValueError("paper position trade does not match")
    if any(fraction.trade_id is not None and fraction.trade_id not in trades for fraction in state.pending_fractions):
        raise ValueError("paper fraction trade does not match")


def record_paper_exit(
    trades: tuple[PaperTrade, ...], position: PaperPosition, fill: Fill, *, day: date,
    stage: PaperStage, fee_rate: Decimal, business_days: Sequence[date],
) -> tuple[PaperTrade, ...]:
    if position.trade_id is None:
        return trades
    result = []
    found = False
    number = holding_day(position.entry_day, day, business_days)
    for trade in trades:
        if trade.trade_id == position.trade_id:
            if trade.closed_on is not None:
                raise ValueError("paper trade already closed")
            with localcontext(EXACT_DECIMAL_CONTEXT):
                proceeds = trade.proceeds + fill.price * fill.quantity * (1 - fee_rate)
            sensitive = (number == 1 and stage is PaperStage.INTRADAY) or (
                number == F2_PARAMS_V1.max_holding_days and stage in {PaperStage.OPEN, PaperStage.INTRADAY}
            )
            trade = replace(
                trade, proceeds=proceeds, closed_on=day if fill.quantity == position.quantity else None,
                assumption_dependent=trade.assumption_dependent or sensitive,
                operational_miss=trade.operational_miss or number > F2_PARAMS_V1.max_holding_days,
            )
            found = True
        result.append(trade)
    if not found:
        raise ValueError("paper position trade is missing")
    return tuple(result)


def mark_missed_exit_opportunities(
    trades: tuple[PaperTrade, ...], positions: Sequence[PaperPosition], *, day: date,
    bars: Mapping[str, DailyBar], price_limits: Mapping[str, tuple[Decimal, Decimal]],
    business_days: Sequence[date], allow_d1_take_profit: bool, allow_d10_morning_take_profit: bool,
    missed_all: bool, manual_symbols: frozenset[str],
) -> tuple[PaperTrade, ...]:
    held = {position.trade_id: position for position in positions if position.trade_id is not None}
    result = []
    for trade in trades:
        position = held.get(trade.trade_id)
        if position is None or (not missed_all and day not in trade.unmanaged_days):
            result.append(trade)
            continue
        if position.symbol in manual_symbols:
            result.append(replace(trade, unassessed_missed_days=trade.unassessed_missed_days | {day}))
            continue
        bar, bounds = bars.get(position.symbol), price_limits.get(position.symbol)
        days = tuple(business_days)
        if (
            bar is None or bar.code != position.symbol or bar.date != day or bounds is None
            or days != tuple(sorted(set(days))) or position.entry_day not in days or day not in days
            or not all(value.is_finite() and value > 0 for value in bounds)
            or bounds[0] > bounds[1]
            or any(value is not None and (not value.is_finite() or value <= 0)
                   for value in (bar.open, bar.high, bar.close))
        ):
            result.append(replace(trade, unassessed_missed_days=trade.unassessed_missed_days | {day}))
            continue
        try:
            opportunity = has_exit_opportunity(
                open_price=bar.open, high=bar.high, close=bar.close, target_price=position.target_price,
                lower_limit=bounds[0], upper_limit=bounds[1],
                holding_day=holding_day(position.entry_day, day, business_days),
                allow_d1_take_profit=allow_d1_take_profit,
                allow_d10_morning_take_profit=allow_d10_morning_take_profit,
            )
        except DecimalException:
            result.append(replace(trade, unassessed_missed_days=trade.unassessed_missed_days | {day}))
            continue
        result.append(replace(trade, operational_miss=trade.operational_miss or opportunity))
    return tuple(result)


def settle_paper_trade_fractions(
    trades: tuple[PaperTrade, ...], fractions: Sequence[PendingFraction], day: date,
) -> tuple[PaperTrade, ...]:
    result = list(trades)
    for fraction in fractions:
        if fraction.day != day or fraction.trade_id is None:
            continue
        for index, trade in enumerate(result):
            if trade.trade_id == fraction.trade_id:
                with localcontext(EXACT_DECIMAL_CONTEXT):
                    proceeds = trade.proceeds + fraction.cash
                result[index] = replace(
                    trade, proceeds=proceeds,
                    closed_on=day if fraction.closes_position else trade.closed_on,
                )
                break
        else:
            raise ValueError("paper fraction trade is missing")
    return tuple(result)
