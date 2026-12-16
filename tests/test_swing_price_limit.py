from decimal import Decimal

import pytest

from src.domain.swing.price_limit import calculate_limit_width, calculate_lower_limit, calculate_upper_limit
from src.domain.swing.tick_size import TickGroup

D = Decimal
TOPIX500 = TickGroup.TOPIX500
STANDARD = TickGroup.STANDARD


@pytest.mark.parametrize(
    ("base", "width"),
    [
        ("99.9", "30"),
        ("100", "50"),
        ("999.9", "150"),
        ("1000", "300"),
        ("1999", "400"),
        ("2000", "500"),
        ("49999990", "7000000"),
        ("50000000", "10000000"),
    ],
)
def test_limit_width_by_base_price(base, width):
    assert calculate_limit_width(D(base)) == D(width)


def test_limit_width_rejects_non_positive_base():
    with pytest.raises(ValueError):
        calculate_limit_width(D("0"))


def test_limits_on_tick_grid_are_base_plus_minus_width():
    assert calculate_upper_limit(D("500"), STANDARD) == D("600")
    assert calculate_lower_limit(D("500"), STANDARD) == D("400")
    assert calculate_upper_limit(D("1000.5"), TOPIX500) == D("1300.5")
    assert calculate_lower_limit(D("1000.5"), TOPIX500) == D("700.5")


@pytest.mark.parametrize(
    ("base", "group", "expected"),
    [
        ("999.9", TOPIX500, "1149.5"),
        ("2999.5", TOPIX500, "3499"),
        ("2999", STANDARD, "3495"),
    ],
)
def test_upper_limit_off_tick_is_rounded_down(base, group, expected):
    assert calculate_upper_limit(D(base), group) == D(expected)


def test_lower_limit_off_tick_is_rounded_up():
    assert calculate_lower_limit(D("1300.3"), TOPIX500) == D("1000.5")


@pytest.mark.parametrize(("group", "minimum"), [(STANDARD, "1"), (TOPIX500, "0.1")])
def test_lower_limit_does_not_go_below_minimum_price(group, minimum):
    assert calculate_lower_limit(D("20"), group) == D(minimum)
