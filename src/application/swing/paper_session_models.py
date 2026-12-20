"""ペーパーのセッション構成に必要な値。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode, SignalDecision
from src.domain.swing.paper_account_events import PaperLedger
from src.domain.swing.safety import StopState
from src.domain.swing.tick_size import TickGroup


@dataclass(frozen=True)
class PaperRiskLimits:
    max_positions: int
    max_new_entries: int
    max_order_amount: Decimal
    max_symbol_sends: int
    max_total_sends: int
    halt_drawdown_ratio: Decimal = Decimal("0.25")


@dataclass(frozen=True)
class PaperPhaseInput:
    business_days: tuple[date, ...]
    tick_groups: Mapping[str, TickGroup]
    price_limits: Mapping[str, tuple[Decimal, Decimal]]
    mark_prices: Mapping[str, Decimal]
    signal: SignalDecision | None
    now: datetime
    is_half_day: bool = False


@dataclass(frozen=True)
class PaperSendCount:
    day: date
    symbol: str
    count: int


@dataclass(frozen=True)
class PaperSellRejection:
    symbol: str
    phase: Phase
    day: date


@dataclass(frozen=True)
class PaperPendingValuation:
    day: date
    cash: Decimal
    positions: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class PaperSessionState:
    ledger: PaperLedger
    peak_equity: Decimal
    intents: tuple[IntentSnapshot, ...] = ()
    stop: StopState = StopState()
    initial_phase_day: date | None = None
    initial_phase: Phase | None = None
    missed_days: frozenset[date] = frozenset()
    valued_days: frozenset[date] = frozenset()
    pending_valuations: tuple[PaperPendingValuation, ...] = ()
    send_counts: tuple[PaperSendCount, ...] = ()
    reserved_sends: frozenset[str] = frozenset()
    pending_cancels: tuple[tuple[str, date, str], ...] = ()
    sell_rejections: tuple[PaperSellRejection, ...] = ()
    skipped: tuple[tuple[date, Phase, str, ReasonCode], ...] = ()
