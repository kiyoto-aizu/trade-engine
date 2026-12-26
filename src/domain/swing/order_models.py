"""注文・決済計画で共有する型。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import IntEnum, StrEnum

from src.domain.swing.order_reject_reasons import RejectCategory


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class PaperStage(StrEnum):
    OPEN = "OPEN"
    INTRADAY = "INTRADAY"
    CLOSE = "CLOSE"


class OrderType(IntEnum):
    REPLAY_RESEARCH_EXIT = -1
    CLOSE_MORNING = 15
    CLOSE_AFTERNOON = 16
    LIMIT = 20
    OPEN_LIMIT_MORNING = 21
    FUNARI_MORNING = 25
    FUNARI_AFTERNOON = 26


class OrderStatus(StrEnum):
    PLANNED = "PLANNED"
    INTENT_SAVED = "INTENT_SAVED"
    NOT_SENT = "NOT_SENT"
    WORKING = "WORKING"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    MANUAL_REQUIRED = "MANUAL_REQUIRED"
    FILLED = "FILLED"
    CLOSED_PARTIAL = "CLOSED_PARTIAL"
    EXPIRED = "EXPIRED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELLED = "CANCELLED"


class SendOutcome(StrEnum):
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class SendResult:
    outcome: SendOutcome
    order_id: str | None = None
    reject_category: RejectCategory | None = None


@dataclass(frozen=True)
class ExitOrder:
    order_type: OrderType
    price: Decimal
    expires_on: date


@dataclass(frozen=True)
class ActiveSell:
    status: OrderStatus
    expires_on: date


@dataclass(frozen=True)
class Fill:
    price: Decimal
    quantity: int

