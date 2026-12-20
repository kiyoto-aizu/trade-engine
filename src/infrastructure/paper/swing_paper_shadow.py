"""紙上口座とは独立して影の保有とデータ不足を記録する。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, DecimalException

from src.domain.swing.corporate_action import FractionSettlementUnavailable
from src.domain.swing.models import DailyBar
from src.domain.swing.order_models import PaperStage
from src.domain.swing.shadow_position import ShadowDataError, ShadowPosition, advance_shadow_day
from src.domain.swing.tick_size import TickGroup
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, ShadowGap


def advance_paper_shadows(
    state: PaperBrokerState, *, day: date, bars: Mapping[str, DailyBar],
    business_days: Sequence[date], tick_groups: Mapping[str, TickGroup],
    price_limits: Mapping[str, tuple[Decimal, Decimal]], fee_rate: Decimal,
) -> PaperBrokerState:
    positions: list[ShadowPosition] = []
    results = list(state.shadow_results)
    gaps = list(state.shadow_gaps)
    blocked = {gap.trade_id for gap in gaps}
    days = tuple(business_days)
    for position in state.shadow_positions:
        if position.trade_id in blocked:
            positions.append(position)
            continue
        if (
            days != tuple(sorted(set(days))) or day not in days or position.entry_day not in days
            or (position.last_processed_day is not None and position.last_processed_day not in days)
        ):
            gaps.append(ShadowGap(position.trade_id, day, "SHADOW_CALENDAR_INVALID"))
            positions.append(position)
            continue
        if position.last_processed_day is None:
            expected_day = position.entry_day
        else:
            index = days.index(position.last_processed_day) + 1
            if index >= len(days):
                gaps.append(ShadowGap(position.trade_id, day, "SHADOW_CALENDAR_INVALID"))
                positions.append(position)
                continue
            expected_day = days[index]
        if expected_day != day:
            gaps.append(ShadowGap(position.trade_id, expected_day, "SHADOW_CATCHUP_REQUIRED"))
            positions.append(position)
            continue
        bar = bars.get(position.symbol)
        group = tick_groups.get(position.symbol)
        bounds = price_limits.get(position.symbol)
        if bar is None or group is None or bounds is None or bar.date != day:
            gaps.append(ShadowGap(position.trade_id, day, "MARKET_DATA_MISSING"))
            positions.append(position)
            continue
        try:
            outcome = advance_shadow_day(
                position, bar=bar, business_days=business_days, lower_limit=bounds[0],
                upper_limit=bounds[1], tick_group=group, fee_rate=fee_rate,
            )
        except FractionSettlementUnavailable:
            gaps.append(ShadowGap(position.trade_id, day, "FRACTION_CLOSE_MISSING"))
            positions.append(position)
            continue
        except ShadowDataError:
            gaps.append(ShadowGap(position.trade_id, day, "MARKET_DATA_INVALID"))
            positions.append(position)
            continue
        except DecimalException:
            gaps.append(ShadowGap(position.trade_id, day, "SHADOW_ARITHMETIC_ERROR"))
            positions.append(position)
            continue
        if outcome.position is not None:
            positions.append(outcome.position)
        if outcome.closed is not None:
            results.append(outcome.closed)
    return replace(state, shadow_positions=tuple(positions), shadow_results=tuple(results), shadow_gaps=tuple(gaps))


def recover_paper_shadow_day(
    state: PaperBrokerState, *, trade_id: str, bar: DailyBar, business_days: Sequence[date],
    tick_group: TickGroup, price_limits: tuple[Decimal, Decimal], fee_rate: Decimal,
) -> PaperBrokerState:
    if (bar.date, PaperStage.CLOSE) not in state.processed_stages:
        raise ValueError("shadow recovery requires an already processed day")
    position = next((item for item in state.shadow_positions if item.trade_id == trade_id), None)
    if position is None:
        raise ValueError("shadow position not found")
    gap = next((item for item in state.shadow_gaps if item.trade_id == trade_id), None)
    if gap is not None:
        if gap.reason == "SHADOW_CALENDAR_INVALID":
            if bar.date > gap.day:
                raise ValueError("earliest shadow gap must be resolved first")
        elif gap.day != bar.date:
            raise ValueError("earliest shadow gap must be resolved first")
    outcome = advance_shadow_day(
        position, bar=bar, business_days=business_days, lower_limit=price_limits[0],
        upper_limit=price_limits[1], tick_group=tick_group, fee_rate=fee_rate,
    )
    positions = tuple(item for item in state.shadow_positions if item.trade_id != trade_id)
    if outcome.position is not None:
        positions += (outcome.position,)
    results = state.shadow_results
    if outcome.closed is not None:
        results += (outcome.closed,)
    gaps = tuple(item for item in state.shadow_gaps if item.trade_id != trade_id)
    if outcome.position is not None:
        days = tuple(business_days)
        next_index = days.index(bar.date) + 1
        closed_days = [processed_day for processed_day, stage in state.processed_stages
                       if stage is PaperStage.CLOSE and processed_day > bar.date]
        if closed_days and next_index < len(days) and days[next_index] <= max(closed_days):
            gaps += (ShadowGap(trade_id, days[next_index], "SHADOW_CATCHUP_REQUIRED"),)
    return replace(
        state, shadow_positions=positions, shadow_results=results,
        shadow_gaps=gaps,
    )
