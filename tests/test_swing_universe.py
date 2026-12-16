from datetime import date

import pytest

from src.domain.swing.models import F2_PARAMS_V1, ListedPeriod, SignalMode
from src.domain.swing.tick_size import TickGroup
from src.domain.swing.universe import (
    determine_tick_group,
    is_common_stock_code,
    is_in_production_universe,
    is_target_scale_category,
    select_master_snapshot,
    select_production_universe,
    select_research_universe,
)
from tests.swing_builders import code, make_master

T = date(2030, 3, 4)
PREVIOUS = date(2030, 3, 1)
LATER = date(2030, 3, 5)


@pytest.mark.parametrize(("stock", "expected"), [("X0010", True), ("X0011", False), ("X001", False)])
def test_common_stock_code_is_five_chars_ending_with_zero(stock, expected):
    assert is_common_stock_code(stock) is expected


@pytest.mark.parametrize("market", ["0111", "0112", "0113"])
def test_production_universe_accepts_target_markets(market):
    assert is_in_production_universe(make_master(code(1), T, market=market))


@pytest.mark.parametrize(
    "row",
    [
        make_master(code(1), T, market="0105"),
        make_master(code(1), T, market=None),
        make_master(code(1), T, product="012"),
        make_master("X0011", T),
    ],
)
def test_production_universe_rejects_other_rows(row):
    assert not is_in_production_universe(row)


def test_select_production_universe():
    snapshot = {code(1): make_master(code(1), T), code(2): make_master(code(2), T, product="012")}
    assert select_production_universe(snapshot) == {code(1)}


def test_research_universe_uses_listing_period_inclusive():
    periods = [
        ListedPeriod("X001", T, None),
        ListedPeriod("X002", PREVIOUS, T),
        ListedPeriod("X003", PREVIOUS, PREVIOUS),
        ListedPeriod("X004", LATER, None),
    ]
    codes = [code(1), code(2), code(3), code(4), "X0011", code(5)]
    assert select_research_universe(codes, periods, T) == {code(1), code(2)}


@pytest.mark.parametrize(
    ("scale", "expected"),
    [
        ("TOPIX Core30", True),
        ("TOPIX Large70", True),
        ("TOPIX Mid400", True),
        ("TOPIX Small 1", True),
        ("TOPIX Small1", False),
        ("TOPIX Small 2", False),
        ("-", False),
        (None, False),
    ],
)
def test_target_scale_category_is_exact_match(scale, expected):
    assert is_target_scale_category(scale, F2_PARAMS_V1) is expected


@pytest.mark.parametrize(
    ("scale", "group"),
    [
        ("TOPIX Core30", TickGroup.TOPIX500),
        ("TOPIX Large70", TickGroup.TOPIX500),
        ("TOPIX Mid400", TickGroup.TOPIX500),
        ("TOPIX Small 1", TickGroup.STANDARD),
        (None, TickGroup.STANDARD),
    ],
)
def test_tick_group_from_scale_category(scale, group):
    assert determine_tick_group(scale) is group


def test_production_snapshot_uses_only_signal_date():
    rows = [make_master(code(1), PREVIOUS), make_master(code(2), T), make_master(code(3), LATER)]
    assert set(select_master_snapshot(rows, T, SignalMode.PRODUCTION)) == {code(2)}


def test_research_snapshot_uses_latest_on_or_before_signal_date():
    rows = [
        make_master(code(1), PREVIOUS, scale="TOPIX Mid400"),
        make_master(code(1), T, scale="TOPIX Small 1"),
        make_master(code(1), LATER, scale="TOPIX Core30"),
        make_master(code(2), PREVIOUS, scale="TOPIX Mid400"),
        make_master(code(3), LATER),
    ]
    snapshot = select_master_snapshot(rows, T, SignalMode.RESEARCH)
    assert {stock: row.scale_category for stock, row in snapshot.items()} == {
        code(1): "TOPIX Small 1",
        code(2): "TOPIX Mid400",
    }


def test_duplicate_master_row_is_rejected():
    rows = [make_master(code(1), T), make_master(code(1), PREVIOUS), make_master(code(1), PREVIOUS)]
    with pytest.raises(ValueError):
        select_master_snapshot(rows, T, SignalMode.RESEARCH)
