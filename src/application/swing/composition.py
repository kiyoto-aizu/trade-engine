"""ペーパーの構成入口。本番注文アダプタは実装しない。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from src.application.swing.calendar_validation import BusinessCalendarPort
from src.application.swing.paper_session_models import PaperRiskLimits, PaperSessionState
from src.application.swing.paper_session_ports import PaperPhaseInputProvider
from src.application.swing.session_usecase import SwingSessionUseCase
from src.application.swing.steps.order_dispatch import DispatchJournalPort
from src.application.swing.steps.paper_session_steps import PaperSessionSteps
from src.domain.swing.safety import StopState, TradingMode, validate_mode
from src.infrastructure.paper.swing_paper_order_client import PaperBrokerState, SwingPaperOrderClient


@dataclass(frozen=True)
class PaperRuntimeSnapshot:
    broker: PaperBrokerState
    session: PaperSessionState
    mode: TradingMode


@dataclass(frozen=True)
class PaperComposition:
    broker: SwingPaperOrderClient
    session: SwingSessionUseCase
    steps: PaperSessionSteps

    def checkpoint(self) -> None:
        self.steps.checkpoint()


def compose_paper(
    *, mode: TradingMode, state_mode: TradingMode, enable_live_ordering: bool,
    is_demo: bool, cli_live: bool, legacy_live: bool, state: PaperRuntimeSnapshot, fee_rate: Decimal,
    market_input: PaperPhaseInputProvider, limits: PaperRiskLimits, journal: DispatchJournalPort,
    calendar: BusinessCalendarPort,
    make_id: Callable[[], str], save: Callable[[PaperRuntimeSnapshot], None],
    external_stop: Callable[[], StopState], sleep: Callable[[float], None],
) -> PaperComposition:
    if state.mode is not state_mode:
        raise ValueError("state metadata and declared mode differ")
    validate_mode(
        mode=mode, state_mode=state_mode, enable_live_ordering=enable_live_ordering,
        is_demo=is_demo, cli_live=cli_live, legacy_live=legacy_live,
    )
    broker = SwingPaperOrderClient(state.broker, fee_rate=fee_rate)
    steps = PaperSessionSteps(
        state=state.session, broker=broker, journal=journal, market_input=market_input,
        calendar=calendar,
        limits=limits, fee_rate=fee_rate, make_id=make_id,
        save=lambda session: save(PaperRuntimeSnapshot(broker.snapshot(), session, state.mode)),
        external_stop=external_stop,
    )
    return PaperComposition(broker, SwingSessionUseCase(steps, sleep), steps)
