import hashlib
import sys
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from src.domain.swing.models import DailyBar, ListedPeriod
from src.infrastructure.market_data import research_history_reader
from src.infrastructure.market_data.research_history_reader import (
    read_research_daily_evidence, read_research_daily_snapshot, read_research_universe, validate_research_history,
)


DAY1 = date(2030, 1, 7)
DAY2 = date(2030, 1, 8)
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="snapshot pinning requires Windows")


def create_snapshot(path):
    connection = duckdb.connect(str(path))
    connection.execute("CREATE TABLE market_state (date DATE)")
    connection.executemany("INSERT INTO market_state VALUES (?)", [(DAY1,), (DAY2,)])
    connection.execute(
        "CREATE TABLE bars_daily (date DATE, code VARCHAR, o DOUBLE, h DOUBLE, l DOUBLE, "
        "c DOUBLE, va DOUBLE, adj_factor DOUBLE, adj_o DOUBLE, adj_h DOUBLE, adj_l DOUBLE, adj_c DOUBLE)"
    )
    connection.executemany(
        "INSERT INTO bars_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (DAY1, "X0010", 100, 100, 100, 100, 1000, 1, 100, 100, 100, 100),
            (DAY1, "X0020", 120, 120, 120, 120, 2000, 1, 120, 120, 120, 120),
            (DAY2, "X0010", 100, 100, 100, 100, 1000, 1, 100, 100, 100, 100),
        ],
    )
    connection.close()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bar(code, day, value, turnover):
    price = Decimal(value + ".0")
    return DailyBar(
        code, day, price, price, price, price, Decimal(turnover + ".0"),
        Decimal("1.0"), price, price, price, price,
    )


