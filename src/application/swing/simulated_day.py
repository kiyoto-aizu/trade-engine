"""ペーパーの営業日を、フェーズと日足約定の順序どおりに進める。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Protocol

from src.domain.swing.models import DailyBar, Phase
from src.domain.swing.order_models import PaperStage
from src.domain.swing.tick_size import TickGroup


class SimulatedBrokerPort(Protocol):
    def record_missed_day(self, day: date) -> None: ...

    def prepare_day(
        self, *, day: date, bars: Mapping[str, DailyBar], tick_groups: Mapping[str, TickGroup],
        price_limits: Mapping[str, tuple[Decimal, Decimal]],
    ) -> frozenset[str]: ...

    def simulate(
        self, *, stage: PaperStage, day: date, bars: Mapping[str, DailyBar],
        business_days: Sequence[date], tick_groups: Mapping[str, TickGroup],
        price_limits: Mapping[str, tuple[Decimal, Decimal]] | None = None,
        allow_d1_take_profit: bool = True, allow_d10_morning_take_profit: bool = True,
    ) -> None: ...


class SimulatedSessionPort(Protocol):
    def run_phase(self, phase: Phase, day: date) -> None: ...

    def record_missed_day(self, day: date) -> None: ...

    def hold_symbols(self, symbols: frozenset[str]) -> None: ...


def simulate_day(
    *, day: date, today: date, broker: SimulatedBrokerPort, session: SimulatedSessionPort,
    bars: Mapping[str, DailyBar], business_days: Sequence[date], tick_groups: Mapping[str, TickGroup],
    price_limits: Mapping[str, tuple[Decimal, Decimal]], checkpoint: Callable[[], None],
    allow_d1_take_profit: bool = True,
    allow_d10_morning_take_profit: bool = True,
) -> None:
    if day > today or day not in business_days:
        raise ValueError("simulation day must be an elapsed business day")
    is_catchup = day < today
    held = broker.prepare_day(day=day, bars=bars, tick_groups=tick_groups, price_limits=price_limits)
    if held:
        session.hold_symbols(held)
    checkpoint()
    if is_catchup:
        broker.record_missed_day(day)
        session.record_missed_day(day)
        checkpoint()

    def phase(value: Phase) -> None:
        if not is_catchup:
            session.run_phase(value, day)
            checkpoint()

    def stage(value: PaperStage) -> None:
        broker.simulate(
            stage=value, day=day, bars=bars, business_days=business_days, tick_groups=tick_groups,
            price_limits=price_limits,
            allow_d1_take_profit=allow_d1_take_profit,
            allow_d10_morning_take_profit=allow_d10_morning_take_profit,
        )
        checkpoint()

    phase(Phase.PRE_OPEN)
    stage(PaperStage.OPEN)
    phase(Phase.AFTER_OPEN)
    stage(PaperStage.INTRADAY)
    phase(Phase.PRE_CLOSE)
    stage(PaperStage.CLOSE)
    phase(Phase.AFTER_CLOSE)
