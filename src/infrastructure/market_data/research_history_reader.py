"""Read-only, content-bound evidence from a frozen research DuckDB snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any, BinaryIO

import duckdb

from src.domain.swing.models import DailyBar, ListedPeriod


_READ_DAY_BATCH_SIZE = 10


@dataclass(frozen=True)
class ResearchDayEvidence:
    day: date
    row_count: int
    content_sha256: str


@dataclass(frozen=True)
class ResearchHistoryEvidence:
    source_sha256: str
    days: tuple[ResearchDayEvidence, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", self.source_sha256) is None
            or not self.days
            or any(
                not isinstance(item, ResearchDayEvidence)
                or type(item.day) is not date or type(item.row_count) is not int or item.row_count <= 0
                or not isinstance(item.content_sha256, str)
                or re.fullmatch(r"[a-f0-9]{64}", item.content_sha256) is None
                for item in self.days
            )
            or tuple(item.day for item in self.days) != tuple(sorted({item.day for item in self.days}))
        ):
            raise ValueError("invalid research history evidence")


@dataclass(frozen=True)
class ResearchUniverseSnapshot:
    source_sha256: str
    periods: tuple[ListedPeriod, ...]
    unmatchable_symbol_count: int


def research_day_evidence(day: date, bars: Sequence[DailyBar]) -> ResearchDayEvidence:
    """Fingerprint the complete observed day, including null values, without filling rows."""
    if type(day) is not date:
        raise ValueError("invalid research history day")

    def decimal_key(value: Decimal | None) -> tuple[int, str, int] | None:
        if value is None:
            return None
        if value.is_zero():
            return (0, "0", 0)
        parts = value.as_tuple()
        digits = list(parts.digits)
        exponent = parts.exponent
        if not isinstance(exponent, int):
            raise ValueError("invalid research history value")
        while digits[-1] == 0:
            digits.pop()
            exponent += 1
        return (parts.sign, "".join(str(digit) for digit in digits), exponent)

    rows = []
    seen: set[str] = set()
    for bar in bars:
        if (
            not isinstance(bar, DailyBar) or not isinstance(bar.code, str) or not bar.code
            or bar.code in seen or bar.date != day
        ):
            raise ValueError("invalid research history row")
        seen.add(bar.code)
        values = (
            bar.open, bar.high, bar.low, bar.close, bar.turnover_value, bar.adj_factor,
            bar.adj_open, bar.adj_high, bar.adj_low, bar.adj_close,
        )
        if any(value is not None and (
            not isinstance(value, Decimal) or not value.is_finite()
        ) for value in values):
            raise ValueError("invalid research history value")
        rows.append((bar.code, *(decimal_key(value) for value in values)))
    rows.sort(key=lambda row: row[0])
    encoded = json.dumps(rows, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return ResearchDayEvidence(day, len(rows), hashlib.sha256(encoded).hexdigest())


def validate_research_history(
    evidence: ResearchHistoryEvidence, days: Sequence[date],
    bars_by_day: Mapping[date, Sequence[DailyBar]],
) -> None:
    """Require every requested day's exact snapshot, not merely a caller-supplied absence list."""
    references = {item.day: item for item in evidence.days}
    for day in days:
        reference = references.get(day)
        if reference is None or research_day_evidence(day, bars_by_day.get(day, ())) != reference:
            raise ValueError("research signal history does not match the source snapshot")


@dataclass(frozen=True)
class ResearchDailySnapshot:
    evidence: ResearchHistoryEvidence
    bars_by_day: tuple[tuple[DailyBar, ...], ...]

    def bars_through(self, signal_date: date) -> dict[str, tuple[DailyBar, ...]]:
        if signal_date not in {item.day for item in self.evidence.days}:
            raise ValueError("research snapshot does not contain the signal date")
        series: dict[str, list[DailyBar]] = {}
        for item, bars in zip(self.evidence.days, self.bars_by_day, strict=True):
            if item.day > signal_date:
                break
            for bar in bars:
                series.setdefault(bar.code, []).append(bar)
        return {code: tuple(bars) for code, bars in series.items()}


