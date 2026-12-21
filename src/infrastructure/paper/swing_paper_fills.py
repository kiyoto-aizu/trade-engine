"""ペーパーの注文と口座に domain の約定判定を適用する。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

from src.domain.swing.exit_plan import holding_day, take_profit_price
from src.domain.swing.fill_simulation import (
    simulate_close_sell, simulate_intraday_sell, simulate_open_buy, simulate_open_sell,
)
from src.domain.swing.models import DailyBar, EXACT_DECIMAL_CONTEXT
from src.domain.swing.order_models import Fill, OrderType, PaperStage, Side
from src.domain.swing.tick_size import TickGroup
from src.infrastructure.paper.swing_paper_models import PaperOrder, PaperPosition


def calculate_paper_fill(
    order: PaperOrder, position: PaperPosition | None, bar: DailyBar, stage: PaperStage,
    day: date, business_days: Sequence[date], *,
    allow_d1_take_profit: bool, allow_d10_morning_take_profit: bool,
) -> Fill | None:
    details = order.intent.details
    if details is None:
        raise ValueError("missing paper order details")
    if order.intent.side is Side.BUY:
        return simulate_open_buy(bar.open, details.price, order.intent.quantity) if stage is PaperStage.OPEN else None
    if position is None or position.quantity < order.intent.quantity:
        raise ValueError("paper sell exceeds position")
    number = holding_day(position.entry_day, day, business_days)
    is_time_exit = details.order_type in {OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON}
    is_limit = details.order_type in {OrderType.LIMIT, OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON}
    if stage is PaperStage.OPEN and is_limit:
        return simulate_open_sell(bar.open, details.price, order.intent.quantity, number,
                                  is_time_exit=is_time_exit,
                                  allow_d10_morning_take_profit=allow_d10_morning_take_profit)
    if stage is PaperStage.INTRADAY and is_limit:
        return simulate_intraday_sell(bar.high, details.price, order.intent.quantity, number,
                                      is_time_exit=is_time_exit, allow_d1_take_profit=allow_d1_take_profit,
                                      allow_d10_morning_take_profit=allow_d10_morning_take_profit)
    if stage is PaperStage.CLOSE and details.order_type is not OrderType.LIMIT:
        return simulate_close_sell(bar.close, order.intent.quantity, details.order_type)
    return None


def apply_paper_fill(
    cash: Decimal, positions: dict[str, PaperPosition], order: PaperOrder, fill: Fill,
    day: date, fee_rate: Decimal, tick_groups: Mapping[str, TickGroup],
) -> Decimal:
    symbol = order.intent.symbol
    with localcontext(EXACT_DECIMAL_CONTEXT):
        amount = fill.price * fill.quantity
        if order.intent.side is Side.BUY:
            if symbol in positions:
                raise ValueError("paper duplicate position")
            if symbol not in tick_groups:
                raise ValueError("missing paper tick group")
            positions[symbol] = PaperPosition(
                symbol, fill.quantity, day, fill.price, take_profit_price(fill.price, tick_groups[symbol]),
                order.intent.intent_id,
            )
            return cash - amount * (1 + fee_rate)
        position = positions[symbol]
        remaining = position.quantity - fill.quantity
        if remaining:
            positions[symbol] = replace(position, quantity=remaining)
        else:
            del positions[symbol]
        return cash + amount * (1 - fee_rate)
