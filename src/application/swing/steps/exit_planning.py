"""保有ごとの決済意図を組み立てる。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from src.domain.swing.exit_plan import plan_exit
from src.domain.swing.journal_replay import IntentDetails, IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import ActiveSell, OrderStatus, Side
from src.domain.swing.tick_size import TickGroup


@dataclass(frozen=True)
class ExitPlanningInput:
    symbol: str
    quantity: int
    entry_day: date
    target_price: Decimal
    lower_limit: Decimal
    upper_limit: Decimal
    tick_group: TickGroup
    is_half_day: bool
    active_sells: tuple[ActiveSell, ...] = ()


@dataclass(frozen=True)
class PlannedExits:
    intents: tuple[IntentSnapshot, ...]
    skipped: tuple[tuple[str, ReasonCode], ...]


def plan_exit_intents(
    *, positions: Sequence[ExitPlanningInput], target_day: date, business_days: Sequence[date],
    phase: Phase, now: datetime, make_id: Callable[[], str],
) -> PlannedExits:
    if now.utcoffset() is None or not isinstance(phase, Phase) or phase is Phase.AFTER_CLOSE:
        raise ValueError("invalid exit phase or time")
    intents: list[IntentSnapshot] = []
    skipped: list[tuple[str, ReasonCode]] = []
    symbols: set[str] = set()
    for position in positions:
        if not position.symbol or position.quantity <= 0 or position.symbol in symbols:
            raise ValueError("invalid or duplicate position")
        symbols.add(position.symbol)
        order, reason = plan_exit(
            entry_day=position.entry_day, target_day=target_day, business_days=business_days,
            target_price=position.target_price, lower_limit=position.lower_limit,
            upper_limit=position.upper_limit, tick_group=position.tick_group,
            is_half_day=position.is_half_day, active_sells=position.active_sells,
        )
        if reason is not None:
            skipped.append((position.symbol, reason))
        if order is not None:
            intents.append(IntentSnapshot(
                make_id(), position.symbol, Side.SELL, position.quantity, OrderStatus.PLANNED,
                IntentDetails(order.order_type, order.price, target_day, order.expires_on, phase, now),
            ))
    if len({intent.intent_id for intent in intents}) != len(intents) or any(not item.intent_id for item in intents):
        raise ValueError("invalid or duplicate intent id")
    return PlannedExits(tuple(intents), tuple(skipped))
