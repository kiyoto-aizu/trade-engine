"""epoch と意図ごとの番号に基づくジャーナル復元の純粋な規則。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from enum import StrEnum

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, Phase
from src.domain.swing.order_models import OrderStatus, OrderType, Side


class EventType(StrEnum):
    INTENT_SAVED = "INTENT_SAVED"
    ACCEPTED = "ACCEPTED"
    SEND_UNKNOWN = "SEND_UNKNOWN"
    ABORTED_BEFORE_SEND = "ABORTED_BEFORE_SEND"
    REJECTED = "REJECTED"
    CLOSED = "CLOSED"


@dataclass(frozen=True)
class IntentDetails:
    order_type: OrderType
    price: Decimal
    target_day: date
    expires_on: date
    planned_phase: Phase
    saved_at: datetime


@dataclass(frozen=True)
class IntentSnapshot:
    intent_id: str
    symbol: str
    side: Side
    quantity: int
    status: OrderStatus
    details: IntentDetails | None = None
    applied_sequence: int = 0
    broker_order_id: str | None = None
    applied_quantity: int = 0
    applied_amount: Decimal = Decimal(0)
    closed_on: date | None = None
    last_fill_on: date | None = None


@dataclass(frozen=True)
class JournalRecord:
    epoch: str
    sequence: int
    intent_id: str
    event: EventType
    intent: IntentSnapshot | None = None
    broker_order_id: str | None = None
    terminal_status: OrderStatus | None = None
    filled_quantity: int | None = None
    filled_amount: Decimal | None = None
    closed_on: date | None = None
    last_fill_on: date | None = None


@dataclass(frozen=True)
class FillDelta:
    intent_id: str
    symbol: str
    side: Side
    quantity: int
    amount: Decimal
    last_fill_on: date | None
    closed_on: date


@dataclass(frozen=True)
class ReplayResult:
    intents: Mapping[str, IntentSnapshot]
    deltas: tuple[FillDelta, ...]
    manual_symbols: frozenset[str]


_TERMINAL = frozenset({
    OrderStatus.FILLED, OrderStatus.CLOSED_PARTIAL, OrderStatus.EXPIRED,
    OrderStatus.CANCELLED, OrderStatus.NOT_SENT,
})
_FINISHED = _TERMINAL | {OrderStatus.REJECTED}
_PENDING = frozenset({OrderStatus.PLANNED, OrderStatus.INTENT_SAVED, OrderStatus.UNKNOWN})
_EVENT_PREDECESSORS = {
    EventType.INTENT_SAVED: frozenset({OrderStatus.PLANNED, OrderStatus.INTENT_SAVED}),
    EventType.ACCEPTED: _PENDING,
    EventType.SEND_UNKNOWN: _PENDING,
    EventType.ABORTED_BEFORE_SEND: _PENDING,
    EventType.REJECTED: _PENDING,
    EventType.CLOSED: _PENDING | {OrderStatus.WORKING, OrderStatus.CANCEL_PENDING},
}


def _validate_snapshot(intent: IntentSnapshot) -> None:
    if (
        not intent.intent_id or not intent.symbol or not isinstance(intent.side, Side)
        or intent.quantity <= 0 or intent.applied_sequence < 0
        or intent.applied_quantity < 0 or intent.applied_quantity > intent.quantity
        or not intent.applied_amount.is_finite() or intent.applied_amount < 0
        or (intent.applied_quantity == 0) != (intent.applied_amount == 0)
    ):
        raise ValueError("invalid intent snapshot")
    if intent.details is None:
        if intent.status not in _FINISHED:
            raise ValueError("nonterminal intent requires full details")
    else:
        details = intent.details
        if (
            not isinstance(details.order_type, OrderType) or not isinstance(details.planned_phase, Phase)
            or not details.price.is_finite() or details.price < 0
            or details.expires_on < details.target_day or details.saved_at.utcoffset() is None
        ):
            raise ValueError("invalid intent details")


def _validate_records(epoch: str, records: Sequence[JournalRecord]) -> tuple[JournalRecord, ...]:
    if not epoch:
        raise ValueError("missing journal epoch")
    by_sequence: dict[int, JournalRecord] = {}
    for record in records:
        if record.epoch != epoch:
            raise ValueError("journal epoch mismatch: freeze")
        if record.sequence <= 0 or not record.intent_id or not isinstance(record.event, EventType):
            raise ValueError("invalid journal record")
        if record.sequence in by_sequence and by_sequence[record.sequence] != record:
            raise ValueError("conflicting journal sequence: freeze")
        by_sequence[record.sequence] = record
    return tuple(by_sequence[index] for index in sorted(by_sequence))


def _apply_closed(
    intent: IntentSnapshot, record: JournalRecord,
) -> tuple[IntentSnapshot, FillDelta | None, bool]:
    quantity, amount = record.filled_quantity, record.filled_amount
    if (
        record.terminal_status not in _TERMINAL or quantity is None or amount is None
        or quantity < 0 or quantity > intent.quantity or not amount.is_finite() or amount < 0
        or (quantity == 0) != (amount == 0) or record.closed_on is None
        or (quantity == 0) != (record.last_fill_on is None)
        or (record.last_fill_on is not None and record.last_fill_on > record.closed_on)
        or (record.terminal_status is OrderStatus.FILLED and quantity != intent.quantity)
        or (record.terminal_status in {OrderStatus.NOT_SENT, OrderStatus.EXPIRED} and quantity != 0)
        or (record.terminal_status is OrderStatus.CLOSED_PARTIAL and not 0 < quantity < intent.quantity)
    ):
        raise ValueError("invalid CLOSED record")
    delta_qty = quantity - intent.applied_quantity
    with localcontext(EXACT_DECIMAL_CONTEXT):
        delta_amount = amount - intent.applied_amount
    if delta_qty < 0 or delta_amount < 0 or (delta_qty == 0) != (delta_amount == 0):
        return replace(intent, status=OrderStatus.MANUAL_REQUIRED), None, True
    updated = replace(
        intent, status=record.terminal_status, applied_sequence=record.sequence,
        applied_quantity=quantity, applied_amount=amount, closed_on=record.closed_on,
        last_fill_on=record.last_fill_on,
        broker_order_id=record.broker_order_id or intent.broker_order_id,
    )
    delta = FillDelta(
        intent.intent_id, intent.symbol, intent.side, delta_qty, delta_amount,
        record.last_fill_on, record.closed_on,
    )
    return updated, delta, False


def _find_intent(result: Mapping[str, IntentSnapshot], record: JournalRecord) -> IntentSnapshot:
    current = result.get(record.intent_id)
    if current is not None:
        return current
    if record.event is not EventType.INTENT_SAVED or record.intent is None:
        raise ValueError("missing initial intent")
    current = record.intent
    _validate_snapshot(current)
    if current.intent_id != record.intent_id or current.applied_sequence != 0:
        raise ValueError("invalid initial intent")
    return current


def _apply_held(
    current: IntentSnapshot, record: JournalRecord,
) -> tuple[IntentSnapshot, FillDelta | None]:
    if record.event is EventType.ACCEPTED:
        if not record.broker_order_id or (
            current.broker_order_id and current.broker_order_id != record.broker_order_id
        ):
            raise ValueError("invalid accepted order id")
        return replace(current, broker_order_id=record.broker_order_id), None
    if record.event is EventType.CLOSED and record.sequence > current.applied_sequence:
        updated, delta, _ = _apply_closed(current, record)
        return updated, delta
    return current, None


def _advance_intent(
    current: IntentSnapshot, record: JournalRecord,
) -> tuple[IntentSnapshot, FillDelta | None, bool]:
    if current.status in _FINISHED:
        raise ValueError("journal record follows terminal intent")
    if record.event is EventType.INTENT_SAVED and current.applied_sequence:
        raise ValueError("duplicate initial intent")
    if current.status not in _EVENT_PREDECESSORS[record.event]:
        raise ValueError("invalid journal transition")
    if record.event is EventType.CLOSED:
        return _apply_closed(current, record)
    status = {
        EventType.INTENT_SAVED: OrderStatus.UNKNOWN,
        EventType.SEND_UNKNOWN: OrderStatus.UNKNOWN,
        EventType.ACCEPTED: OrderStatus.WORKING,
        EventType.ABORTED_BEFORE_SEND: OrderStatus.NOT_SENT,
        EventType.REJECTED: OrderStatus.REJECTED,
    }[record.event]
    if record.event is EventType.ACCEPTED and not record.broker_order_id:
        raise ValueError("accepted record requires broker order id")
    return replace(
        current, status=status, applied_sequence=record.sequence,
        broker_order_id=record.broker_order_id or current.broker_order_id,
    ), None, False


def replay_journal(
    epoch: str, intents: Mapping[str, IntentSnapshot], records: Sequence[JournalRecord],
    *, manual_symbols: frozenset[str],
) -> ReplayResult:
    """状態が正常な live の場合だけ呼ぶ。paper は epoch を確認して復元しない。"""
    ordered = _validate_records(epoch, records)
    result = dict(intents)
    for key, value in result.items():
        _validate_snapshot(value)
        if key != value.intent_id:
            raise ValueError("intent key mismatch")
    deltas: list[FillDelta] = []
    if any(not symbol for symbol in manual_symbols):
        raise ValueError("invalid manual symbol")
    manual = set(manual_symbols) | {
        value.symbol for value in result.values() if value.status is OrderStatus.MANUAL_REQUIRED
    }
    blocked_intents = {key for key, value in result.items() if value.status is OrderStatus.MANUAL_REQUIRED}
    for record in ordered:
        current = _find_intent(result, record)
        if record.intent_id in blocked_intents:
            updated, delta = _apply_held(current, record)
            result[record.intent_id] = updated
            if delta is not None:
                deltas.append(delta)
            continue
        if record.sequence <= current.applied_sequence:
            continue
        updated, delta, is_manual = _advance_intent(current, record)
        if is_manual:
            manual.add(current.symbol)
            blocked_intents.add(record.intent_id)
        if delta is not None:
            deltas.append(delta)
        result[record.intent_id] = updated
    for key, current in result.items():
        if current.status is OrderStatus.INTENT_SAVED:
            result[key] = replace(current, status=OrderStatus.UNKNOWN)
    return ReplayResult(result, tuple(deltas), frozenset(manual))


def count_newer_paper_records(
    epoch: str, intents: Mapping[str, IntentSnapshot], records: Sequence[JournalRecord],
) -> int:
    """ペーパーではブローカーと一体の状態を変更せず、新しい記録を数える。"""
    ordered = _validate_records(epoch, records)
    return sum(
        1 for record in ordered
        if record.sequence > (intents[record.intent_id].applied_sequence if record.intent_id in intents else 0)
    )
