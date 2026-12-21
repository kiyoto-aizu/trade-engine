from datetime import timedelta

import pytest

from src.application.swing.simulated_day import simulate_day
from src.domain.swing.models import Phase
from src.domain.swing.order_models import PaperStage
from tests.swing_builders import START, SyntheticBusinessCalendar, make_business_days


class FakeBroker:
    def __init__(self, events):
        self.events = events

    def prepare_day(self, **kwargs):
        self.events.append("prepare")
        return frozenset()

    def simulate(self, *, stage, **kwargs):
        self.events.append(stage)

    def is_stage_processed(self, day, stage):
        return False

    def latest_prepared_day(self):
        return None

    def required_history_days(self):
        return frozenset()

    def record_missed_day(self, day):
        self.events.append("broker-missed")


class FakeSession:
    def __init__(self, events):
        self.events = events

    def run_phase(self, phase, day):
        self.events.append(phase)

    def record_missed_day(self, day):
        self.events.append("missed")

    def hold_symbols(self, symbols):
        self.events.append(("held", symbols))

    def held_symbols(self):
        return frozenset()

    def record_catchup_close(self, day):
        self.events.append("catchup-close")

    def validate_simulation_day(self, day):
        pass

    def is_valuation_recorded(self, day):
        return True


def run(day, today):
    events = []
    checkpoints = []
    simulate_day(day=day, today=today, broker=FakeBroker(events), session=FakeSession(events),
                 bars={}, business_days=make_business_days(3), calendar=SyntheticBusinessCalendar(),
                 tick_groups={}, price_limits={},
                 checkpoint=lambda: checkpoints.append(tuple(events)))
    return events, checkpoints


def test_normal_day_orders_phases_and_paper_stages():
    events, checkpoints = run(START, START)
    assert events == [
        "prepare", Phase.PRE_OPEN, PaperStage.OPEN, Phase.AFTER_OPEN, PaperStage.INTRADAY,
        Phase.PRE_CLOSE, PaperStage.CLOSE, Phase.AFTER_CLOSE,
    ]
    assert len(checkpoints) == len(events)


def test_catchup_never_runs_phases():
    events, _ = run(START, START + timedelta(days=1))
    assert events == [
        "prepare", "broker-missed", "missed", PaperStage.OPEN, PaperStage.INTRADAY,
        PaperStage.CLOSE, "catchup-close",
    ]


def test_future_day_is_rejected():
    with pytest.raises(ValueError):
        run(START, START - timedelta(days=1))


def test_prepare_holds_symbols_before_any_phase_or_stage():
    events = []

    class HoldingBroker(FakeBroker):
        def prepare_day(self, **kwargs):
            super().prepare_day(**kwargs)
            return frozenset({"A"})

    simulate_day(day=START, today=START, broker=HoldingBroker(events), session=FakeSession(events),
                 bars={}, business_days=make_business_days(3), calendar=SyntheticBusinessCalendar(),
                 tick_groups={}, price_limits={},
                 checkpoint=lambda: None)
    assert events[:3] == ["prepare", ("held", frozenset({"A"})), Phase.PRE_OPEN]


def test_hold_failure_stops_before_checkpoint_and_trading():
    events = []

    class HoldingBroker(FakeBroker):
        def prepare_day(self, **kwargs):
            super().prepare_day(**kwargs)
            return frozenset({"A"})

    class FailingSession(FakeSession):
        def hold_symbols(self, symbols):
            raise OSError("synthetic state failure")

    with pytest.raises(OSError, match="state failure"):
        simulate_day(day=START, today=START, broker=HoldingBroker(events), session=FailingSession(events),
                     bars={}, business_days=make_business_days(3), calendar=SyntheticBusinessCalendar(),
                     tick_groups={}, price_limits={},
                     checkpoint=lambda: events.append("checkpoint"))
    assert events == ["prepare"]
