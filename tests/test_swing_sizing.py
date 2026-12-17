from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

import pytest

from src.domain.swing.models import (
    Candidate,
    EntryRequest,
    LedgerDrift,
    PendingBuy,
    PositionValuation,
    ReasonCode,
    SizingContext,
    WindowSum,
)
from src.domain.swing.sizing import (
    calculate_available_cash,
    calculate_budget,
    calculate_equity,
    calculate_ledger_drift,
    calculate_lot_quantity,
    calculate_entry_limit_price,
    plan_entries,
    to_entry_requests,
)
from src.domain.swing.tick_size import TickGroup

D = Decimal
FEE = D("0.00105")
STANDARD = TickGroup.STANDARD
TOPIX500 = TickGroup.TOPIX500


def context(**overrides):
    values = dict(
        ledger_cash=D("300000"),
        positions=(),
        pending_buys=(),
        excluded_codes=frozenset(),
        remaining_new_entries=3,
        max_positions=3,
        max_order_amount=D("200000"),
        fee_rate=FEE,
    )
    values.update(overrides)
    return SizingContext(**values)


def request(stock, close, group=STANDARD, upper=None):
    return EntryRequest(stock, D(close), group, None if upper is None else D(upper))


def planned(result):
    return [(plan.code, plan.quantity, plan.limit_price) for plan in result.plans]


def skipped(result):
    return [(skip.code, skip.reason) for skip in result.skips]


# --- 資産・現金・予算 -------------------------------------------------------


def test_equity_is_ledger_cash_plus_marked_positions():
    positions = (PositionValuation("X9010", 100, D("1500")), PositionValuation("X9020", 200, D("250.5")))
    assert calculate_equity(D("100000"), positions) == D("300100")


def test_available_cash_reserves_working_and_unknown_buys():
    pending = (PendingBuy("X9010", D("100105")), PendingBuy("X9020", D("50000"), is_unknown=True))
    assert calculate_available_cash(D("300000"), pending) == D("149895")


@pytest.mark.parametrize(
    ("equity", "available", "expected"),
    [
        ("900000", "900000", Fraction(200000)),
        ("300000", "300000", Fraction(100000)),
        ("300000", "50000", Fraction(D("50000")) / Fraction(D("1.00105"))),
    ],
    ids=["max_order_amount", "equity_per_slot", "available_cash"],
)
def test_budget_is_min_of_three_caps(equity, available, expected):
    assert calculate_budget(D(equity), D(available), 3, D("200000"), FEE) == expected


def test_budget_rejects_non_positive_max_positions():
    with pytest.raises(ValueError):
        calculate_budget(D("300000"), D("300000"), 0, D("200000"), FEE)


# --- 数量 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("budget", "price", "quantity"),
    [
        (Fraction(100000), "1000", 100),
        (Fraction(100000) - Fraction(1, 100), "1000", 0),
        (Fraction(100000), "1000.5", 0),
        (Fraction(199999), "999", 200),
        (Fraction(0), "100", 0),
        (Fraction(-1), "100", 0),
    ],
)
def test_lot_quantity_boundary(budget, price, quantity):
    assert calculate_lot_quantity(budget, D(price), 100) == quantity


def test_lot_quantity_rejects_non_positive_price():
    with pytest.raises(ValueError):
        calculate_lot_quantity(Fraction(100000), D("0"), 100)


# --- 寄指の指値 ---------------------------------------------------------------


@pytest.mark.parametrize(("group", "expected"), [(TOPIX500, "999.9"), (STANDARD, "999")])
def test_limit_price_is_budget_per_share_rounded_down_to_tick(group, expected):
    result = plan_entries([request("X0010", "950", group)], context(ledger_cash=D("299999.97")))

    assert planned(result) == [("X0010", 100, D(expected))]
    assert result.plans[0].reserved_cost == 100 * D(expected) * (1 + FEE)
    assert result.plans[0].budget == D("99999")


