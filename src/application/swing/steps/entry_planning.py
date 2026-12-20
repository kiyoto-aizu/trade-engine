"""確定したシグナルから寄指の意図を組み立てる。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from src.domain.swing.journal_replay import IntentDetails, IntentSnapshot
from src.domain.swing.models import EntryPlanResult, Phase, ReasonCode, SignalDecision, SizingContext
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.sizing import plan_entries, to_entry_requests


@dataclass(frozen=True)
class PlannedEntries:
    intents: tuple[IntentSnapshot, ...]
    sizing: EntryPlanResult | None
    no_trade_reason: ReasonCode | None


def plan_entry_intents(
    *, signal: SignalDecision, context: SizingContext, target_day: date,
    phase: Phase, now: datetime, make_id: Callable[[], str],
) -> PlannedEntries:
    if target_day <= signal.signal_date or now.utcoffset() is None:
        raise ValueError("invalid entry target day or time")
    if not isinstance(phase, Phase) or phase not in {Phase.EVENING, Phase.PRE_OPEN}:
        raise ValueError("invalid entry phase")
    if signal.no_trade_reason is not None:
        return PlannedEntries((), None, signal.no_trade_reason)
    sizing = plan_entries(to_entry_requests(signal.candidates), context)
    intents = tuple(
        IntentSnapshot(
            intent_id=make_id(), symbol=entry.code, side=Side.BUY, quantity=entry.quantity,
            status=OrderStatus.PLANNED,
            details=IntentDetails(OrderType.OPEN_LIMIT_MORNING, entry.limit_price, target_day,
                                  target_day, phase, now),
        )
        for entry in sizing.plans
    )
    if len({intent.intent_id for intent in intents}) != len(intents) or any(not item.intent_id for item in intents):
        raise ValueError("invalid or duplicate intent id")
    return PlannedEntries(intents, sizing, None)
