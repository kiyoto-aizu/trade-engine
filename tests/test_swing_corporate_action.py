from decimal import Decimal
from fractions import Fraction

import pytest

from src.domain.swing.corporate_action import FractionSettlementUnavailable, adjust_position
from src.domain.swing.tick_size import TickGroup


def adjustment(**overrides):
    inputs = dict(quantity=101, price_factor=Decimal("2"), entry_price=Decimal("100"),
                  target_price=Decimal("103"), tick_group=TickGroup.STANDARD, close_price=Decimal("201"))
    inputs.update(overrides)
    return adjust_position(**inputs)


def test_reverse_split_fraction_is_settled_using_close_and_floored_to_yen():
    result = adjustment()
    assert result.quantity == 50
    assert result.fractional_quantity == Fraction(1, 2)
    assert result.fractional_cash == Decimal("100")
    assert result.entry_price == Decimal("200")
    assert result.target_price == Decimal("206")


def test_fraction_requires_close_but_integer_split_does_not():
    with pytest.raises(FractionSettlementUnavailable):
        adjustment(close_price=None)
    result = adjustment(quantity=100, close_price=None)
    assert result.quantity == 50
    assert result.fractional_cash == 0
    split = adjustment(quantity=100, price_factor=Decimal("0.5"), close_price=None)
    assert split.quantity == 200
    assert split.entry_price == Decimal("50")
    assert split.target_price == Decimal("52")


def test_invalid_factor_is_not_silently_substituted():
    with pytest.raises(ValueError):
        adjustment(price_factor=Decimal("0"))


def test_rounded_factor_uses_nearby_ratio_for_quantity_and_target():
    result = adjustment(
        quantity=100, price_factor=Decimal("0.09090909090909091"),
        entry_price=Decimal("110"), target_price=Decimal("110"), close_price=Decimal("9"),
    )
    assert result.factor_used == Fraction(1, 11)
    assert result.is_approximation
    assert result.quantity == 1100
    assert result.target_price == Decimal("10")
    assert result.fractional_cash == 0


def test_unmatched_factor_uses_supplied_decimal_and_near_one_is_not_erased():
    exact = adjustment(price_factor=Decimal("0.1234567"))
    assert exact.factor_used == Fraction(Decimal("0.1234567"))
    assert not exact.is_approximation
    near_one = adjustment(price_factor=Decimal("1.000000001"))
    assert near_one.factor_used == Fraction(Decimal("1.000000001"))
