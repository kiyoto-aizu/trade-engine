"""営業日の列を正規カレンダーの区分と照合する。"""

from collections.abc import Sequence
from datetime import date
from typing import Protocol


class BusinessCalendarPort(Protocol):
    def business_days(self, start: date, end: date) -> frozenset[date]: ...


def validate_business_days(days: Sequence[date], calendar: BusinessCalendarPort) -> None:
    if not days or tuple(days) != tuple(sorted(set(days))):
        raise ValueError("invalid paper business days")
    actual = calendar.business_days(days[0], days[-1])
    if tuple(sorted(actual)) != tuple(days):
        raise ValueError("paper business calendar mismatch")
