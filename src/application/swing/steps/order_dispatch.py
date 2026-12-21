"""意図の記録・停止再確認・送信結果の記録。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Protocol

from src.domain.swing.journal_replay import EventType, IntentSnapshot
from src.domain.swing.models import ReasonCode
from src.domain.swing.order_models import OrderStatus, SendOutcome, SendResult
from src.domain.swing.order_reject_reasons import RejectCategory


class DispatchFrozen(RuntimeError):
    """状態またはジャーナルの保存失敗により送信を停止する。"""


@dataclass(frozen=True)
class DispatchResult:
    intent: IntentSnapshot | None
    stop_reason: ReasonCode | None = None
    reject_category: RejectCategory | None = None


class DispatchStatePort(Protocol):
    def has_conflict(self, intent: IntentSnapshot) -> bool: ...

    def save_intent(self, intent: IntentSnapshot) -> None: ...


class DispatchJournalPort(Protocol):
    def append(self, intent: IntentSnapshot, event: EventType, order_id: str | None = None) -> int: ...


class DispatchClientPort(Protocol):
    def send(self, intent: IntentSnapshot) -> SendResult | None: ...


class DispatchGuardPort(Protocol):
    def check(self, intent: IntentSnapshot) -> ReasonCode | None: ...


def append_dispatch_event(
    journal: DispatchJournalPort, intent: IntentSnapshot, event: EventType, order_id: str | None = None,
) -> int:
    try:
        sequence = journal.append(intent, event, order_id)
    except OSError as error:
        raise DispatchFrozen("intent journal write failed") from error
    if sequence <= intent.applied_sequence:
        raise DispatchFrozen("journal sequence did not advance")
    return sequence


def _save(state: DispatchStatePort, intent: IntentSnapshot) -> None:
    try:
        state.save_intent(intent)
    except OSError as error:
        raise DispatchFrozen("state write failed") from error


def dispatch_intent(
    intent: IntentSnapshot, *, state: DispatchStatePort, journal: DispatchJournalPort,
    client: DispatchClientPort, guard: DispatchGuardPort,
) -> DispatchResult:
    """同じ意図の再送を防ぎ、保存に失敗したら送らない。"""
    if intent.status is not OrderStatus.PLANNED or intent.applied_sequence != 0:
        raise ValueError("dispatch requires a new planned intent")
    if state.has_conflict(intent):
        raise ValueError("conflicting intent already exists")
    reason = guard.check(intent)
    if reason is not None:
        return DispatchResult(None, reason)
    sequence = append_dispatch_event(journal, intent, EventType.INTENT_SAVED)
    saved = replace(intent, status=OrderStatus.INTENT_SAVED, applied_sequence=sequence)
    try:
        _save(state, saved)
    except DispatchFrozen:
        append_dispatch_event(journal, saved, EventType.ABORTED_BEFORE_SEND)
        raise
    guard_checked = False
    try:
        try:
            reason = guard.check(saved)
        except OSError as error:
            raise DispatchFrozen("pre-send guard failed") from error
        guard_checked = True
    finally:
        if not guard_checked:
            aborted_sequence = append_dispatch_event(journal, saved, EventType.ABORTED_BEFORE_SEND)
            _save(state, replace(saved, status=OrderStatus.NOT_SENT, applied_sequence=aborted_sequence))
    if reason is not None:
        sequence = append_dispatch_event(journal, saved, EventType.ABORTED_BEFORE_SEND)
        stopped = replace(saved, status=OrderStatus.NOT_SENT, applied_sequence=sequence)
        _save(state, stopped)
        return DispatchResult(stopped, reason)
    send_completed = False
    try:
        try:
            reply = client.send(saved)
        except OSError:
            reply = SendResult(SendOutcome.UNKNOWN)
        if reply is None:
            reply = SendResult(SendOutcome.UNKNOWN)
        if reply.outcome is SendOutcome.ACCEPTED:
            if not reply.order_id:
                raise DispatchFrozen("accepted order lacks order id")
            event, status = EventType.ACCEPTED, OrderStatus.WORKING
        elif reply.outcome is SendOutcome.REJECTED:
            event, status = EventType.REJECTED, OrderStatus.REJECTED
        elif reply.outcome is SendOutcome.UNKNOWN:
            event, status = EventType.SEND_UNKNOWN, OrderStatus.UNKNOWN
        else:
            raise DispatchFrozen("invalid broker response")
        send_completed = True
    finally:
        if not send_completed:
            unknown_sequence = append_dispatch_event(journal, saved, EventType.SEND_UNKNOWN)
            _save(state, replace(saved, status=OrderStatus.UNKNOWN, applied_sequence=unknown_sequence))
    sequence = append_dispatch_event(journal, saved, event, reply.order_id)
    result = replace(saved, status=status, applied_sequence=sequence, broker_order_id=reply.order_id)
    _save(state, result)
    return DispatchResult(
        result, reject_category=(
            (reply.reject_category or RejectCategory.OTHER) if reply.outcome is SendOutcome.REJECTED else None
        ),
    )
