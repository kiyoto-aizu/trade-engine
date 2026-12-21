"""ブローカーとの照合に使う純粋な判定（詳細設計20 5.10節）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from src.domain.swing.order_models import OrderType, Side
from src.domain.swing.order_type_mapping import InquiryOrderType, inquiry_order_type


@dataclass(frozen=True)
class UnknownIntent:
    symbol: str
    side: Side
    quantity: int
    price: Decimal
    order_type: OrderType
    saved_at: datetime


@dataclass(frozen=True)
class BrokerOrder:
    order_id: str
    symbol: str
    side: Side
    quantity: int
    price: Decimal
    order_type: InquiryOrderType
    received_at: datetime


class MatchKind(StrEnum):
    NONE = "NONE"
    UNIQUE = "UNIQUE"
    MULTIPLE = "MULTIPLE"


@dataclass(frozen=True)
class MatchResult:
    kind: MatchKind
    order_id: str | None = None


def match_unknown(intent: UnknownIntent, orders: Sequence[BrokerOrder]) -> MatchResult:
    """照会の執行条件は送信時とは別の値体系として照合する。"""
    if not intent.symbol or intent.quantity <= 0 or not intent.price.is_finite() or intent.price < 0:
        raise ValueError("invalid intent")
    if intent.saved_at.utcoffset() is None:
        raise ValueError("intent time must include timezone")
    ids: set[str] = set()
    matches: list[str] = []
    for order in orders:
        if not order.order_id or order.order_id in ids or order.received_at.utcoffset() is None:
            raise ValueError("invalid broker order identity or time")
        ids.add(order.order_id)
        if (
            order.symbol == intent.symbol and order.side is intent.side
            and order.quantity == intent.quantity and order.price == intent.price
            and order.order_type is inquiry_order_type(intent.order_type)
            and order.received_at >= intent.saved_at
        ):
            matches.append(order.order_id)
    if len(matches) == 1:
        return MatchResult(MatchKind.UNIQUE, matches[0])
    return MatchResult(MatchKind.MULTIPLE if matches else MatchKind.NONE)


def missing_buy_is_not_sent(
    *, match: MatchKind, is_after_morning: bool, is_position_unchanged: bool,
) -> bool:
    return match is MatchKind.NONE and is_after_morning and is_position_unchanged


def missing_sell_is_not_sent(
    *, first_checked_at: datetime, second_checked_at: datetime,
    first_match: MatchKind, second_match: MatchKind,
    broker_hold_quantity: int | None, known_sell_quantity: int,
    is_hold_quantity_verified: bool,
) -> bool:
    if first_checked_at.utcoffset() is None or second_checked_at.utcoffset() is None:
        raise ValueError("observation times must include timezone")
    if known_sell_quantity < 0 or (broker_hold_quantity is not None and broker_hold_quantity < 0):
        raise ValueError("quantities cannot be negative")
    return (
        is_hold_quantity_verified and first_match is MatchKind.NONE and second_match is MatchKind.NONE
        and second_checked_at - first_checked_at >= timedelta(minutes=5)
        and broker_hold_quantity is not None and broker_hold_quantity == known_sell_quantity
    )


@dataclass(frozen=True)
class ReconciliationMismatch:
    freeze: bool
    manual_symbols: frozenset[str]

    @property
    def is_clear(self) -> bool:
        return not self.freeze and not self.manual_symbols


def compare_account(
    *, expected_positions: Mapping[str, int], excluded_positions: Mapping[str, int],
    broker_positions: Mapping[str, int], known_order_ids: frozenset[str],
    broker_order_ids: frozenset[str],
) -> ReconciliationMismatch:
    """約定を内部へ反映した後の数量と、登録済み注文IDを比較する。"""
    if set(expected_positions) & set(excluded_positions):
        raise ValueError("F2 and excluded holdings overlap")
    for positions in (expected_positions, excluded_positions, broker_positions):
        if any(not symbol or quantity <= 0 for symbol, quantity in positions.items()):
            raise ValueError("positions must have positive quantities")
    freeze = bool(broker_order_ids - known_order_ids)
    freeze |= any(broker_positions.get(code, 0) != qty for code, qty in excluded_positions.items())
    freeze |= bool(set(broker_positions) - set(expected_positions) - set(excluded_positions))
    manual = frozenset(
        code for code, quantity in expected_positions.items()
        if broker_positions.get(code, 0) != quantity
    )
    return ReconciliationMismatch(freeze, manual)
