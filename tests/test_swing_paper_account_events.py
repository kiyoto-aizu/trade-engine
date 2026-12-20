from dataclasses import replace
from decimal import Decimal

import pytest

from src.domain.swing.paper_account_events import PaperLedger, account_event, apply_account_events


def event(sequence, before, after, positions_before, positions_after):
    return account_event(
        sequence=sequence, cash_before=Decimal(before), cash_after=Decimal(after),
        positions_before=positions_before, positions_after=positions_after,
    )


def test_events_apply_once_even_when_old_records_are_replayed():
    first = event(1, "1000", "800", {}, {"A": 2})
    second = event(2, "800", "1005", {"A": 2}, {})
    initial = PaperLedger(Decimal("1000"), {})
    after_first = apply_account_events(initial, (first,))
    restored = apply_account_events(after_first, (first, second))
    assert restored == PaperLedger(Decimal("1005"), {}, 2, (first, second))
    assert apply_account_events(restored, (first, second)) == restored


def test_gap_and_inconsistent_position_stop_reconciliation():
    first = event(1, "1000", "800", {}, {"A": 2})
    second = event(2, "800", "1005", {"A": 2}, {})
    with pytest.raises(ValueError, match="match ledger"):
        apply_account_events(PaperLedger(Decimal("1000"), {}), (second,))
    corrupted = replace(second, positions=(replace(second.positions[0], before=3),))
    with pytest.raises(ValueError, match="position mismatch"):
        apply_account_events(PaperLedger(Decimal("1000"), {}), (first, corrupted))


def test_no_change_creates_no_event():
    assert event(1, "1000", "1000", {"A": 2}, {"A": 2}) is None


def test_changed_or_rolled_back_event_history_is_rejected():
    first = event(1, "1000", "800", {}, {"A": 2})
    ledger = apply_account_events(PaperLedger(Decimal("1000"), {}), (first,))
    divergent = event(1, "1000", "800", {}, {"B": 2})
    with pytest.raises(ValueError, match="history changed"):
        apply_account_events(ledger, (divergent,))
    with pytest.raises(ValueError, match="history changed"):
        apply_account_events(ledger, ())
