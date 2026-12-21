"""ペーパーの営業日を、フェーズと日足約定の順序どおりに進める。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Protocol

from src.application.swing.calendar_validation import BusinessCalendarPort, validate_business_days
from src.domain.swing.models import DailyBar, Phase
from src.domain.swing.order_models import PaperStage
from src.domain.swing.tick_size import TickGroup


class SimulatedBrokerPort(Protocol):
    def record_missed_day(self, day: date) -> None: ...

    def is_stage_processed(self, day: date, stage: PaperStage) -> bool: ...

    def latest_prepared_day(self) -> date | None: ...

    def required_history_days(self) -> frozenset[date]: ...

    def prepare_day(
        self, *, day: date, bars: Mapping[str, DailyBar], tick_groups: Mapping[str, TickGroup],
        price_limits: Mapping[str, tuple[Decimal, Decimal]],
        manual_symbols: frozenset[str],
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

    def held_symbols(self) -> frozenset[str]: ...

    def record_catchup_close(self, day: date) -> None: ...

    def validate_simulation_day(self, day: date) -> None: ...

    def is_valuation_recorded(self, day: date) -> bool: ...


def simulate_day(
    *, day: date, today: date, broker: SimulatedBrokerPort, session: SimulatedSessionPort,
    bars: Mapping[str, DailyBar], business_days: Sequence[date], calendar: BusinessCalendarPort,
    tick_groups: Mapping[str, TickGroup],
    price_limits: Mapping[str, tuple[Decimal, Decimal]], checkpoint: Callable[[], None],
    allow_d1_take_profit: bool = True,
    allow_d10_morning_take_profit: bool = True,
) -> None:
    if (
        day > today or day not in business_days
        or tuple(business_days) != tuple(sorted(set(business_days)))
    ):
        raise ValueError("simulation day must be an elapsed business day")
    validate_business_days(business_days, calendar)
    if not broker.required_history_days().issubset(business_days):
        raise ValueError("paper business calendar lacks position history")
    latest = broker.latest_prepared_day()
    if latest is not None and day < latest:
        raise ValueError("paper simulation days are out of order")
    if latest is not None and day > latest and (
        latest not in business_days or business_days.index(day) != business_days.index(latest) + 1
    ):
        raise ValueError("paper simulation has a missing business day")
    if latest is not None and day > latest and not broker.is_stage_processed(latest, PaperStage.CLOSE):
        raise ValueError("previous paper day is incomplete")
    if latest is not None and day > latest and not session.is_valuation_recorded(latest):
        raise ValueError("previous paper day requires valuation")
    session.validate_simulation_day(day)
    is_catchup = day < today
    was_completed = broker.is_stage_processed(day, PaperStage.CLOSE)
    held = broker.prepare_day(
        day=day, bars=bars, tick_groups=tick_groups, price_limits=price_limits,
        manual_symbols=session.held_symbols(),
    )
    if held:
        session.hold_symbols(held)
    checkpoint()
    if is_catchup and not was_completed:
        broker.record_missed_day(day)
        session.record_missed_day(day)
        checkpoint()

    def phase(value: Phase, following_stage: PaperStage | None = None) -> None:
        if not is_catchup and (
            following_stage is None or not broker.is_stage_processed(day, following_stage)
        ):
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

    phase(Phase.PRE_OPEN, PaperStage.OPEN)
    stage(PaperStage.OPEN)
    phase(Phase.AFTER_OPEN, PaperStage.INTRADAY)
    stage(PaperStage.INTRADAY)
    phase(Phase.PRE_CLOSE, PaperStage.CLOSE)
    stage(PaperStage.CLOSE)
    if is_catchup:
        session.record_catchup_close(day)
        checkpoint()
    phase(Phase.AFTER_CLOSE)
