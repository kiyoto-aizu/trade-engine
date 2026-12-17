from decimal import Decimal
from fractions import Fraction

import pytest

from src.domain.swing.tick_size import (
    TickGroup,
    get_minimum_price,
    get_tick_size,
    round_down_to_tick,
    round_up_to_tick,
)

D = Decimal
TOPIX500 = TickGroup.TOPIX500
STANDARD = TickGroup.STANDARD


@pytest.mark.parametrize(
    ("price", "group", "tick"),
    [
        ("1000", TOPIX500, "0.1"),
        ("1000.1", TOPIX500, "0.5"),
        ("3000", TOPIX500, "0.5"),
        ("3000.1", TOPIX500, "1"),
        ("30000", TOPIX500, "5"),
        ("30001", TOPIX500, "10"),
        ("1000", STANDARD, "1"),
        ("3000", STANDARD, "1"),
        ("3001", STANDARD, "5"),
        ("5001", STANDARD, "10"),
        ("50000001", STANDARD, "100000"),
        ("50000001", TOPIX500, "10000"),
    ],
)
def test_tick_size_by_price_band(price, group, tick):
    assert get_tick_size(D(price), group) == D(tick)


@pytest.mark.parametrize(
    ("price", "group", "expected"),
    [
        ("1000.05", TOPIX500, "1000.5"),
        ("999.95", TOPIX500, "1000.0"),
        ("2999.7", TOPIX500, "3000"),
        ("3000.2", TOPIX500, "3001"),
        ("1000.5", TOPIX500, "1000.5"),
        ("999.5", STANDARD, "1000"),
        ("3000.2", STANDARD, "3005"),
        ("3005", STANDARD, "3005"),
    ],
)
def test_round_up_returns_smallest_valid_price_at_or_above(price, group, expected):
    assert round_up_to_tick(D(price), group) == D(expected)


@pytest.mark.parametrize(
    ("price", "group", "expected"),
    [
        ("1000.3", TOPIX500, "1000.0"),
        ("1149.9", TOPIX500, "1149.5"),
        ("999.99", TOPIX500, "999.9"),
        ("3499.5", TOPIX500, "3499"),
        ("1000.9", STANDARD, "1000"),
        ("3004", STANDARD, "3000"),
        ("3005", STANDARD, "3005"),
    ],
)
def test_round_down_returns_largest_valid_price_at_or_below(price, group, expected):
    assert round_down_to_tick(D(price), group) == D(expected)


def test_round_down_accepts_exact_fraction():
    assert round_down_to_tick(Fraction(200000, 199), TOPIX500) == D("1005.0")


@pytest.mark.parametrize("price", ["0", "-1"])
def test_non_positive_price_raises(price):
    with pytest.raises(ValueError):
        round_up_to_tick(D(price), STANDARD)


def test_minimum_price_per_group():
    assert get_minimum_price(TOPIX500) == D("0.1")
    assert get_minimum_price(STANDARD) == D("1")
