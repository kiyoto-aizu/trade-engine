"""注文・保有の許可された状態遷移（詳細設計20 4.3・4.4節）。"""

from __future__ import annotations

from enum import StrEnum

from src.domain.swing.order_models import OrderStatus


class PositionStatus(StrEnum):
    ENTRY_WORKING = "ENTRY_WORKING"
    ENTRY_FAILED = "ENTRY_FAILED"
    OPEN = "OPEN"
    TP_WORKING = "TP_WORKING"
    TIME_EXIT_WORKING = "TIME_EXIT_WORKING"
    EXIT_OVERDUE = "EXIT_OVERDUE"
    CLOSED = "CLOSED"
    MANUAL_REQUIRED = "MANUAL_REQUIRED"


_ORDER_TRANSITIONS = {
    OrderStatus.PLANNED: frozenset({OrderStatus.INTENT_SAVED}),
    OrderStatus.INTENT_SAVED: frozenset({
        OrderStatus.NOT_SENT, OrderStatus.WORKING, OrderStatus.REJECTED, OrderStatus.UNKNOWN,
    }),
    OrderStatus.UNKNOWN: frozenset({
        OrderStatus.WORKING, OrderStatus.NOT_SENT, OrderStatus.MANUAL_REQUIRED,
    }),
    OrderStatus.WORKING: frozenset({
        OrderStatus.FILLED, OrderStatus.CLOSED_PARTIAL, OrderStatus.EXPIRED,
        OrderStatus.CANCEL_PENDING,
    }),
    OrderStatus.CANCEL_PENDING: frozenset({
        OrderStatus.CANCELLED, OrderStatus.FILLED, OrderStatus.MANUAL_REQUIRED,
    }),
}

_POSITION_TRANSITIONS = {
    PositionStatus.ENTRY_WORKING: frozenset({PositionStatus.ENTRY_FAILED, PositionStatus.OPEN}),
    PositionStatus.OPEN: frozenset({
        PositionStatus.TP_WORKING, PositionStatus.TIME_EXIT_WORKING, PositionStatus.MANUAL_REQUIRED,
    }),
    PositionStatus.TP_WORKING: frozenset({
        PositionStatus.TP_WORKING, PositionStatus.CLOSED,
        PositionStatus.TIME_EXIT_WORKING, PositionStatus.MANUAL_REQUIRED,
    }),
    PositionStatus.TIME_EXIT_WORKING: frozenset({
        PositionStatus.CLOSED, PositionStatus.EXIT_OVERDUE, PositionStatus.MANUAL_REQUIRED,
    }),
    PositionStatus.EXIT_OVERDUE: frozenset({
        PositionStatus.TIME_EXIT_WORKING, PositionStatus.MANUAL_REQUIRED,
    }),
}


def transition_order(current: OrderStatus, target: OrderStatus) -> OrderStatus:
    if target not in _ORDER_TRANSITIONS.get(current, frozenset()):
        raise ValueError(f"invalid order transition: {current} -> {target}")
    return target


def transition_position(current: PositionStatus, target: PositionStatus) -> PositionStatus:
    if target not in _POSITION_TRANSITIONS.get(current, frozenset()):
        raise ValueError(f"invalid position transition: {current} -> {target}")
    return target
