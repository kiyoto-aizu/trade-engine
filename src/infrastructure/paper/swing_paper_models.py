"""F2 ペーパー口座の単一スナップショット。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.order_models import OrderStatus, PaperStage
from src.domain.swing.paper_account_events import PaperAccountEvent
from src.domain.swing.shadow_position import ShadowPosition, ShadowResult
from src.domain.swing.trade_comparison import PaperTrade


@dataclass(frozen=True)
class PaperPosition:
    symbol: str
    quantity: int
    entry_day: date
    entry_price: Decimal
    target_price: Decimal
    trade_id: str | None = None


@dataclass(frozen=True)
class PendingFraction:
    symbol: str
    day: date
    cash: Decimal
    trade_id: str | None = None
    closes_position: bool = False


@dataclass(frozen=True)
class PaperOrder:
    order_id: str
    intent: IntentSnapshot
    status: OrderStatus = OrderStatus.WORKING
    fill_price: Decimal | None = None
    fill_day: date | None = None
    fill_stage: PaperStage | None = None


@dataclass(frozen=True)
class ShadowGap:
    trade_id: str
    day: date
    reason: str


@dataclass(frozen=True)
class PaperBrokerState:
    cash: Decimal
    positions: tuple[PaperPosition, ...] = ()
    orders: tuple[PaperOrder, ...] = ()
    next_order_number: int = 1
    processed_actions: frozenset[tuple[str, date]] = frozenset()
    pending_fractions: tuple[PendingFraction, ...] = ()
    manual_symbols: frozenset[str] = frozenset()
    unverified_action_days: frozenset[tuple[str, date]] = frozenset()
    prepared_days: frozenset[date] = frozenset()
    processed_stages: frozenset[tuple[date, PaperStage]] = frozenset()
    action_expired_buys: frozenset[tuple[str, date]] = frozenset()
    approximated_actions: frozenset[tuple[str, date]] = frozenset()
    shadow_positions: tuple[ShadowPosition, ...] = ()
    shadow_results: tuple[ShadowResult, ...] = ()
    shadow_gaps: tuple[ShadowGap, ...] = ()
    trades: tuple[PaperTrade, ...] = ()
    missed_days: frozenset[date] = frozenset()
    account_events: tuple[PaperAccountEvent, ...] = ()
