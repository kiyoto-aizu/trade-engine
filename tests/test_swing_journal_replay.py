from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from src.domain.swing.journal_replay import (
    EventType, IntentDetails, IntentSnapshot, JournalRecord, count_newer_paper_records, replay_journal,
)
from src.domain.swing.models import Phase
from src.domain.swing.order_models import OrderStatus, OrderType, Side

DAY = date(2030, 1, 7)
EPOCH = "test-epoch"


def saved(intent_id="a"):
    details = IntentDetails(OrderType.OPEN_LIMIT_MORNING, Decimal("10"), DAY, DAY,
                            Phase.PRE_OPEN, datetime(2030, 1, 7, tzinfo=timezone.utc))
    return IntentSnapshot(intent_id, "A", Side.BUY, 100, OrderStatus.INTENT_SAVED, details)


def event(number, event_type, intent_id="a", **kwargs):
    return JournalRecord(EPOCH, number, intent_id, event_type, **kwargs)


def test_recovery_uses_per_intent_sequence_and_deduplicates_archives():
    a = replace(saved(), status=OrderStatus.INTENT_SAVED, applied_sequence=10)
    b = replace(saved("b"), status=OrderStatus.WORKING, applied_sequence=20)
    abort = event(11, EventType.ABORTED_BEFORE_SEND)
    result = replay_journal(EPOCH, {"a": a, "b": b}, [abort, abort], manual_symbols=frozenset())
    assert result.intents["a"].status is OrderStatus.NOT_SENT
    assert result.intents["b"] == b
    assert replay_journal(EPOCH, result.intents, [abort], manual_symbols=result.manual_symbols).intents == result.intents


def test_saved_intent_without_later_record_becomes_unknown():
    initial = event(1, EventType.INTENT_SAVED, intent=saved())
    state = replace(saved(), applied_sequence=1)
    result = replay_journal(EPOCH, {"a": state}, [initial], manual_symbols=frozenset())
    assert result.intents["a"].status is OrderStatus.UNKNOWN


def test_reconstruct_and_apply_closed_delta_once():
    initial = event(1, EventType.INTENT_SAVED, intent=saved())
    accepted = event(2, EventType.ACCEPTED, broker_order_id="paper-1")
    closed = event(3, EventType.CLOSED, terminal_status=OrderStatus.FILLED,
                   filled_quantity=100, filled_amount=Decimal("1000"),
                   closed_on=DAY, last_fill_on=DAY)
    result = replay_journal(EPOCH, {}, [closed, accepted, initial], manual_symbols=frozenset())
    assert result.intents["a"].status is OrderStatus.FILLED
    assert (result.deltas[0].quantity, result.deltas[0].amount) == (100, Decimal("1000"))
    assert replay_journal(EPOCH, result.intents, [initial, accepted, closed],
                          manual_symbols=result.manual_symbols).deltas == ()

    partial = replace(saved(), status=OrderStatus.WORKING, applied_sequence=2,
                      applied_quantity=50, applied_amount=Decimal("500"))
    result = replay_journal(EPOCH, {"a": partial}, [closed], manual_symbols=frozenset())
    assert (result.deltas[0].quantity, result.deltas[0].amount) == (50, Decimal("500"))
    inconsistent = replace(partial, applied_amount=Decimal("1100"))
    result = replay_journal(EPOCH, {"a": inconsistent}, [closed], manual_symbols=frozenset())
    assert result.manual_symbols == frozenset({"A"})
    assert result.intents["a"].status is OrderStatus.MANUAL_REQUIRED
    assert result.deltas == ()


def test_recovery_freezes_epoch_mismatch_and_conflicting_duplicate():
    initial = event(1, EventType.INTENT_SAVED, intent=saved())
    with pytest.raises(ValueError, match="epoch"):
        replay_journal(EPOCH, {}, [replace(initial, epoch="old")], manual_symbols=frozenset())
    with pytest.raises(ValueError, match="sequence"):
        replay_journal(EPOCH, {}, [initial, event(1, EventType.REJECTED)], manual_symbols=frozenset())
    with pytest.raises(ValueError, match="missing initial"):
        replay_journal(EPOCH, {}, [event(2, EventType.ACCEPTED, broker_order_id="one")],
                       manual_symbols=frozenset())
    state = replace(saved(), status=OrderStatus.WORKING, applied_sequence=2)
    with pytest.raises(ValueError, match="transition"):
        replay_journal(EPOCH, {"a": state}, [event(3, EventType.ABORTED_BEFORE_SEND)],
                       manual_symbols=frozenset())


def test_paper_counts_but_does_not_apply_new_records():
    a = replace(saved(), applied_sequence=1)
    records = [event(1, EventType.INTENT_SAVED, intent=saved()),
               event(2, EventType.ACCEPTED, broker_order_id="one")]
    assert count_newer_paper_records(EPOCH, {"a": a}, records) == 1
    assert a.status is OrderStatus.INTENT_SAVED
    with pytest.raises(ValueError, match="epoch"):
        count_newer_paper_records(EPOCH, {"a": a}, [replace(records[1], epoch="old")])


def test_missing_intent_on_held_symbol_does_not_block_other_symbols():
    held = replace(saved(), status=OrderStatus.MANUAL_REQUIRED, applied_sequence=1)
    second = replace(saved("b"), symbol="A")
    other = replace(saved("c"), symbol="B")
    records = [
        event(2, EventType.INTENT_SAVED, "b", intent=second),
        event(3, EventType.ACCEPTED, "b", broker_order_id="b-order"),
        event(4, EventType.CLOSED, "b", terminal_status=OrderStatus.FILLED,
              filled_quantity=100, filled_amount=Decimal("1000"), closed_on=DAY, last_fill_on=DAY),
        event(5, EventType.INTENT_SAVED, "c", intent=other),
        event(6, EventType.ACCEPTED, "c", broker_order_id="c-order"),
    ]
    result = replay_journal(EPOCH, {"a": held}, records, manual_symbols=frozenset({"A"}))
    assert result.intents["b"].status is OrderStatus.FILLED
    assert result.intents["b"].broker_order_id == "b-order"
    assert result.deltas[0].quantity == 100
    assert result.intents["c"].status is OrderStatus.WORKING
    assert result.manual_symbols == frozenset({"A"})


def test_held_intent_recovers_consistent_terminal_fill_without_releasing_hold():
    held = replace(saved(), status=OrderStatus.MANUAL_REQUIRED, applied_sequence=2)
    closed = event(3, EventType.CLOSED, terminal_status=OrderStatus.FILLED,
                   filled_quantity=100, filled_amount=Decimal("1000"),
                   closed_on=DAY, last_fill_on=DAY, broker_order_id="held-order")
    result = replay_journal(EPOCH, {"a": held}, [closed], manual_symbols=frozenset({"A"}))
    assert result.manual_symbols == frozenset({"A"})
    assert result.intents["a"].broker_order_id == "held-order"
    assert result.deltas[0].quantity == 100
    again = replay_journal(EPOCH, result.intents, [closed], manual_symbols=result.manual_symbols)
    assert again.manual_symbols == frozenset({"A"})
    assert again.deltas == ()
