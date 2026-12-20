"""ペーパーの構成入口。本番注文アダプタは実装しない。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from src.application.swing.ports import SwingSessionStepsPort
from src.application.swing.session_usecase import SwingSessionUseCase
from src.domain.swing.safety import TradingMode, validate_mode
from src.infrastructure.paper.swing_paper_order_client import PaperBrokerState, SwingPaperOrderClient


@dataclass(frozen=True)
class PaperComposition:
    broker: SwingPaperOrderClient
    session: SwingSessionUseCase


def compose_paper(
    *, mode: TradingMode, state_mode: TradingMode, enable_live_ordering: bool,
    is_demo: bool, cli_live: bool, legacy_live: bool, state: PaperBrokerState, fee_rate: Decimal,
    steps_factory: Callable[[SwingPaperOrderClient], SwingSessionStepsPort],
    sleep: Callable[[float], None],
) -> PaperComposition:
    validate_mode(
        mode=mode, state_mode=state_mode, enable_live_ordering=enable_live_ordering,
        is_demo=is_demo, cli_live=cli_live, legacy_live=legacy_live,
    )
    broker = SwingPaperOrderClient(state, fee_rate=fee_rate)
    return PaperComposition(broker, SwingSessionUseCase(steps_factory(broker), sleep))
