"""合成データによる決済計画と約定判定のテスト。"""

from datetime import date
from decimal import Decimal

import pytest

from src.domain.swing.exit_plan import holding_day, plan_exit, take_profit_price
from src.domain.swing.fill_simulation import (
    simulate_close_sell,
    simulate_intraday_sell,
    simulate_open_buy,
    simulate_open_sell,
)
from src.domain.swing.models import ReasonCode
from src.domain.swing.order_models import ActiveSell, Fill, OrderStatus, OrderType
from src.domain.swing.tick_size import TickGroup
from tests.swing_builders import make_business_days


@pytest.fixture
def calendar():
    return make_business_days(12, date(2030, 1, 7))


def exit_for(calendar, index, **kwargs):
    args = {
        "entry_day": calendar[0], "target_day": calendar[index], "business_days": calendar,
        "target_price": Decimal("103"), "lower_limit": Decimal("80"),
        "upper_limit": Decimal("120"), "tick_group": TickGroup.STANDARD, "is_half_day": False,
    }
    args.update(kwargs)
    return plan_exit(**args)


def test_holding_day_uses_business_calendar(calendar):
    assert holding_day(calendar[0], calendar[5], calendar) == 6
    with pytest.raises(ValueError):
        holding_day(calendar[0], date(2030, 1, 12), calendar)
    with pytest.raises(ValueError):
        holding_day(calendar[0], calendar[2], calendar[::-1])


def test_d9_expiry_does_not_block_d10(calendar):
    previous = ActiveSell(OrderStatus.WORKING, calendar[8])
    order, reason = exit_for(calendar, 9, active_sells=[previous])
    assert reason is None
    assert order.order_type is OrderType.FUNARI_AFTERNOON
    assert order.expires_on == calendar[9]
    assert exit_for(calendar, 8, active_sells=[previous]) == (None, None)
    unknown = ActiveSell(OrderStatus.UNKNOWN, calendar[8])
    assert exit_for(calendar, 9, active_sells=[unknown]) == (None, None)


def test_exit_price_limits_and_half_day(calendar):
    order, _ = exit_for(calendar, 0)
    assert order.order_type is OrderType.LIMIT
    assert order.expires_on == calendar[8]
    assert exit_for(calendar, 0, target_price=Decimal("121")) == (None, ReasonCode.TP_OUT_OF_RANGE)
    order, _ = exit_for(calendar, 9, target_price=Decimal("121"), is_half_day=True)
    assert (order.order_type, order.price) == (OrderType.CLOSE_MORNING, Decimal(0))
    order, _ = exit_for(calendar, 10, target_price=Decimal("79"), is_half_day=True)
    assert (order.order_type, order.price, order.expires_on) == (
        OrderType.FUNARI_MORNING, Decimal("80"), calendar[10],
    )
    assert take_profit_price(Decimal("971"), TickGroup.TOPIX500) == Decimal("1000.5")
    with pytest.raises(ValueError):
        exit_for(calendar, 0, lower_limit=Decimal("121"))


def test_entry_open_and_exit_boundaries():
    assert simulate_open_buy(None, Decimal("100"), 100) is None
    assert simulate_open_buy(Decimal("101"), Decimal("100"), 100) is None
    assert simulate_open_buy(Decimal("100"), Decimal("100"), 100) == Fill(Decimal("100"), 100)
    assert simulate_open_sell(Decimal("103"), Decimal("103"), 100, 1) is None
    assert simulate_open_sell(Decimal("103"), Decimal("103"), 100, 2) == Fill(Decimal("103"), 100)
    assert simulate_intraday_sell(Decimal("103.9"), Decimal("103"), 100, 1) is None
    assert simulate_intraday_sell(Decimal("104"), Decimal("103"), 100, 1) == Fill(Decimal("103"), 100)
    assert simulate_intraday_sell(
        Decimal("104"), Decimal("103"), 100, 1, allow_d1_take_profit=False
    ) is None
    assert simulate_open_sell(
        Decimal("105"), Decimal("103"), 100, 10, is_time_exit=True,
        allow_d10_morning_take_profit=False,
    ) is None
    assert simulate_intraday_sell(
        Decimal("105"), Decimal("103"), 100, 10, is_time_exit=True,
        allow_d10_morning_take_profit=False,
    ) is None
    assert simulate_open_sell(
        Decimal("105"), Decimal("103"), 100, 11, is_time_exit=True,
        allow_d10_morning_take_profit=False,
    ) == Fill(Decimal("105"), 100)
    assert simulate_close_sell(None, 100, OrderType.FUNARI_AFTERNOON) is None
    assert simulate_close_sell(Decimal("99"), 100, OrderType.CLOSE_AFTERNOON) == Fill(Decimal("99"), 100)
    with pytest.raises(ValueError):
        simulate_close_sell(Decimal("99"), 100, OrderType.LIMIT)
