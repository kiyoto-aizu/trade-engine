"""ペーパーの照合済み台帳から買付・決済を計画する。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal

from src.application.swing.paper_session_models import PaperPhaseInput, PaperRiskLimits, PaperSessionState
from src.application.swing.paper_session_ports import PaperAccountView
from src.application.swing.steps.entry_planning import plan_entry_intents
from src.application.swing.steps.exit_planning import ExitPlanningInput, plan_exit_intents
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import F2_PARAMS_V1, PendingBuy, Phase, PositionValuation, ReasonCode, SignalMode, SizingContext
from src.domain.swing.order_models import ActiveSell, OrderStatus, Side
from src.domain.swing.sizing import calculate_order_cost
from src.domain.swing.tick_size import TickGroup, is_on_tick, round_up_to_tick


def target_day(phase: Phase, day: date, business_days: tuple[date, ...]) -> date:
    if business_days != tuple(sorted(set(business_days))) or day not in business_days:
        raise ValueError("invalid paper business calendar")
    index = business_days.index(day) + (1 if phase is Phase.EVENING else 0)
    if index >= len(business_days):
        raise ValueError("paper calendar lacks target business day")
    return business_days[index]


def plan_paper_exits(
    state: PaperSessionState, account: PaperAccountView, *, phase: Phase, day: date,
    market: PaperPhaseInput, make_id: Callable[[], str],
) -> tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...], frozenset[str]]:
    target = target_day(phase, day, market.business_days)
    positions = []
    skipped = []
    manual = set()
    for position in account.positions:
        if position.symbol in state.stop.manual_symbols:
            continue
        bounds = market.price_limits.get(position.symbol)
        group = market.tick_groups.get(position.symbol)
        if bounds is None or group is None:
            skipped.append((position.symbol, ReasonCode.NO_TRADE_DATA_MISSING))
            continue
        if (
            not isinstance(group, TickGroup)
            or not position.target_price.is_finite() or position.target_price <= 0
            or not all(value.is_finite() and value > 0 for value in bounds)
            or bounds[0] > bounds[1] or not all(is_on_tick(value, group) for value in bounds)
        ):
            manual.add(position.symbol)
            skipped.append((position.symbol, ReasonCode.MANUAL_REQUIRED))
            continue
        active = tuple(
            ActiveSell(intent.status, intent.details.expires_on)
            for intent in state.intents
            if intent.symbol == position.symbol and intent.side is Side.SELL and intent.details is not None
        )
        positions.append(ExitPlanningInput(
            position.symbol, position.quantity, position.entry_day, round_up_to_tick(position.target_price, group),
            bounds[0], bounds[1], group, market.is_half_day, active,
        ))
    planned = plan_exit_intents(
        positions=positions, target_day=target, business_days=market.business_days, phase=phase,
        now=market.now, make_id=make_id,
    )
    return planned.intents, (*skipped, *planned.skipped), frozenset(manual)


def plan_paper_entries(
    state: PaperSessionState, account: PaperAccountView, *, phase: Phase, day: date,
    market: PaperPhaseInput, limits: PaperRiskLimits, fee_rate: Decimal, make_id: Callable[[], str],
) -> tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...]]:
    target = target_day(phase, day, market.business_days)
    target_index = market.business_days.index(target)
    if market.signal is None or target_index == 0 or market.signal.signal_date != market.business_days[target_index - 1]:
        return (), (("", ReasonCode.NO_TRADE_DATA_MISSING),)
    if market.signal.mode is not SignalMode.PRODUCTION or market.signal.params_version != F2_PARAMS_V1.version:
        raise ValueError("paper signal mode or parameter version mismatch")
    valuations = []
    for position in account.positions:
        mark = market.mark_prices.get(position.symbol)
        if mark is None or not mark.is_finite() or mark <= 0:
            return (), ((position.symbol, ReasonCode.NO_TRADE_DATA_MISSING),)
        valuations.append(PositionValuation(position.symbol, position.quantity, mark))
    relevant = tuple(
        intent for intent in state.intents
        if intent.side is Side.BUY and intent.details is not None and intent.details.target_day == target
        and intent.status not in {OrderStatus.PLANNED, OrderStatus.NOT_SENT}
    )
    pending = tuple(
        PendingBuy(intent.symbol, calculate_order_cost(intent.quantity, intent.details.price, fee_rate),
                   intent.status is OrderStatus.UNKNOWN)
        for intent in state.intents
        if intent.side is Side.BUY and intent.details is not None
        and intent.status in {OrderStatus.INTENT_SAVED, OrderStatus.WORKING, OrderStatus.UNKNOWN}
    )
    sizing = SizingContext(
        ledger_cash=state.ledger.cash, positions=tuple(valuations), pending_buys=pending,
        excluded_codes=frozenset(intent.symbol for intent in relevant),
        remaining_new_entries=max(0, limits.max_new_entries - len(relevant)),
        max_positions=limits.max_positions, max_order_amount=limits.max_order_amount, fee_rate=fee_rate,
    )
    unavailable = tuple(
        candidate.code for candidate in market.signal.candidates
        if candidate.code not in market.tick_groups or candidate.code not in market.price_limits
    )
    signal = replace(market.signal, candidates=tuple(
        candidate for candidate in market.signal.candidates if candidate.code not in unavailable
    ))
    planned = plan_entry_intents(
        signal=signal, context=sizing, target_day=target, phase=phase, now=market.now, make_id=make_id,
    )
    if planned.no_trade_reason is not None:
        return (), (("", planned.no_trade_reason),)
    skipped = tuple((symbol, ReasonCode.NO_TRADE_DATA_MISSING) for symbol in unavailable)
    if planned.sizing is not None:
        skipped += tuple((skip.code, skip.reason) for skip in planned.sizing.skips)
    return planned.intents, skipped
