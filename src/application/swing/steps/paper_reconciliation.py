"""ペーパーの口座イベントと注文終端をセッション状態へ反映する。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

from src.application.swing.paper_session_models import PaperSessionState
from src.application.swing.paper_session_ports import PaperAccountView, PaperOrderView
from src.application.swing.steps.order_dispatch import DispatchJournalPort, append_dispatch_event
from src.domain.swing.journal_replay import EventType, IntentSnapshot
from src.domain.swing.models import EXACT_DECIMAL_CONTEXT
from src.domain.swing.order_models import OrderStatus
from src.domain.swing.paper_account_events import apply_account_events
from src.domain.swing.reconciliation import ReconciliationMismatch, compare_account


_TERMINAL = frozenset({OrderStatus.FILLED, OrderStatus.EXPIRED, OrderStatus.CANCELLED})


def _finish_order(
    intent: IntentSnapshot, order: PaperOrderView, day: date, journal: DispatchJournalPort,
) -> IntentSnapshot:
    if order.status is OrderStatus.FILLED:
        if order.fill_price is None or order.fill_day is None or order.fill_day > day:
            raise ValueError("filled paper order lacks fill data")
        with localcontext(EXACT_DECIMAL_CONTEXT):
            amount = order.fill_price * intent.quantity
        quantity, last_fill = intent.quantity, order.fill_day
    else:
        if order.fill_price is not None or order.fill_day is not None:
            raise ValueError("unfilled paper order has fill data")
        amount, quantity, last_fill = Decimal(0), 0, None
    finished = replace(
        intent, status=order.status, applied_quantity=quantity, applied_amount=amount,
        closed_on=day, last_fill_on=last_fill,
    )
    sequence = append_dispatch_event(journal, finished, EventType.CLOSED, order.order_id)
    return replace(finished, applied_sequence=sequence)


def reconcile_paper_account(
    state: PaperSessionState, account: PaperAccountView, *, day: date, journal: DispatchJournalPort,
) -> tuple[PaperSessionState, ReconciliationMismatch]:
    try:
        ledger = apply_account_events(state.ledger, account.account_events)
    except ValueError:
        return state, ReconciliationMismatch(True, frozenset())
    known = {intent.broker_order_id for intent in state.intents if intent.broker_order_id is not None}
    mismatch = compare_account(
        expected_positions=ledger.positions, excluded_positions={},
        broker_positions={position.symbol: position.quantity for position in account.positions},
        known_order_ids=frozenset(known),
        broker_order_ids=frozenset(order.order_id for order in account.orders),
    )
    if ledger.cash != account.cash:
        mismatch = ReconciliationMismatch(True, mismatch.manual_symbols)
    if mismatch.freeze:
        return state, mismatch
    orders = {order.order_id: order for order in account.orders}
    if len(orders) != len(account.orders) or len(known) != sum(
        intent.broker_order_id is not None for intent in state.intents
    ):
        return state, ReconciliationMismatch(True, mismatch.manual_symbols)
    for intent in state.intents:
        if intent.broker_order_id is None:
            if intent.status in {OrderStatus.UNKNOWN, OrderStatus.WORKING, OrderStatus.CANCEL_PENDING}:
                return state, ReconciliationMismatch(True, mismatch.manual_symbols)
            continue
        order = orders.get(intent.broker_order_id)
        if order is None or (
            order.intent.intent_id != intent.intent_id or order.intent.symbol != intent.symbol
            or order.intent.side is not intent.side or order.intent.quantity != intent.quantity
            or order.intent.details != intent.details
        ):
            return state, ReconciliationMismatch(True, mismatch.manual_symbols)
        if order.status is not intent.status and not (
            order.status in _TERMINAL and intent.status in {OrderStatus.WORKING, OrderStatus.CANCEL_PENDING}
        ):
            return state, ReconciliationMismatch(True, mismatch.manual_symbols)
        if order.status is OrderStatus.FILLED and (
            order.fill_price is None or not order.fill_price.is_finite() or order.fill_price <= 0
            or order.fill_day is None or order.fill_day > day
        ):
            return state, ReconciliationMismatch(True, mismatch.manual_symbols)
        if order.status in {OrderStatus.EXPIRED, OrderStatus.CANCELLED} and (
            order.fill_price is not None or order.fill_day is not None
        ):
            return state, ReconciliationMismatch(True, mismatch.manual_symbols)
    intents = []
    for intent in state.intents:
        if intent.broker_order_id is None:
            if intent.status is OrderStatus.INTENT_SAVED:
                aborted = replace(intent, status=OrderStatus.NOT_SENT)
                sequence = append_dispatch_event(journal, aborted, EventType.ABORTED_BEFORE_SEND, None)
                intent = replace(aborted, applied_sequence=sequence)
        else:
            order = orders[intent.broker_order_id]
            if order.status in _TERMINAL and intent.status is not order.status:
                intent = _finish_order(intent, order, day, journal)
        intents.append(intent)
    return replace(state, ledger=ledger, intents=tuple(intents)), mismatch
