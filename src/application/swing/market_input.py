"""Validated point-in-time market input for the F2 signal."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import sqlite3

import pyarrow as pa

from src.application.jquants_canonical_input import (
    BusinessCalendarPort,
    JQuantsCanonicalInputUseCase,
)
from src.domain.jquants_consumer_contract import (
    ConsumerContractError,
    ConsumerRecord,
    business_days_from_calendar,
)
from src.domain.jquants_business_calendar import BusinessCalendarError
from src.domain.swing.models import DailyBar, ListedPeriod, MasterRow, ReasonCode, SignalInput, SignalMode
from src.infrastructure.market_data.jquants_canonical_store import SCHEMA_VERSION, JQuantsCanonicalError
from src.infrastructure.market_data.jquants_raw_store import JQuantsRawStoreError

DAILY_COLUMNS = (
    "Code", "Date", "O", "H", "L", "C", "Va", "AdjFactor",
    "AdjO", "AdjH", "AdjL", "AdjC",
)
MASTER_COLUMNS = ("Code", "Date", "ScaleCat", "Mkt", "ProdCat")
PRODUCTION_WINDOW = 120
FUTURE_BUSINESS_DAYS = 10


class SwingBusinessCalendar:
    def __init__(self, calendar: BusinessCalendarPort) -> None:
        self._calendar = calendar

    def business_days(self, start: date, end: date) -> frozenset[date]:
        return business_days_from_calendar(self._calendar.categories(start, end), start, end)


@dataclass(frozen=True)
class MarketInputResult:
    signal_input: SignalInput | None
    no_trade_reason: ReasonCode | None
    error_detail: str | None
    generations: tuple[ConsumerRecord, ...] = ()


def _decimal(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


class SwingMarketInput:
    def __init__(
        self, canonical: JQuantsCanonicalInputUseCase, calendar: BusinessCalendarPort,
    ) -> None:
        self._canonical = canonical
        self._calendar = calendar

    def load(
        self, *, signal_date: date, today: date, business_days: Sequence[date],
        future_business_days: Sequence[date], mode: SignalMode,
        listed_periods: Sequence[ListedPeriod] = (),
    ) -> MarketInputResult:
        days = tuple(business_days)
        future = tuple(future_business_days)
        if (
            not isinstance(mode, SignalMode)
            or not days or days[-1] != signal_date or signal_date > today
            or tuple(sorted(set(days))) != days
            or len(future) != FUTURE_BUSINESS_DAYS
            or tuple(sorted(set(future))) != future or future[0] <= signal_date
            or (mode is SignalMode.PRODUCTION and len(days) != PRODUCTION_WINDOW)
        ):
            return MarketInputResult(None, ReasonCode.DATA_NOT_READY, "invalid calendar window")
        if mode is SignalMode.RESEARCH:
            return MarketInputResult(
                None, ReasonCode.DATA_NOT_READY, "research adjustment basis is not verifiable",
            )
        try:
            actual = business_days_from_calendar(
                self._calendar.categories(days[0], future[-1]), days[0], future[-1]
            )
        except ConsumerContractError as error:
            return MarketInputResult(None, ReasonCode.DATA_NOT_READY, str(error))
        except (BusinessCalendarError, OSError):
            return MarketInputResult(None, ReasonCode.DATA_NOT_READY, "calendar read failed")
        if tuple(sorted(actual)) != days + future:
            return MarketInputResult(None, ReasonCode.DATA_NOT_READY, "calendar window mismatch")
        try:
            daily = self._canonical.load(
                dataset="daily", schema_version=SCHEMA_VERSION, columns=DAILY_COLUMNS,
                start=days[0], end=signal_date, today=today,
            )
        except ConsumerContractError as error:
            return MarketInputResult(None, ReasonCode.NO_TRADE_DATA_MISSING, str(error))
        except (BusinessCalendarError, JQuantsCanonicalError, JQuantsRawStoreError,
                sqlite3.Error, OSError, pa.ArrowException):
            return MarketInputResult(None, ReasonCode.NO_TRADE_DATA_MISSING, "daily read failed")
        try:
            master = self._canonical.load(
                dataset="master", schema_version=SCHEMA_VERSION, columns=MASTER_COLUMNS,
                start=signal_date, end=signal_date, today=today,
            )
        except ConsumerContractError as error:
            return MarketInputResult(None, ReasonCode.DATA_MASTER_MISSING, str(error))
        except (BusinessCalendarError, JQuantsCanonicalError, JQuantsRawStoreError,
                sqlite3.Error, OSError, pa.ArrowException):
            return MarketInputResult(None, ReasonCode.DATA_MASTER_MISSING, "master read failed")

        bars: dict[str, list[DailyBar]] = defaultdict(list)
        for table in daily.tables.values():
            for row in table.to_pylist():
                bars[row["Code"]].append(DailyBar(
                    code=row["Code"], date=row["Date"],
                    open=_decimal(row["O"]), high=_decimal(row["H"]),
                    low=_decimal(row["L"]), close=_decimal(row["C"]),
                    turnover_value=_decimal(row["Va"]), adj_factor=_decimal(row["AdjFactor"]),
                    adj_open=_decimal(row["AdjO"]), adj_high=_decimal(row["AdjH"]),
                    adj_low=_decimal(row["AdjL"]), adj_close=_decimal(row["AdjC"]),
                ))
        master_rows = tuple(
            MasterRow(
                code=row["Code"], date=row["Date"], scale_category=row["ScaleCat"],
                market_code=row["Mkt"], product_category=row["ProdCat"],
            )
            for table in master.tables.values() for row in table.to_pylist()
        )
        if not master_rows:
            return MarketInputResult(
                None, ReasonCode.DATA_MASTER_MISSING, "empty master snapshot",
                (daily.record, master.record),
            )
        signal = SignalInput(
            mode=mode, signal_date=signal_date, business_days=days,
            bars_by_code=dict(bars), master_rows=master_rows, listed_periods=listed_periods,
        )
        return MarketInputResult(signal, None, None, (daily.record, master.record))
