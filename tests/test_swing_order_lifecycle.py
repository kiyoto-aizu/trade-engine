"""注文・保有の状態遷移。"""

import pytest

from src.domain.swing.order_lifecycle import PositionStatus, transition_order, transition_position
from src.domain.swing.order_models import OrderStatus


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (OrderStatus.PLANNED, OrderStatus.INTENT_SAVED),
        (OrderStatus.INTENT_SAVED, OrderStatus.NOT_SENT),
        (OrderStatus.INTENT_SAVED, OrderStatus.UNKNOWN),
        (OrderStatus.UNKNOWN, OrderStatus.WORKING),
        (OrderStatus.UNKNOWN, OrderStatus.MANUAL_REQUIRED),
        (OrderStatus.WORKING, OrderStatus.CLOSED_PARTIAL),
        (OrderStatus.WORKING, OrderStatus.CANCEL_PENDING),
        (OrderStatus.CANCEL_PENDING, OrderStatus.FILLED),
        (OrderStatus.CANCEL_PENDING, OrderStatus.CANCELLED),
    ],
)
def test_order_transitions(current, target):
    assert transition_order(current, target) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (OrderStatus.UNKNOWN, OrderStatus.INTENT_SAVED),
        (OrderStatus.CANCEL_PENDING, OrderStatus.WORKING),
        (OrderStatus.FILLED, OrderStatus.WORKING),
        (OrderStatus.NOT_SENT, OrderStatus.INTENT_SAVED),
    ],
)
def test_order_rejects_illegal_transitions(current, target):
    with pytest.raises(ValueError):
        transition_order(current, target)


def test_position_partial_entry_and_overdue():
    assert transition_position(PositionStatus.ENTRY_WORKING, PositionStatus.OPEN) is PositionStatus.OPEN
    assert transition_position(PositionStatus.TIME_EXIT_WORKING, PositionStatus.EXIT_OVERDUE) is PositionStatus.EXIT_OVERDUE
    assert transition_position(PositionStatus.EXIT_OVERDUE, PositionStatus.TIME_EXIT_WORKING) is PositionStatus.TIME_EXIT_WORKING
    with pytest.raises(ValueError):
        transition_position(PositionStatus.CLOSED, PositionStatus.OPEN)
