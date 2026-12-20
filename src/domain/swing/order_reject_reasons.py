"""発注拒否の分類。未確認のコードを数量不足とはみなさない。"""

from enum import StrEnum


class RejectCategory(StrEnum):
    INSUFFICIENT_QUANTITY = "INSUFFICIENT_QUANTITY"
    OTHER = "OTHER"


# 数量不足のコードは本番化前に証券会社へ確認する（詳細設計20 10.2節）。
_INSUFFICIENT_QUANTITY_CODES: frozenset[int] = frozenset()


def classify_rejection(code: int) -> RejectCategory:
    if code in _INSUFFICIENT_QUANTITY_CODES:
        return RejectCategory.INSUFFICIENT_QUANTITY
    return RejectCategory.OTHER
