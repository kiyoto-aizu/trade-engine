from dataclasses import replace
from decimal import Decimal

import pytest

from src.domain.swing.corporate_action import FractionSettlementUnavailable
from src.domain.swing.exit_plan import take_profit_price
from src.domain.swing.shadow_position import ShadowPosition, advance_shadow_day
from src.domain.swing.tick_size import TickGroup
from tests.swing_builders import code, make_bar, make_business_days


DAYS = make_business_days(12)
SYMBOL = code(1)
FEE = Decimal("0.00105")


def position(quantity=100):
    return ShadowPosition(
        "trade-1", SYMBOL, DAYS[0], quantity, Decimal("100"),
        take_profit_price(Decimal("100"), TickGroup.STANDARD),
        quantity * Decimal("100") * (1 + FEE),
    )


def advance(holding, index, *, close="100", **overrides):
    bar = replace(make_bar(SYMBOL, DAYS[index], close), **overrides)
    return advance_shadow_day(
        holding, bar=bar, business_days=DAYS, lower_limit=Decimal("1"),
        upper_limit=Decimal("1000"), tick_group=TickGroup.STANDARD, fee_rate=FEE,
    )


def test_shadow_ignores_entry_day_profit_and_closes_at_next_open():
    first = advance(position(), 0, high=Decimal("110"))
    assert first.closed is None
    second = advance(first.position, 1, open=Decimal("105"), high=Decimal("106"))
    assert second.position is None
    assert second.closed.proceeds == Decimal("10500") * (1 - FEE)
    assert second.closed.entry_cost == Decimal("10000") * (1 + FEE)


def test_shadow_d10_skips_intraday_and_uses_close_even_above_target():
    holding = position()
    for day in range(9):
        holding = advance(holding, day).position
    result = advance(holding, 9, open=Decimal("120"), high=Decimal("125"), close="115")
    assert result.closed.closed_on == DAYS[9]
    assert result.closed.proceeds == Decimal("11500") * (1 - FEE)


def test_shadow_reverse_split_settles_fraction_without_fee():
    first = advance(position(101), 0)
    adjusted = advance(first.position, 1, close="200", open=Decimal("200"),
                       high=Decimal("200"), adj_factor=Decimal("2"))
    assert adjusted.position.quantity == 50
    assert adjusted.position.fractional_proceeds == Decimal("100")
    closed = advance(adjusted.position, 2, close="210", open=Decimal("210"), high=Decimal("210"))
    assert closed.closed.fractional_proceeds == Decimal("100")
    assert closed.closed.proceeds == Decimal("10500") * (1 - FEE) + Decimal("100")


def test_fraction_only_position_finishes_at_close():
    first = advance(position(1), 0)
    closed = advance(first.position, 1, close="201", adj_factor=Decimal("2"))
    assert closed.position is None
    assert closed.closed.closed_on == DAYS[1]
    assert closed.closed.proceeds == Decimal("100")


def test_unavailable_d10_close_keeps_shadow_until_next_day():
    holding = position()
    for day in range(9):
        holding = advance(holding, day).position
    missed = advance(holding, 9, close=None)
    assert missed.closed is None
    result = advance(missed.position, 10, close="110", open=Decimal("110"), high=Decimal("110"))
    assert result.closed.closed_on == DAYS[10]
    assert result.closed.proceeds == Decimal("11000") * (1 - FEE)


def test_missing_fraction_close_and_skipped_business_day_fail_explicitly():
    first = advance(position(101), 0)
    with pytest.raises(FractionSettlementUnavailable):
        advance(first.position, 1, close=None, adj_factor=Decimal("2"))
    with pytest.raises(ValueError, match="business days"):
        advance(first.position, 2)


def test_rounded_split_factor_is_recorded_in_shadow_result():
    first = advance(replace(position(), target_price=Decimal("110")), 0)
    split = advance(first.position, 1, close="9", adj_factor=Decimal("0.09090909090909091"))
    assert split.position.quantity == 1100
    assert split.position.target_price == Decimal("10")
    closed = advance(split.position, 2, close="10")
    assert closed.closed.factor_approximated
