from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from src.application.swing.steps.order_dispatch import (
    DispatchFrozen, SendOutcome, SendResult, dispatch_intent,
)
from src.domain.swing.journal_replay import EventType, IntentDetails, IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import OrderStatus, OrderType, Side


class State:
    def __init__(self, fail=False):
        self.saved = []
        self.fail = fail

    def has_conflict(self, intent):
        return bool(self.saved)

    def save_intent(self, intent):
        if self.fail:
            raise OSError("synthetic")
        self.saved.append(intent)


class Journal:
    def __init__(self, fail_at=None):
        self.events = []
        self.fail_at = fail_at

    def append(self, intent, event, order_id=None):
        if len(self.events) == self.fail_at:
            raise OSError("synthetic")
        self.events.append((event, order_id))
        return len(self.events)


class Client:
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def send(self, intent):
        self.calls += 1
        return self.reply


class Guard:
    def __init__(self, reasons):
        self.reasons = iter(reasons)

    def check(self, intent):
        return next(self.reasons)


def planned():
    day = date(2030, 1, 7)
    details = IntentDetails(OrderType.OPEN_LIMIT_MORNING, Decimal("10"), day, day,
                            Phase.PRE_OPEN, datetime(2030, 1, 7, tzinfo=timezone.utc))
    return IntentSnapshot("a", "A", Side.BUY, 100, OrderStatus.PLANNED, details)


def test_dispatch_persists_intent_before_send_and_rejects_repeated_intent():
    state, journal, client = State(), Journal(), Client(SendResult(SendOutcome.ACCEPTED, "one"))
    result = dispatch_intent(planned(), state=state, journal=journal, client=client, guard=Guard([None, None]))
    assert [event for event, _ in journal.events] == [EventType.INTENT_SAVED, EventType.ACCEPTED]
    assert [entry.status for entry in state.saved] == [OrderStatus.INTENT_SAVED, OrderStatus.WORKING]
    assert result.intent.broker_order_id == "one"
    with pytest.raises(ValueError, match="conflicting"):
        dispatch_intent(planned(), state=state, journal=journal, client=client, guard=Guard([]))
    assert client.calls == 1


def test_stop_after_save_records_aborted_and_does_not_send():
    state, journal, client = State(), Journal(), Client(None)
    result = dispatch_intent(planned(), state=state, journal=journal, client=client,
                             guard=Guard([None, ReasonCode.EMERGENCY_STOP]))
    assert result.intent.status is OrderStatus.NOT_SENT
    assert journal.events[-1][0] is EventType.ABORTED_BEFORE_SEND
    assert client.calls == 0


def test_persistence_failures_stop_before_sending():
    client, journal = Client(None), Journal()
    with pytest.raises(DispatchFrozen):
        dispatch_intent(planned(), state=State(fail=True), journal=journal, client=client, guard=Guard([None]))
    assert [event for event, _ in journal.events] == [EventType.INTENT_SAVED, EventType.ABORTED_BEFORE_SEND]
    assert client.calls == 0
    with pytest.raises(DispatchFrozen):
        dispatch_intent(planned(), state=State(), journal=Journal(fail_at=0),
                        client=client, guard=Guard([None]))
    assert client.calls == 0


def test_missing_reply_is_unknown_and_remains_reserved():
    state, journal, client = State(), Journal(), Client(None)
    result = dispatch_intent(planned(), state=state, journal=journal, client=client, guard=Guard([None, None]))
    assert result.intent.status is OrderStatus.UNKNOWN
    assert journal.events[-1][0] is EventType.SEND_UNKNOWN
    with pytest.raises(ValueError):
        dispatch_intent(replace(planned(), status=OrderStatus.UNKNOWN),
                        state=state, journal=journal, client=client, guard=Guard([]))


def test_guard_failure_before_send_aborts():
    class FailingGuard:
        def __init__(self):
            self.calls = 0

        def check(self, intent):
            self.calls += 1
            if self.calls == 2:
                raise OSError("synthetic")
            return None

    journal, client = Journal(), Client(None)
    with pytest.raises(DispatchFrozen, match="guard"):
        dispatch_intent(planned(), state=State(), journal=journal, client=client, guard=FailingGuard())
    assert journal.events[-1][0] is EventType.ABORTED_BEFORE_SEND
    assert client.calls == 0


def test_unexpected_guard_and_send_errors_are_recorded_and_propagate():
    class GuardError:
        def __init__(self):
            self.calls = 0

        def check(self, intent):
            self.calls += 1
            if self.calls == 2:
                raise ValueError("synthetic guard")
            return None

    state, journal, client = State(), Journal(), Client(None)
    with pytest.raises(ValueError, match="guard"):
        dispatch_intent(planned(), state=state, journal=journal, client=client, guard=GuardError())
    assert journal.events[-1][0] is EventType.ABORTED_BEFORE_SEND
    assert state.saved[-1].status is OrderStatus.NOT_SENT
    assert client.calls == 0

    class ClientError:
        def send(self, intent):
            raise ValueError("synthetic parse error")

    state, journal = State(), Journal()
    with pytest.raises(ValueError, match="parse"):
        dispatch_intent(planned(), state=state, journal=journal, client=ClientError(), guard=Guard([None, None]))
    assert journal.events[-1][0] is EventType.SEND_UNKNOWN
    assert state.saved[-1].status is OrderStatus.UNKNOWN


def test_missing_order_id_after_send_is_unknown():
    state, journal, client = State(), Journal(), Client(SendResult(SendOutcome.ACCEPTED))
    with pytest.raises(DispatchFrozen, match="order id"):
        dispatch_intent(planned(), state=state, journal=journal, client=client, guard=Guard([None, None]))
    assert journal.events[-1][0] is EventType.SEND_UNKNOWN
    assert state.saved[-1].status is OrderStatus.UNKNOWN
