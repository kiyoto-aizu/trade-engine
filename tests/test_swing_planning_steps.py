from datetime import datetime, timezone
from decimal import Decimal

from src.application.swing.steps.entry_planning import plan_entry_intents
from src.application.swing.steps.exit_planning import ExitPlanningInput, plan_exit_intents
from src.domain.swing.models import (
    Candidate, Phase, ReasonCode, SignalDecision, SignalMode, SizingContext, WindowSum,
)
from src.domain.swing.order_models import ActiveSell, OrderStatus, OrderType
from src.domain.swing.tick_size import TickGroup
from tests.swing_builders import code, make_business_days


DAYS = make_business_days(12)
NOW = datetime(2030, 1, 7, tzinfo=timezone.utc)
SYMBOL = code(1)


def test_entry_plan_uses_existing_sizing_and_target_date():
    candidate = Candidate(
        SYMBOL, Decimal("100"), Decimal("100"), WindowSum(Decimal("2500"), 25),
        WindowSum(Decimal("1200000000"), 20), 60, -0.1, "TOPIX Small 1", TickGroup.STANDARD,
    )
    signal = SignalDecision(DAYS[0], SignalMode.PRODUCTION, "f2-v1", None, 1, None, True,
                            (candidate,), (), 0)
    context = SizingContext(Decimal("300000"), (), (), frozenset(), 3, 3,
                            Decimal("200000"), Decimal("0.00105"))
    result = plan_entry_intents(signal=signal, context=context, target_day=DAYS[1],
                                phase=Phase.EVENING, now=NOW, make_id=lambda: "entry")
    assert len(result.intents) == 1
    assert result.intents[0].details.order_type is OrderType.OPEN_LIMIT_MORNING
    assert result.intents[0].details.target_day == DAYS[1]


def test_exit_planning_does_not_count_d9_order_for_d10():
    position = ExitPlanningInput(SYMBOL, 100, DAYS[0], Decimal("103"), Decimal("80"), Decimal("120"),
                                 TickGroup.STANDARD, False,
                                 (ActiveSell(OrderStatus.WORKING, DAYS[8]),))
    result = plan_exit_intents(positions=(position,), target_day=DAYS[9], business_days=DAYS,
                               phase=Phase.EVENING, now=NOW, make_id=lambda: "exit")
    assert result.intents[0].details.order_type is OrderType.FUNARI_AFTERNOON
    assert result.intents[0].details.expires_on == DAYS[9]


def test_exit_plan_reports_out_of_range_without_order():
    position = ExitPlanningInput(SYMBOL, 100, DAYS[0], Decimal("121"), Decimal("80"), Decimal("120"),
                                 TickGroup.STANDARD, False)
    result = plan_exit_intents(positions=(position,), target_day=DAYS[0], business_days=DAYS,
                               phase=Phase.AFTER_OPEN, now=NOW, make_id=lambda: "exit")
    assert result.intents == ()
    assert result.skipped == ((SYMBOL, ReasonCode.TP_OUT_OF_RANGE),)