@contextmanager
def _pin_readonly(path: Path) -> Iterator[BinaryIO]:
    if sys.platform != "win32":
        raise ValueError("research snapshot requires Windows read-only file sharing")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = create(str(path), 0x80000000, 0x00000001, None, 3, 0x00000080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "cannot pin research snapshot for reading")
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        close(handle)
        raise
    with os.fdopen(descriptor, "rb") as source:
        yield source


def _sha256(source: BinaryIO) -> str:
    digest = hashlib.sha256()
    source.seek(0)
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _verified_database(path: Path, expected_sha256: str) -> Iterator[duckdb.DuckDBPyConnection]:
    if (
        not isinstance(path, Path) or not isinstance(expected_sha256, str)
        or re.fullmatch(r"[a-f0-9]{64}", expected_sha256) is None
    ):
        raise ValueError("invalid research snapshot request")
    if not path.is_file():
        raise ValueError("research snapshot is missing")
    path = path.resolve(strict=True)
    wal = Path(str(path) + ".wal")
    with _pin_readonly(path) as source:
        if wal.exists() or _sha256(source) != expected_sha256:
            raise ValueError("research snapshot is not the pinned database")
        if not os.path.samestat(os.fstat(source.fileno()), path.stat()):
            raise ValueError("research snapshot identity changed")
        try:
            connection = duckdb.connect(
                str(path), read_only=True, config={"enable_external_access": "false", "temp_directory": ""},
            )
            try:
                connection.execute("BEGIN TRANSACTION")
                yield connection
            finally:
                connection.close()
        except duckdb.Error as error:
            raise ValueError("research snapshot read failed") from error
        if (
            wal.exists() or not os.path.samestat(os.fstat(source.fileno()), path.stat())
            or _sha256(source) != expected_sha256
        ):
            raise ValueError("research snapshot changed while reading")


def _require_stored_columns(
    connection: duckdb.DuckDBPyConnection, required: Mapping[tuple[str, str], str],
) -> None:
    tables = connection.execute(
        "SELECT table_name, table_type FROM information_schema.tables "
        "WHERE table_catalog = current_database() AND table_schema = 'main'"
    ).fetchall()
    wanted_tables = {table for table, _ in required}
    if {(name, kind) for name, kind in tables if name in wanted_tables} != {
        (name, "BASE TABLE") for name in wanted_tables
    }:
        raise ValueError("research snapshot requires base tables")
    columns = connection.execute(
        "SELECT table_name, column_name, data_type, column_default, is_generated "
        "FROM information_schema.columns WHERE table_catalog = current_database() AND table_schema = 'main'"
    ).fetchall()
    observed = {
        (table, name): data_type for table, name, data_type, default, generated in columns
        if (table, name) in required and default is None and generated in (None, "NEVER")
    }
    if observed != required:
        raise ValueError("research snapshot requires stored columns")


def read_research_universe(path: Path, *, expected_sha256: str) -> ResearchUniverseSnapshot:
    """Read the exact frozen universe used by the research DB's four-character join."""
    with _verified_database(path, expected_sha256) as connection:
        _require_stored_columns(connection, {
            ("universe_master", "symbol"): "VARCHAR",
            ("universe_master", "listed_from"): "DATE",
            ("universe_master", "listed_to"): "DATE",
        })
        rows = connection.execute(
            "SELECT symbol, listed_from, listed_to FROM main.universe_master ORDER BY symbol"
        ).fetchall()
        seen: set[str] = set()
        periods = []
        unmatchable = 0
        for symbol, listed_from, listed_to in rows:
            if (
                not isinstance(symbol, str) or not symbol or symbol in seen
                or type(listed_from) is not date or (listed_to is not None and type(listed_to) is not date)
                or (listed_to is not None and listed_to < listed_from)
            ):
                raise ValueError("invalid research universe row")
            seen.add(symbol)
            if len(symbol) != 4:
                unmatchable += 1
            else:
                periods.append(ListedPeriod(symbol, listed_from, listed_to))
        if not periods:
            raise ValueError("research universe is empty")
    return ResearchUniverseSnapshot(expected_sha256, tuple(periods), unmatchable)


