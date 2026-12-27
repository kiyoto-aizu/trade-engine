from datetime import date, timedelta
from decimal import Decimal
import sqlite3

import pyarrow as pa
import pytest

from src.application.jquants_canonical_input import JQuantsCanonicalInputUseCase
from src.application.swing.market_input import (
    SwingBacktestCanonicalLoader,
    SwingBusinessCalendar,
    SwingMarketInput,
)
from src.domain.jquants_consumer_contract import ConsumerContractError, VERIFY_BROKEN, DayObservation
from src.domain.jquants_business_calendar import BusinessCalendarError
from src.domain.swing.models import F2_PARAMS_V1, ListedPeriod, MasterRow, ReasonCode, SignalMode
from src.domain.swing.universe import (
    is_in_production_universe, is_target_scale_category, select_production_universe,
)
from src.infrastructure.market_data.jquants_canonical_store import (
    JQuantsCanonicalError, canonical_schema,
)

START = date(2026, 1, 1)
DAYS = tuple(START + timedelta(days=n) for n in range(120))
FUTURE = tuple(DAYS[-1] + timedelta(days=n) for n in range(1, 11))


class Calendar:
    def __init__(self):
        self.missing = set()

    def categories(self, start, end):
        return {
            start + timedelta(days=n): 1
            for n in range((end - start).days + 1)
            if start + timedelta(days=n) not in self.missing
        }


class Reader:
    def __init__(self):
        self.missing = set()
        self.reads = []

    def column_names(self, dataset):
        return tuple(canonical_schema(dataset).names)

    def observe(self, dataset, target_date):
        day = date.fromisoformat(target_date)
        if (dataset, day) in self.missing:
            return DayObservation(day)
        return DayObservation(
            day, generation_id="generation", schema_version="1",
            transformer_version="3", raw_generation_id="raw",
        )

    def read_columns(self, dataset, target_date, generation_id, columns):
        day = date.fromisoformat(target_date)
        self.reads.append((dataset, day))
        if dataset == "daily":
            row = {
                "Code": "123A0", "Date": day, "O": 10.0, "H": 12.0, "L": 8.0,
                "C": 11.0, "Va": 100.0, "AdjFactor": 1.0,
                "AdjO": 10.0, "AdjH": 12.0, "AdjL": 8.0, "AdjC": 11.0,
            }
        else:
            row = {
                "Code": "123A0", "Date": day,
                "ScaleCat": "TOPIX Small 1" if day == DAYS[-1] else "TOPIX Small 2",
                "Mkt": "0111", "ProdCat": "011",
            }
        return pa.Table.from_pylist([row]).select(columns)


def test_swing_calendar_adapter_checks_complete_canonical_calendar():
    calendar = Calendar()
    adapter = SwingBusinessCalendar(calendar)
    assert adapter.business_days(DAYS[0], DAYS[2]) == frozenset(DAYS[:3])
    calendar.missing.add(DAYS[1])
    with pytest.raises(ConsumerContractError):
        adapter.business_days(DAYS[0], DAYS[2])


def build():
    reader, calendar = Reader(), Calendar()
    canonical = JQuantsCanonicalInputUseCase(reader, calendar)
    return SwingMarketInput(canonical, calendar), reader, calendar


def load(service, **changes):
    kwargs = dict(
        signal_date=DAYS[-1], today=DAYS[-1], business_days=DAYS,
        future_business_days=FUTURE, mode=SignalMode.PRODUCTION,
    )
    kwargs.update(changes)
    return service.load(**kwargs)


def test_production_reads_exact_snapshot_and_records_all_generations():
    service, reader, _ = build()
    result = load(service)
    assert result.no_trade_reason is None
    assert result.signal_input is not None
    assert result.signal_input.bars_by_code["123A0"][-1].close == Decimal("11.0")
    assert result.signal_input.master_rows[0].scale_category == "TOPIX Small 1"
    assert [day for dataset, day in reader.reads if dataset == "master"] == [DAYS[-1]]
    assert [len(record.generations) for record in result.generations] == [120, 1]


