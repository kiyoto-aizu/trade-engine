from itertools import product
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from src.domain.swing.models import ReasonCode
from src.domain.swing.order_models import OrderStatus, OrderType, Side
from src.domain.swing.safety import (
    Operation, OrderSafetyContext, OrderSafetyInput, ReservedSell, StopState, TradingMode,
    check_order_safety, check_send_count, drawdown_halt, stop_reason, validate_mode,
)
from src.domain.swing.tick_size import TickGroup


@pytest.mark.parametrize("operation", list(Operation))
def test_frozen_and_manual_symbol_block_every_operation(operation):
    assert stop_reason(StopState(is_frozen=True), "A", operation) is ReasonCode.FREEZE
    assert stop_reason(StopState(manual_symbols=frozenset({"A"})), "A", operation) is ReasonCode.MANUAL_REQUIRED


@pytest.mark.parametrize("operation", list(Operation))
def test_emergency_only_allows_buy_cancel(operation):
    reason = stop_reason(StopState(is_emergency_stop=True), "A", operation)
    assert reason == (None if operation is Operation.CANCEL_BUY else ReasonCode.EMERGENCY_STOP)


def test_manual_hold_blocks_new_entries_but_not_other_symbol_exits():
    state = StopState(manual_symbols=frozenset({"A"}))
    assert stop_reason(state, "B", Operation.SUBMIT_BUY) is ReasonCode.HALT_NEW_ENTRIES
    assert stop_reason(state, "B", Operation.SUBMIT_SELL) is None
    with pytest.raises(ValueError):
        stop_reason(state, "B", "invalid")


def test_modes_fail_closed_without_live_adapter():
    validate_mode(mode=TradingMode.PAPER, state_mode=TradingMode.PAPER,
                  enable_live_ordering=True, is_demo=False, cli_live=True, legacy_live=False)
    with pytest.raises(ValueError):
        validate_mode(mode=TradingMode.PAPER, state_mode=TradingMode.LIVE,
                      enable_live_ordering=False, is_demo=True, cli_live=False, legacy_live=False)
    for enabled, demo, cli, legacy in product((False, True), repeat=4):
        exception = NotImplementedError if enabled and not demo and cli and not legacy else ValueError
        with pytest.raises(exception):
            validate_mode(mode=TradingMode.LIVE, state_mode=TradingMode.LIVE,
                          enable_live_ordering=enabled, is_demo=demo, cli_live=cli, legacy_live=legacy)


DAY = date(2030, 1, 7)


def safety_context():
    return OrderSafetyContext(
        DAY, {}, frozenset(), frozenset(), frozenset(), (), 0, 0, 0, 3, 3,
        Decimal("200000"), 4, 20,
    )


def buy():
    return OrderSafetyInput("A", Side.BUY, OrderType.OPEN_LIMIT_MORNING, 100, Decimal("100"),
                            DAY, DAY, TickGroup.STANDARD, Decimal("80"), Decimal("120"))


def test_buy_limits_and_duplicate_defense():
    ctx = safety_context()
    assert check_order_safety(buy(), ctx).reason is None
    assert check_order_safety(buy(), replace(ctx, excluded_symbols=frozenset({"A"}))).reason is ReasonCode.EXCLUDED_HOLDING
    assert check_order_safety(buy(), replace(ctx, pending_buy_symbols=frozenset({"A"}))).reason is ReasonCode.ALREADY_HELD
    assert check_order_safety(buy(), replace(ctx, bought_today=frozenset({"A"}))).reason is ReasonCode.ALREADY_HELD
    assert check_order_safety(buy(), replace(ctx, held_quantities={"B": 100, "C": 100, "D": 100})).reason is ReasonCode.SLOT_FULL
    assert check_order_safety(buy(), replace(ctx, max_order_amount=Decimal("9999"))).reason is ReasonCode.LIMIT_VIOLATION
    assert check_order_safety(buy(), replace(ctx, symbol_send_count=4)).is_manual_required
    assert check_order_safety(buy(), replace(ctx, total_send_count=20)).reason is ReasonCode.HALT_NEW_ENTRIES


def test_sell_quantity_expiry_and_no_money_cap():
    ctx = replace(safety_context(), held_quantities={"A": 100}, max_order_amount=Decimal("1"))
    sell = replace(buy(), side=Side.SELL, order_type=OrderType.FUNARI_AFTERNOON)
    assert check_order_safety(sell, ctx).reason is None
    pending = ReservedSell("A", 100, OrderStatus.WORKING, DAY)
    assert check_order_safety(sell, replace(ctx, reserved_sells=(pending,))).is_manual_required
    previous = replace(pending, expires_on=date(2030, 1, 6))
    assert check_order_safety(sell, replace(ctx, reserved_sells=(previous,))).reason is None
    unknown = replace(previous, status=OrderStatus.UNKNOWN)
    assert check_order_safety(sell, replace(ctx, reserved_sells=(unknown,))).is_manual_required
    close = replace(sell, order_type=OrderType.CLOSE_AFTERNOON, price=Decimal(0))
    assert check_order_safety(close, replace(ctx, total_send_count=20)).is_halt_new_entries
    assert check_order_safety(replace(close, price=Decimal("1")), ctx).reason is ReasonCode.LIMIT_VIOLATION


def test_send_caps_apply_to_cancellations_and_drawdown_boundary():
    kwargs = dict(symbol_send_count=3, total_send_count=20, max_symbol_sends=4, max_total_sends=20)
    assert check_send_count(operation=Operation.CANCEL_BUY, **kwargs).reason is None
    assert check_send_count(operation=Operation.CANCEL_SELL, **kwargs).is_halt_new_entries
    assert check_send_count(operation=Operation.CANCEL_BUY, **(kwargs | {"symbol_send_count": 4})).is_manual_required
    assert drawdown_halt(Decimal("75"), Decimal("100"), Decimal("0.25"))
    assert not drawdown_halt(Decimal("75.01"), Decimal("100"), Decimal("0.25"))
