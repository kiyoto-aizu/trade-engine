"""ペーパーのセッションが使用する口座と市場入力の契約。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Protocol

from src.application.swing.paper_session_models import PaperPhaseInput, PaperSessionState
from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import Phase, ReasonCode
from src.domain.swing.order_models import OrderStatus, PaperStage, SendResult
from src.domain.swing.paper_account_events import PaperAccountEvent


class PaperPositionView(Protocol):
    @property
    def symbol(self) -> str: ...

    @property
    def quantity(self) -> int: ...

    @property
    def entry_day(self) -> date: ...

    @property
    def entry_price(self) -> Decimal: ...

    @property
    def target_price(self) -> Decimal: ...


class PaperOrderView(Protocol):
    @property
    def order_id(self) -> str: ...

    @property
    def intent(self) -> IntentSnapshot: ...

    @property
    def status(self) -> OrderStatus: ...

    @property
    def fill_price(self) -> Decimal | None: ...

    @property
    def fill_day(self) -> date | None: ...


class PaperAccountView(Protocol):
    @property
    def cash(self) -> Decimal: ...

    @property
    def positions(self) -> tuple[PaperPositionView, ...]: ...

    @property
    def orders(self) -> tuple[PaperOrderView, ...]: ...

    @property
    def account_events(self) -> tuple[PaperAccountEvent, ...]: ...


class PaperSessionBrokerPort(Protocol):
    def snapshot(self) -> PaperAccountView: ...

    def is_stage_processed(self, day: date, stage: PaperStage) -> bool: ...

    def latest_prepared_day(self) -> date | None: ...

    def required_history_days(self) -> frozenset[date]: ...

    def send(self, intent: IntentSnapshot) -> SendResult: ...

    def cancel(self, order_id: str) -> None: ...


PaperPhaseInputProvider = Callable[[Phase, date], PaperPhaseInput]
PaperSessionSave = Callable[[PaperSessionState], None]
PaperEntryPlanner = Callable[
    [PaperSessionState, PaperAccountView, Phase, date, PaperPhaseInput],
    tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...]],
]
PaperExitPlanner = Callable[
    [PaperSessionState, PaperAccountView, Phase, date, PaperPhaseInput],
    tuple[tuple[IntentSnapshot, ...], tuple[tuple[str, ReasonCode], ...], frozenset[str]],
]