def read_research_daily_snapshot(
    path: Path, *, expected_sha256: str, business_days: Sequence[date],
) -> ResearchDailySnapshot:
    """Verify and read a pinned DB for each requested trading day; never alter it."""
    evidence, bars = _read_research_daily(
        path, expected_sha256=expected_sha256, business_days=business_days, retain_bars=True, on_day=None,
    )
    return ResearchDailySnapshot(evidence, bars)


def read_research_daily_evidence(
    path: Path, *, expected_sha256: str, business_days: Sequence[date],
    on_day: Callable[[date, tuple[DailyBar, ...]], None] | None = None,
) -> ResearchHistoryEvidence:
    """Verify without retaining bars; on_day output is unverified until this function returns."""
    evidence, _ = _read_research_daily(
        path, expected_sha256=expected_sha256, business_days=business_days, retain_bars=False, on_day=on_day,
    )
    return evidence


def _read_research_daily(
    path: Path, *, expected_sha256: str, business_days: Sequence[date], retain_bars: bool,
    on_day: Callable[[date, tuple[DailyBar, ...]], None] | None,
) -> tuple[ResearchHistoryEvidence, tuple[tuple[DailyBar, ...], ...]]:
    days = tuple(business_days)
    if (
        not days or any(type(day) is not date for day in days)
        or days != tuple(sorted(set(days)))
    ):
        raise ValueError("invalid research snapshot request")
    with _verified_database(path, expected_sha256) as connection:
        _require_stored_columns(connection, {
            ("market_state", "date"): "DATE",
            ("bars_daily", "date"): "DATE",
            ("bars_daily", "code"): "VARCHAR",
            **{("bars_daily", name): "DOUBLE" for name in (
                "o", "h", "l", "c", "va", "adj_factor", "adj_o", "adj_h", "adj_l", "adj_c",
            )},
        })
        first_day = connection.execute("SELECT MIN(date) FROM main.market_state").fetchone()[0]
        if first_day != days[0]:
            raise ValueError("research snapshot history does not start at its first day")
        observed_days = tuple(row[0] for row in connection.execute(
            "SELECT date FROM main.market_state WHERE date BETWEEN ? AND ? ORDER BY date",
            [days[0], days[-1]],
        ).fetchall())
        if observed_days != days:
            raise ValueError("research snapshot calendar is incomplete")
        evidence = []
        daily_bars = []
        for start in range(0, len(days), _READ_DAY_BATCH_SIZE):
            lower = days[0] if start == 0 else days[start - 1]
            upper = days[min(start + _READ_DAY_BATCH_SIZE, len(days)) - 1]
            lower_operator = ">=" if start == 0 else ">"
            cursor = connection.execute(
                "SELECT date, code, o, h, l, c, va, adj_factor, adj_o, adj_h, adj_l, adj_c "
                f"FROM main.bars_daily WHERE date {lower_operator} ? AND date <= ? ORDER BY date, code",
                [lower, upper],
            )

            def rows() -> Iterator[tuple[Any, ...]]:
                while batch := cursor.fetchmany(8192):
                    yield from batch

            for day, group in groupby(rows(), key=lambda row: row[0]):
                if len(evidence) >= len(days) or day != days[len(evidence)]:
                    raise ValueError("research snapshot daily data is incomplete")
                bars = tuple(
                    DailyBar(row[1], day, *(None if value is None else Decimal(str(value)) for value in row[2:]))
                    for row in group
                )
                evidence.append(research_day_evidence(day, bars))
                if on_day is not None:
                    on_day(day, bars)
                if retain_bars:
                    daily_bars.append(bars)
        if tuple(item.day for item in evidence) != days:
            raise ValueError("research snapshot daily data is incomplete")
    return ResearchHistoryEvidence(expected_sha256, tuple(evidence)), tuple(daily_bars)