def test_snapshot_proves_absence_without_filling_and_detects_partial_read(tmp_path):
    path = tmp_path / "research.duckdb"
    digest = create_snapshot(path)
    snapshot = read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))
    evidence = snapshot.evidence
    first = bar("X0010", DAY1, "100", "1000")
    second = bar("X0020", DAY1, "120", "2000")
    last = bar("X0010", DAY2, "100", "1000")
    validate_research_history(evidence, (DAY1, DAY2), {DAY1: (first, second), DAY2: (last,)})
    equivalent = replace(first, open=Decimal("100"), adj_close=Decimal("100.00"))
    validate_research_history(evidence, (DAY1, DAY2), {DAY1: (equivalent, second), DAY2: (last,)})
    assert evidence.source_sha256 == digest
    assert [day.row_count for day in evidence.days] == [2, 1]
    assert snapshot.bars_through(DAY1) == {"X0010": (first,), "X0020": (second,)}
    assert snapshot.bars_through(DAY2) == {"X0010": (first, last), "X0020": (second,)}
    with pytest.raises(ValueError, match="signal date"):
        snapshot.bars_through(date(2030, 1, 9))
    with pytest.raises(ValueError, match="does not match"):
        validate_research_history(evidence, (DAY1, DAY2), {DAY1: (first,), DAY2: (last,)})
    with pytest.raises(ValueError, match="does not match"):
        validate_research_history(evidence, (DAY1, DAY2), {DAY1: (first, second), DAY2: ()})
    with pytest.raises(ValueError, match="invalid research history row"):
        validate_research_history(evidence, (DAY1,), {DAY1: (first, first)})
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_snapshot_rejects_wrong_hash_missing_day_or_live_wal(tmp_path):
    path = tmp_path / "research.duckdb"
    digest = create_snapshot(path)
    with pytest.raises(ValueError, match="pinned database"):
        read_research_daily_snapshot(path, expected_sha256="0" * 64, business_days=(DAY1, DAY2))
    with pytest.raises(ValueError, match="calendar is incomplete"):
        read_research_daily_snapshot(
            path, expected_sha256=digest, business_days=(DAY1, date(2030, 1, 9)),
        )
    with pytest.raises(ValueError, match="does not start"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY2,))
    path.with_name(path.name + ".wal").write_bytes(b"unfinished")
    with pytest.raises(ValueError, match="pinned database"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_evidence_only_matches_snapshot_and_rejects_partial_or_unpinned_input(tmp_path):
    path = tmp_path / "research.duckdb"
    digest = create_snapshot(path)
    snapshot = read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))
    evidence = read_research_daily_evidence(path, expected_sha256=digest, business_days=(DAY1, DAY2))
    assert evidence == snapshot.evidence
    with pytest.raises(ValueError, match="does not match"):
        validate_research_history(evidence, (DAY1,), {DAY1: snapshot.bars_by_day[0][:-1]})
    with pytest.raises(ValueError, match="pinned database"):
        read_research_daily_evidence(path, expected_sha256="0" * 64, business_days=(DAY1, DAY2))
    path.with_name(path.name + ".wal").write_bytes(b"unfinished")
    with pytest.raises(ValueError, match="pinned database"):
        read_research_daily_evidence(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_evidence_rejects_extra_day_between_read_batches(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    days = tuple(DAY1 + timedelta(days=index) for index in (*range(10), 11))
    connection = duckdb.connect(str(path))
    for day in days[2:]:
        connection.execute("INSERT INTO market_state SELECT ?", [day])
        connection.execute(
            "INSERT INTO bars_daily SELECT ?, code, o, h, l, c, va, adj_factor, adj_o, adj_h, adj_l, adj_c "
            "FROM bars_daily WHERE date = ?",
            [day, DAY2],
        )
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = read_research_daily_snapshot(path, expected_sha256=digest, business_days=days)
    assert read_research_daily_evidence(path, expected_sha256=digest, business_days=days) == snapshot.evidence
    connection = duckdb.connect(str(path))
    connection.execute(
        "INSERT INTO bars_daily SELECT ?, code, o, h, l, c, va, adj_factor, adj_o, adj_h, adj_l, adj_c "
        "FROM bars_daily WHERE date = ?",
        [DAY1 + timedelta(days=10), DAY2],
    )
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="daily data is incomplete"):
        read_research_daily_evidence(path, expected_sha256=digest, business_days=days)


def test_snapshot_rejects_duplicate_rows_and_missing_schema(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("INSERT INTO bars_daily SELECT * FROM bars_daily LIMIT 1")
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="invalid research history row"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))
    connection = duckdb.connect(str(path))
    connection.execute("DROP TABLE bars_daily")
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="requires base tables"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_snapshot_rejects_empty_day_and_change_during_read(tmp_path, monkeypatch):
    path = tmp_path / "research.duckdb"
    digest = create_snapshot(path)
    original_hash = research_history_reader._sha256
    hashes = iter((digest, "f" * 64))
    monkeypatch.setattr(research_history_reader, "_sha256", lambda _: next(hashes))
    with pytest.raises(ValueError, match="changed while reading"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))
    monkeypatch.setattr(research_history_reader, "_sha256", original_hash)
    connection = duckdb.connect(str(path))
    connection.execute("DELETE FROM bars_daily WHERE date = ?", [DAY2])
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="daily data is incomplete"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_snapshot_rejects_views_even_when_their_queries_are_valid(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("DROP TABLE bars_daily")
    connection.execute("CREATE VIEW bars_daily AS SELECT random() AS o")
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="requires base tables"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_snapshot_rejects_volatile_generated_columns(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("DROP TABLE bars_daily")
    connection.execute(
        "CREATE TABLE bars_daily (date DATE, code VARCHAR, o DOUBLE GENERATED ALWAYS AS "
        "(random()) VIRTUAL, h DOUBLE, l DOUBLE, c DOUBLE, va DOUBLE, adj_factor DOUBLE, "
        "adj_o DOUBLE, adj_h DOUBLE, adj_l DOUBLE, adj_c DOUBLE)"
    )
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="requires stored columns"):
        read_research_daily_snapshot(path, expected_sha256=digest, business_days=(DAY1, DAY2))


def test_snapshot_pin_denies_writing_and_renaming(tmp_path):
    path = tmp_path / "research.duckdb"
    digest = create_snapshot(path)
    with path.open("r+b"):
        with pytest.raises(OSError):
            with research_history_reader._pin_readonly(path):
                pytest.fail("pin acquired while a writer was open")
    with research_history_reader._pin_readonly(path):
        with pytest.raises(OSError):
            path.open("r+b")
        with pytest.raises(OSError):
            path.rename(tmp_path / "renamed.duckdb")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_universe_reader_preserves_periods_and_reports_unmatchable_symbols(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("CREATE TABLE universe_master (symbol VARCHAR, listed_from DATE, listed_to DATE)")
    connection.executemany("INSERT INTO universe_master VALUES (?, ?, ?)", [
        ("X001", DAY1, None), ("X002", DAY1, DAY2), ("X0030", DAY1, None),
    ])
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = read_research_universe(path, expected_sha256=digest)
    assert snapshot.source_sha256 == digest
    assert snapshot.periods == (ListedPeriod("X001", DAY1, None), ListedPeriod("X002", DAY1, DAY2))
    assert snapshot.unmatchable_symbol_count == 1
    with pytest.raises(ValueError, match="pinned database"):
        read_research_universe(path, expected_sha256="0" * 64)


@pytest.mark.parametrize("invalid", [
    ("X001", DAY1, None), ("X003", None, None), ("X003", DAY2, DAY1),
])
def test_universe_reader_rejects_duplicate_or_invalid_rows(tmp_path, invalid):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("CREATE TABLE universe_master (symbol VARCHAR, listed_from DATE, listed_to DATE)")
    connection.executemany("INSERT INTO universe_master VALUES (?, ?, ?)", [
        ("X001", DAY1, None), invalid,
    ])
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="invalid research universe row"):
        read_research_universe(path, expected_sha256=digest)


def test_universe_reader_rejects_views(tmp_path):
    path = tmp_path / "research.duckdb"
    create_snapshot(path)
    connection = duckdb.connect(str(path))
    connection.execute("CREATE VIEW universe_master AS SELECT 'X001' AS symbol")
    connection.close()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="requires base tables"):
        read_research_universe(path, expected_sha256=digest)
