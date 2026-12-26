"""ペーパーの構成入口。本番注文アダプタは実装しない。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from src.application.swing.calendar_validation import BusinessCalendarPort
from src.application.swing.paper_session_models import PaperRiskLimits, PaperSessionState
from src.application.swing.paper_session_ports import PaperEntryPlanner, PaperExitPlanner, PaperPhaseInputProvider
from src.application.swing.session_usecase import SwingSessionUseCase
from src.application.swing.steps.order_dispatch import DispatchJournalPort
from src.application.swing.steps.paper_session_steps import PaperSessionSteps
from src.domain.swing.safety import StopState, TradingMode, validate_mode
from src.domain.swing.journal_replay import EventType, IntentSnapshot
from src.domain.swing.order_models import OrderType
from src.infrastructure.paper.swing_paper_order_client import PaperBrokerState, ReplayExitPolicy, SwingPaperOrderClient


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
    if any(
        intent.details is not None and intent.details.order_type is OrderType.REPLAY_RESEARCH_EXIT
        for intent in state.session.intents
    ):
        raise ValueError("research replay state cannot be used for paper")
    return _compose(
        state=state, fee_rate=fee_rate, market_input=market_input, limits=limits, journal=journal,
        calendar=calendar, make_id=make_id, save=save, external_stop=external_stop, sleep=sleep,
    )


class _ReplayJournal:
    def __init__(self) -> None:
        self._sequence = 0

    def append(self, intent: IntentSnapshot, event: EventType, order_id: str | None = None) -> int:
        self._sequence += 1
        return self._sequence


def compose_replay(
    *, state: PaperRuntimeSnapshot, fee_rate: Decimal, market_input: PaperPhaseInputProvider,
    limits: PaperRiskLimits, calendar: BusinessCalendarPort, make_id: Callable[[], str],
    entry_planner: PaperEntryPlanner | None = None, replay_exit_policy: ReplayExitPolicy | None = None,
    replay_exit_planner: PaperExitPlanner | None = None,
) -> PaperComposition:
    if state.mode is not TradingMode.PAPER:
        raise ValueError("replay requires paper state")
    if (replay_exit_policy is None) != (replay_exit_planner is None):
        raise ValueError("replay exit planner and policy must be configured together")
    return _compose(
        state=state, fee_rate=fee_rate, market_input=market_input, limits=limits,
        journal=_ReplayJournal(), calendar=calendar, make_id=make_id, save=lambda _: None,
        external_stop=StopState, sleep=lambda _: None, entry_planner=entry_planner,
        replay_exit_policy=replay_exit_policy, replay_exit_planner=replay_exit_planner,
    )


def _compose(
    *, state: PaperRuntimeSnapshot, fee_rate: Decimal, market_input: PaperPhaseInputProvider,
    limits: PaperRiskLimits, journal: DispatchJournalPort, calendar: BusinessCalendarPort,
    make_id: Callable[[], str], save: Callable[[PaperRuntimeSnapshot], None],
    external_stop: Callable[[], StopState], sleep: Callable[[float], None],
    entry_planner: PaperEntryPlanner | None = None, replay_exit_policy: ReplayExitPolicy | None = None,
    replay_exit_planner: PaperExitPlanner | None = None,
) -> PaperComposition:
    broker = SwingPaperOrderClient(state.broker, fee_rate=fee_rate, replay_exit_policy=replay_exit_policy)
    steps = PaperSessionSteps(
        state=state.session, broker=broker, journal=journal, market_input=market_input,
        calendar=calendar,
        limits=limits, fee_rate=fee_rate, make_id=make_id,
        save=lambda session: save(PaperRuntimeSnapshot(broker.snapshot(), session, state.mode)),
        external_stop=external_stop, entry_planner=entry_planner, exit_planner=replay_exit_planner,
    )
    return PaperComposition(broker, SwingSessionUseCase(steps, sleep), steps)
