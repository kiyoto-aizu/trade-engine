from src.application.swing.steps.settlement import reconcile_with_retries
from src.domain.swing.reconciliation import ReconciliationMismatch


def test_reconcile_requires_all_mismatches_to_clear():
    observations = iter([
        ReconciliationMismatch(True, frozenset()),
        ReconciliationMismatch(False, frozenset({"A"})),
        ReconciliationMismatch(False, frozenset({"B"})),
    ])
    delays = []
    result = reconcile_with_retries(lambda: next(observations), delays.append)
    assert delays == [30.0, 30.0]
    assert result.manual_symbols == frozenset({"B"})


def test_reconcile_stops_retrying_when_clear():
    observations = iter([
        ReconciliationMismatch(True, frozenset()),
        ReconciliationMismatch(False, frozenset()),
    ])
    delays = []
    result = reconcile_with_retries(lambda: next(observations), delays.append)
    assert result.is_clear
    assert delays == [30.0]
