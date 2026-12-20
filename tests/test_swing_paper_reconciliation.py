from dataclasses import replace
from decimal import Decimal

import pytest

from src.application.swing.paper_session_models import PaperSessionState
from src.application.swing.steps.order_dispatch import DispatchFrozen
from src.application.swing.steps.paper_reconciliation import reconcile_paper_account
from src.domain.swing.journal_replay import EventType
from src.domain.swing.order_models import OrderStatus, OrderType, PaperStage, Side
from src.domain.swing.paper_account_events import PaperLedger
from tests.swing_builders import make_bar
from tests.test_swing_paper_order_client import DAYS, GROUPS, LIMITS, SYMBOL, client, intent, simulate


class Journal:
    def __init__(self):
        self.records = []

    def append(self, item, event, order_id=None):
        self.records.append((item, event, order_id))
        return len(self.records) + 1


def working_buy():
    broker = client()
    saved = intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100")
    response = broker.send(saved)
    working = replace(saved, status=OrderStatus.WORKING, applied_sequence=1, broker_order_id=response.order_id)
    state = PaperSessionState(PaperLedger(Decimal("20000"), {}), Decimal("20000"), intents=(working,))
    return broker, state


def test_filled_order_and_account_events_are_applied_once():
    broker, state = working_buy()
    bar = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)
    journal = Journal()
    state, mismatch = reconcile_paper_account(state, broker.snapshot(), day=DAYS[0], journal=journal)
    assert mismatch.is_clear
    assert state.ledger.cash == broker.snapshot().cash
    assert state.ledger.positions == {SYMBOL: 100}
    assert state.intents[0].status is OrderStatus.FILLED
    assert state.intents[0].applied_amount == Decimal("10000")
    assert journal.records[0][1] is EventType.CLOSED
    again, mismatch = reconcile_paper_account(state, broker.snapshot(), day=DAYS[0], journal=journal)
    assert mismatch.is_clear and again == state
    assert len(journal.records) == 1


def test_missing_or_unrecognized_order_freezes_without_journal_write():
    broker, state = working_buy()
    journal = Journal()
    unknown_state = replace(state, intents=())
    _, mismatch = reconcile_paper_account(unknown_state, broker.snapshot(), day=DAYS[0], journal=journal)
    assert mismatch.freeze
    assert journal.records == []
    damaged = replace(broker.snapshot(), cash=Decimal("1"))
    _, mismatch = reconcile_paper_account(state, damaged, day=DAYS[0], journal=journal)
    assert mismatch.freeze
    assert journal.records == []


def test_paper_saved_but_not_sent_intent_is_aborted_on_restart():
    broker = client()
    saved = replace(intent("buy", Side.BUY, OrderType.OPEN_LIMIT_MORNING, "100"), applied_sequence=1)
    state = PaperSessionState(PaperLedger(Decimal("20000"), {}), Decimal("20000"), intents=(saved,))
    journal = Journal()
    updated, mismatch = reconcile_paper_account(state, broker.snapshot(), day=DAYS[0], journal=journal)
    assert mismatch.is_clear
    assert updated.intents[0].status is OrderStatus.NOT_SENT
    assert journal.records[0][1] is EventType.ABORTED_BEFORE_SEND


def test_journal_failure_stops_reconciliation():
    broker, state = working_buy()
    bar = make_bar(SYMBOL, DAYS[0], "100")
    broker.prepare_day(day=DAYS[0], bars={SYMBOL: bar}, tick_groups=GROUPS, price_limits=LIMITS)
    simulate(broker, PaperStage.OPEN, DAYS[0], bar)

    class BrokenJournal:
        def append(self, item, event, order_id=None):
            raise OSError("synthetic")

    with pytest.raises(DispatchFrozen):
        reconcile_paper_account(state, broker.snapshot(), day=DAYS[0], journal=BrokenJournal())