def test_limit_price_is_capped_by_next_day_upper_limit():
    result = plan_entries([request("X0010", "600")], context())

    assert planned(result) == [("X0010", 100, D("700"))]


def test_limit_price_uses_given_upper_limit_when_provided():
    result = plan_entries([request("X0010", "600", upper="650")], context())

    assert planned(result) == [("X0010", 100, D("650"))]


def test_limit_price_rejects_non_positive_quantity():
    with pytest.raises(ValueError):
        calculate_entry_limit_price(Fraction(100000), 0, STANDARD, D("1300"))


@pytest.mark.parametrize(
    "upper_limit",
    ["0", "-1", "900", "900.33", "1000.3"],
)
def test_invalid_upper_limit_is_skipped(upper_limit):
    result = plan_entries([request("X0010", "1000", TOPIX500, upper=upper_limit)], context())

    assert planned(result) == []
    assert skipped(result) == [("X0010", ReasonCode.LIMIT_VIOLATION)]


def test_negative_close_is_skipped_as_limit_violation():
    result = plan_entries([request("X0010", "-100")], context())

    assert planned(result) == []
    assert skipped(result) == [("X0010", ReasonCode.LIMIT_VIOLATION)]


def test_lot_size_mismatch_is_rejected():
    with pytest.raises(ValueError):
        plan_entries([request("X0010", "300")], context(lot_size=200))


# --- 発注計画 ---------------------------------------------------------------


def test_cash_is_reserved_for_each_planned_order():
    requests = [request("X0010", "300"), request("X0020", "300"), request("X0030", "300")]

    result = plan_entries(requests, context())

    assert planned(result) == [("X0010", 300, D("333")), ("X0020", 300, D("333")), ("X0030", 300, D("332"))]
    total_cost = sum(plan.reserved_cost for plan in result.plans)
    assert result.remaining_available_cash == D("300000") - total_cost
    assert result.remaining_available_cash >= 0
    assert result.equity == D("300000")


@pytest.mark.parametrize(("cash", "expected"), [("100105", [("X0010", 100, D("1000"))]), ("100104.99", [])])
def test_available_cash_cap_boundary_including_fee(cash, expected):
    positions = (PositionValuation("X9010", 400, D("1500")),)

    result = plan_entries([request("X0010", "1000")], context(ledger_cash=D(cash), positions=positions))

    assert planned(result) == expected
    if not expected:
        assert skipped(result) == [("X0010", ReasonCode.SIZE_BELOW_LOT)]


def test_size_below_lot_does_not_use_a_slot():
    requests = [request("X0010", "1000.5", TOPIX500), request("X0020", "500")]

    result = plan_entries(requests, context(remaining_new_entries=1))

    assert skipped(result) == [("X0010", ReasonCode.SIZE_BELOW_LOT)]
    assert planned(result) == [("X0020", 200, D("500"))]


def test_size_below_lot_skip_records_budget_and_available_cash():
    result = plan_entries(
        [request("X0010", "100000")],
        context(ledger_cash=D("100"), remaining_new_entries=1),
    )

    assert len(result.skips) == 1
    assert result.skips[0].reason is ReasonCode.SIZE_BELOW_LOT
    assert result.skips[0].budget is not None
    assert result.skips[0].available_cash == D("100")


def test_slots_count_positions_working_and_unknown_buys():
    positions = (PositionValuation("X9010", 100, D("1000")),)
    pending = (PendingBuy("X9020", D("100105"), is_unknown=True),)

    result = plan_entries([request("X0010", "300"), request("X0020", "300")], context(positions=positions, pending_buys=pending))

    assert [plan.code for plan in result.plans] == ["X0010"]
    assert skipped(result) == [("X0020", ReasonCode.SLOT_FULL)]