def test_missing_master_never_uses_an_older_or_future_snapshot():
    service, reader, _ = build()
    reader.missing.add(("master", DAYS[-1]))
    result = load(service)
    assert result.signal_input is None
    assert result.no_trade_reason is ReasonCode.DATA_MASTER_MISSING
    assert not [item for item in reader.reads if item[0] == "master"]


def test_invalid_master_publication_is_no_trade():
    service, reader, _ = build()
    original = reader.observe
    def broken(dataset, target_date):
        if dataset == "master":
            return DayObservation(date.fromisoformat(target_date), verify_error=VERIFY_BROKEN)
        return original(dataset, target_date)
    reader.observe = broken
    assert load(service).no_trade_reason is ReasonCode.DATA_MASTER_MISSING
    assert not [item for item in reader.reads if item[0] == "master"]


def test_missing_daily_or_calendar_is_no_trade():
    service, reader, calendar = build()
    reader.missing.add(("daily", DAYS[20]))
    result = load(service)
    assert result.signal_input is None
    assert result.no_trade_reason is ReasonCode.NO_TRADE_DATA_MISSING
    assert not [item for item in reader.reads if item[0] == "master"]
    calendar.missing.add(FUTURE[0])
    assert load(service).no_trade_reason is ReasonCode.DATA_NOT_READY


def test_corrupt_calendar_is_no_trade():
    service, _, calendar = build()
    def broken(start, end):
        raise BusinessCalendarError("private path")
    calendar.categories = broken
    result = load(service)
    assert result.no_trade_reason is ReasonCode.DATA_NOT_READY
    assert result.error_detail == "calendar read failed"


@pytest.mark.parametrize(("dataset", "reason"), [
    ("daily", ReasonCode.NO_TRADE_DATA_MISSING),
    ("master", ReasonCode.DATA_MASTER_MISSING),
])
def test_changed_generation_is_no_trade(dataset, reason):
    service, reader, _ = build()
    original = reader.read_columns
    def broken(actual, target_date, generation_id, columns):
        if actual == dataset:
            raise JQuantsCanonicalError("private path")
        return original(actual, target_date, generation_id, columns)
    reader.read_columns = broken
    result = load(service)
    assert result.signal_input is None
    assert result.no_trade_reason is reason
    assert "private" not in result.error_detail


@pytest.mark.parametrize(("dataset", "reason"), [
    ("daily", ReasonCode.NO_TRADE_DATA_MISSING),
    ("master", ReasonCode.DATA_MASTER_MISSING),
])
def test_ledger_error_is_no_trade(dataset, reason):
    service, reader, _ = build()
    original = reader.observe
    def broken(actual, target_date):
        if actual == dataset:
            raise sqlite3.OperationalError("private path")
        return original(actual, target_date)
    reader.observe = broken
    result = load(service)
    assert result.signal_input is None
    assert result.no_trade_reason is reason
    assert "private" not in result.error_detail


def test_window_must_be_contiguous_and_complete():
    service, _, _ = build()
    assert load(service, business_days=DAYS[1:]).no_trade_reason is ReasonCode.DATA_NOT_READY
    assert load(service, future_business_days=FUTURE[1:]).no_trade_reason is ReasonCode.DATA_NOT_READY
    assert load(service, signal_date=DAYS[-2]).no_trade_reason is ReasonCode.DATA_NOT_READY


def test_backtest_canonical_period_records_generations_but_never_accepts_real_data():
    service, reader, _ = build()
    loader = SwingBacktestCanonicalLoader(service)
    result = loader.load_period(
        signal_dates=(DAYS[-1],),
        today=DAYS[-1],
        business_days=DAYS,
        future_business_days=FUTURE,
    )
    assert result.accepted_for_real_data is False
    assert result.complete is True
    assert len(result.inputs) == 1
    assert result.inputs[0].signal_input is not None
    assert {record.dataset for record in result.generations} == {"daily", "master"}


