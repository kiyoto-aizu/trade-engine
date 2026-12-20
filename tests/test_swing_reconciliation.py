from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.domain.swing.order_models import OrderType, Side
from src.domain.swing.order_type_mapping import InquiryOrderType
from src.domain.swing.reconciliation import (
    BrokerOrder, MatchKind, UnknownIntent, compare_account, match_unknown,
    missing_buy_is_not_sent, missing_sell_is_not_sent,
)

NOW = datetime(2030, 1, 7, tzinfo=timezone.utc)


def test_unknown_match_uses_mapping_and_saved_time():
    intent = UnknownIntent("A", Side.BUY, 100, Decimal("10"), OrderType.OPEN_LIMIT_MORNING, NOW)
    old = BrokerOrder("old", "A", Side.BUY, 100, Decimal("10"), InquiryOrderType.OPEN, NOW - timedelta(seconds=1))
    match = BrokerOrder("one", "A", Side.BUY, 100, Decimal("10"), InquiryOrderType.OPEN, NOW)
    other_type = BrokerOrder("wrong", "A", Side.BUY, 100, Decimal("10"), InquiryOrderType.REGULAR, NOW)
    assert match_unknown(intent, [old, other_type]).kind is MatchKind.NONE
    assert match_unknown(intent, [old, match, other_type]).order_id == "one"
    second = BrokerOrder("two", "A", Side.BUY, 100, Decimal("10"), InquiryOrderType.OPEN, NOW)
    assert match_unknown(intent, [match, second]).kind is MatchKind.MULTIPLE
    with pytest.raises(ValueError):
        match_unknown(intent, [match, match])


def test_unknown_not_sent_needs_complete_evidence():
    assert not missing_buy_is_not_sent(match=MatchKind.NONE, is_after_morning=False, is_position_unchanged=True)
    assert not missing_buy_is_not_sent(match=MatchKind.UNIQUE, is_after_morning=True, is_position_unchanged=True)
    assert missing_buy_is_not_sent(match=MatchKind.NONE, is_after_morning=True, is_position_unchanged=True)
    args = dict(first_checked_at=NOW, second_checked_at=NOW + timedelta(minutes=5),
                first_match=MatchKind.NONE, second_match=MatchKind.NONE,
                broker_hold_quantity=100, known_sell_quantity=100, is_hold_quantity_verified=True)
    assert missing_sell_is_not_sent(**args)
    for changed in (
        {"second_checked_at": NOW + timedelta(minutes=4, seconds=59)},
        {"second_match": MatchKind.UNIQUE}, {"broker_hold_quantity": None},
        {"is_hold_quantity_verified": False}, {"known_sell_quantity": 0},
    ):
        assert not missing_sell_is_not_sent(**(args | changed))


def test_account_mismatch_scope_and_exclusions():
    args = dict(expected_positions={"A": 100}, excluded_positions={"B": 200},
                broker_positions={"A": 100, "B": 200}, known_order_ids=frozenset({"o"}),
                broker_order_ids=frozenset({"o"}))
    assert compare_account(**args).is_clear
    result = compare_account(**(args | {"broker_positions": {"A": 50, "B": 200}}))
    assert result.manual_symbols == frozenset({"A"}) and not result.freeze
    assert compare_account(**(args | {"broker_positions": {"A": 100, "B": 100}})).freeze
    assert compare_account(**(args | {"broker_positions": {"A": 100, "B": 200, "C": 1}})).freeze
    assert compare_account(**(args | {"broker_order_ids": frozenset({"external"})})).freeze
    with pytest.raises(ValueError):
        compare_account(**(args | {"excluded_positions": {"A": 100}}))