def test_daily_new_entry_limit_caps_plans():
    result = plan_entries([request("X0010", "300"), request("X0020", "300")], context(remaining_new_entries=1))

    assert [plan.code for plan in result.plans] == ["X0010"]
    assert skipped(result) == [("X0020", ReasonCode.SLOT_FULL)]


def test_held_and_excluded_codes_are_skipped_without_using_slots():
    positions = (PositionValuation("X0010", 100, D("300")),)
    pending = (PendingBuy("X0020", D("30031.5")),)
    requests = [request("X0010", "300"), request("X0020", "300"), request("X0030", "300"), request("X0040", "300")]

    result = plan_entries(
        requests,
        context(positions=positions, pending_buys=pending, excluded_codes=frozenset({"X0030"})),
    )

    assert skipped(result) == [
        ("X0010", ReasonCode.ALREADY_HELD),
        ("X0020", ReasonCode.ALREADY_HELD),
        ("X0030", ReasonCode.EXCLUDED_HOLDING),
    ]
    assert [plan.code for plan in result.plans] == ["X0040"]


def test_duplicate_request_is_already_held():
    result = plan_entries([request("X0010", "300"), request("X0010", "300")], context())

    assert skipped(result) == [("X0010", ReasonCode.ALREADY_HELD)]


# --- 口座の買付可能額（本番の上限確認） ---------------------------------------


def test_account_funds_outside_f2_do_not_change_quantity():
    requests = [request("X0010", "300"), request("X0020", "500")]

    without_account = plan_entries(requests, context())
    with_large_account = plan_entries(requests, context(account_buying_power=D("100000000")))

    assert with_large_account.plans == without_account.plans


@pytest.mark.parametrize(("margin", "is_planned"), [("0", True), ("-0.01", False)])
def test_account_buying_power_minus_unknown_buys_must_cover_order(margin, is_planned):
    unknown = PendingBuy("X9010", D("50000"), is_unknown=True)
    working = PendingBuy("X9020", D("70000"))
    base = context(ledger_cash=D("500000"), pending_buys=(unknown, working))
    order_cost = plan_entries([request("X0010", "500")], base).plans[0].reserved_cost
    # 受付済みの発注中の買付は口座側で拘束済みなので差し引かず、UNKNOWN の買付だけを差し引く。
    buying_power = order_cost + D("50000") + D(margin)

    result = plan_entries([request("X0010", "500")], replace(base, account_buying_power=buying_power))

    if is_planned:
        assert [plan.code for plan in result.plans] == ["X0010"]
    else:
        assert skipped(result) == [("X0010", ReasonCode.CASH_INSUFFICIENT)]


def test_account_check_includes_orders_planned_earlier_in_same_run():
    requests = [request("X0010", "1000"), request("X0020", "1000"), request("X0030", "600")]

    result = plan_entries(requests, context(account_buying_power=D("170178.5")))

    assert planned(result) == [("X0010", 100, D("1000")), ("X0030", 100, D("700"))]
    assert skipped(result) == [("X0020", ReasonCode.CASH_INSUFFICIENT)]


@pytest.mark.parametrize(
    ("account", "ledger", "expected"),
    [
        ("90", "100", LedgerDrift(True, 0.9)),
        ("100", "100", LedgerDrift(False, 1.0)),
        ("100", "0", LedgerDrift(False, None)),
    ],
)
def test_ledger_drift(account, ledger, expected):
    assert calculate_ledger_drift(D(account), D(ledger)) == expected


def test_entry_requests_from_candidates_keep_order_and_tick_group():
    candidate = Candidate(
        code="X0010",
        close=D("950"),
        adjusted_close=D("950"),
        sma=WindowSum(D("27500"), 25),
        turnover=WindowSum(D("1200000000"), 20),
        history_bars=70,
        sma_deviation=-0.136,
        scale_category="TOPIX Mid400",
        tick_group=TOPIX500,
    )
    assert to_entry_requests([candidate]) == (EntryRequest("X0010", D("950"), TOPIX500),)