def test_backtest_canonical_period_supports_consecutive_signals_with_future_window():
    service, _, _ = build()
    loader = SwingBacktestCanonicalLoader(service)
    consecutive_business_days = DAYS + FUTURE[:1]
    extra_future = FUTURE + (FUTURE[-1] + timedelta(days=1),)
    result = loader.load_period(
        signal_dates=(consecutive_business_days[-2], consecutive_business_days[-1]),
        today=consecutive_business_days[-1],
        business_days=consecutive_business_days,
        future_business_days=extra_future,
    )
    assert result.complete is True
    assert len(result.inputs) == 2
    assert result.accepted_for_real_data is False


def test_backtest_canonical_period_fails_closed_on_missing_window_or_data():
    service, reader, _ = build()
    loader = SwingBacktestCanonicalLoader(service)
    too_early = loader.load_period(
        signal_dates=(DAYS[118],),
        today=DAYS[-1],
        business_days=DAYS,
        future_business_days=FUTURE,
    )
    assert too_early.accepted_for_real_data is False
    assert too_early.complete is False
    assert too_early.inputs == ()

    reader.missing.add(("daily", DAYS[20]))
    missing = loader.load_period(
        signal_dates=(DAYS[-1],),
        today=DAYS[-1],
        business_days=DAYS,
        future_business_days=FUTURE,
    )
    assert missing.accepted_for_real_data is False
    assert missing.complete is False
    assert missing.inputs
    assert missing.inputs[0].no_trade_reason is not None
    assert missing.inputs[0].error_detail is not None


def test_research_refuses_unverified_adjustment_basis():
    service, reader, _ = build()
    signal_day = DAYS[9]
    result = load(
        service, signal_date=signal_day, business_days=DAYS[:10],
        future_business_days=DAYS[10:20], mode=SignalMode.RESEARCH,
        listed_periods=(ListedPeriod("123A", DAYS[0], None),),
    )
    assert result.signal_input is None
    assert result.no_trade_reason is ReasonCode.DATA_NOT_READY
    assert not reader.reads


def test_official_market_product_and_scale_codes():
    for market in ("0111", "0112", "0113"):
        assert is_in_production_universe(MasterRow("123A0", DAYS[-1], "-", market, "011"))
    assert not is_in_production_universe(MasterRow("123A0", DAYS[-1], "-", "0101", "011"))
    assert not is_in_production_universe(MasterRow("123A0", DAYS[-1], "-", "0111", "014"))
    for scale in ("TOPIX Core30", "TOPIX Large70", "TOPIX Mid400", "TOPIX Small 1"):
        assert is_target_scale_category(scale, F2_PARAMS_V1)
    for scale in ("TOPIX Small 2", "-", "TOPIX Small1"):
        assert not is_target_scale_category(scale, F2_PARAMS_V1)


def test_current_master_controls_listing_and_scale():
    service, reader, _ = build()
    original = reader.read_columns

    def changed_snapshot(dataset, target_date, generation_id, columns):
        table = original(dataset, target_date, generation_id, columns)
        if dataset != "master":
            rows = table.to_pylist()
            rows.append({**rows[0], "Code": "777A0"})
            return pa.Table.from_pylist(rows).select(columns)
        rows = table.to_pylist()
        rows[0]["ScaleCat"] = "TOPIX Small 2"
        rows.append({
            "Code": "555A0", "Date": DAYS[-1], "ScaleCat": "TOPIX Core30",
            "Mkt": "0111", "ProdCat": "014",
        })
        return pa.Table.from_pylist(rows).select(columns)

    reader.read_columns = changed_snapshot
    result = load(service)
    assert result.signal_input is not None
    snapshot = {row.code: row for row in result.signal_input.master_rows}
    assert "777A0" in result.signal_input.bars_by_code and "777A0" not in snapshot
    assert select_production_universe(snapshot) == {"123A0"}
    assert not is_target_scale_category(snapshot["123A0"].scale_category, F2_PARAMS_V1)
