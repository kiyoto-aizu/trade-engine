from decimal import Decimal

import pytest

from src.domain.swing.models import ReasonCode
from src.domain.swing.research_entry import ResearchEntryCandidate, simulate_research_entry_queue


def candidate(code, price):
    return ResearchEntryCandidate(code, None if price is None else Decimal(price))


def run(candidates, **changes):
    args = dict(
        held_codes=frozenset(), prior_equity=Decimal("300000"), available_cash=Decimal("300000"),
        max_positions=3, max_order_amount=Decimal("200000"), fee_rate=Decimal("0.00105"),
    )
    args.update(changes)
    return simulate_research_entry_queue(candidates, **args)


def test_missing_open_and_too_expensive_candidates_pass_the_slot_down():
    result = run([
        candidate("a", None), candidate("b", "2000"), candidate("c", "100"),
        candidate("d", "100"), candidate("e", "100"), candidate("f", "100"),
    ])
    assert [fill.code for fill in result.fills] == ["c", "d", "e"]
    assert [(skip.code, skip.reason) for skip in result.skips] == [
        ("a", ReasonCode.ENTRY_NOT_OPENED), ("b", ReasonCode.SIZE_BELOW_LOT),
        ("f", ReasonCode.SLOT_FULL),
    ]
    assert result.remaining_cash == Decimal("300000") - sum(fill.cost for fill in result.fills)
    assert all(fill.quantity % 100 == 0 for fill in result.fills)
    assert all(fill.cost == fill.quantity * fill.price * Decimal("1.00105") for fill in result.fills)


def test_held_position_is_excluded_and_remaining_cash_limits_subsequent_fills():
    result = run(
        [candidate("a", "100"), candidate("b", "100"), candidate("c", "100")],
        held_codes=frozenset({"a"}), prior_equity=Decimal("300000"), available_cash=Decimal("15000"),
    )
    assert [(skip.code, skip.reason) for skip in result.skips] == [
        ("a", ReasonCode.ALREADY_HELD), ("c", ReasonCode.SIZE_BELOW_LOT),
    ]
    assert len(result.fills) == 1
    assert result.fills[0].quantity == 100
    assert result.remaining_cash == Decimal("4989.50000")


def test_exact_lot_boundary_accounts_for_buy_fee():
    candidates = [candidate("a", "100")]
    assert not run(candidates, available_cash=Decimal("10010.49")).fills
    assert run(candidates, available_cash=Decimal("10010.50")).fills[0].quantity == 100


@pytest.mark.parametrize("changes", [
    {"max_positions": 0}, {"fee_rate": Decimal("-0.1")},
    {"available_cash": Decimal("NaN")}, {"held_codes": frozenset({"a", "b", "c", "d"})},
])
def test_rejects_invalid_settings(changes):
    with pytest.raises(ValueError, match="settings"):
        run([candidate("a", "100")], **changes)


def test_rejects_duplicate_and_invalid_candidates():
    with pytest.raises(ValueError, match="duplicate"):
        run([candidate("a", "100"), candidate("a", None)])
    with pytest.raises(ValueError, match="candidate"):
        run([candidate("a", "-1")])
