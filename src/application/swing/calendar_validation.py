"""営業日の列を正規カレンダーの区分と照合する。"""

from collections.abc import Sequence
from datetime import date

from src.application.jquants_canonical_input import BusinessCalendarPort
from src.domain.jquants_consumer_contract import business_days_from_calendar


def validate_business_days(days: Sequence[date], calendar: BusinessCalendarPort) -> None:
    if not days or tuple(days) != tuple(sorted(set(days))):
        raise ValueError("invalid paper business days")
    actual = business_days_from_calendar(calendar.categories(days[0], days[-1]), days[0], days[-1])
    if tuple(sorted(actual)) != tuple(days):
        raise ValueError("paper business calendar mismatch")
