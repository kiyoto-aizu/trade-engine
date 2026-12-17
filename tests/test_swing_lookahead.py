"""先読みの検出（詳細設計20 11章）: t より後の入力を足しても、t の判定・数量・指値が変わらないこと。"""

from dataclasses import replace
from decimal import Decimal

import pytest

from src.domain.swing.models import ListedPeriod, SignalInput, SignalMode, SizingContext
from src.domain.swing.signal_rules import decide_candidates
from src.domain.swing.sizing import plan_entries, to_entry_requests
from tests.swing_builders import (
    build_market,
    candidate_closes,
    code,
    make_bar,
    make_bars,
    make_business_days,
    make_master,
)

D = Decimal
ALL_DAYS = make_business_days(75)
DAYS = ALL_DAYS[:70]
FUTURE_DAYS = ALL_DAYS[70:]
T = DAYS[-1]
NEWCOMER = code(700)
LATE_TRADER = code(701)


def _base_bars():
    return build_market(
        DAYS,
        {
            code(1): candidate_closes(len(DAYS), last="85"),
            code(2): candidate_closes(len(DAYS), last="90"),
            code(3): candidate_closes(len(DAYS), last="88"),
        },
    )


def _with_future_bars(bars):
    extended = {stock: list(series) for stock, series in bars.items()}
    for stock, series in extended.items():
        for index, day in enumerate(FUTURE_DAYS):
            # 翌日に分割があり、その後に価格・売買代金が大きく変わる。
            future = make_bar(stock, day, "40", turnover="1")
            series.append(replace(future, adj_factor=D("0.5")) if index == 0 else future)
    extended[NEWCOMER] = make_bars(NEWCOMER, FUTURE_DAYS, ["50"] * len(FUTURE_DAYS))
    # t 以前から上場しているが、t より後にしか日足がない銘柄。
    extended[LATE_TRADER] = make_bars(LATE_TRADER, FUTURE_DAYS, ["60"] * len(FUTURE_DAYS))
    return extended


def _sizing_context():
    return SizingContext(
        ledger_cash=D("300000"),
        positions=(),
        pending_buys=(),
        excluded_codes=frozenset(),
        remaining_new_entries=3,
        max_positions=3,
        max_order_amount=D("200000"),
        fee_rate=D("0.00105"),
    )


@pytest.mark.parametrize("mode", [SignalMode.PRODUCTION, SignalMode.RESEARCH])
def test_future_inputs_do_not_change_signal_quantity_or_limit_price(mode):
    bars = _base_bars()
    master_rows = [make_master(stock, T) for stock in bars]
    listed = [ListedPeriod(stock[:4], DAYS[0], None) for stock in [*bars, LATE_TRADER]]
    base_input = SignalInput(mode, T, DAYS, bars, master_rows, listed)

    future_bars = _with_future_bars(bars)
    future_rows = master_rows + [
        make_master(stock, day, scale="TOPIX Core30") for stock in future_bars for day in FUTURE_DAYS
    ]
    future_listed = [*listed, ListedPeriod(NEWCOMER[:4], FUTURE_DAYS[0], None)]
    future_input = SignalInput(mode, T, ALL_DAYS, future_bars, future_rows, future_listed)

    base = decide_candidates(base_input)
    with_future = decide_candidates(future_input)

    assert [candidate.code for candidate in base.candidates] == [code(1), code(3), code(2)]
    assert with_future == base

    base_plan = plan_entries(to_entry_requests(base.candidates), _sizing_context())
    future_plan = plan_entries(to_entry_requests(with_future.candidates), _sizing_context())
    assert base_plan.plans
    assert future_plan == base_plan
