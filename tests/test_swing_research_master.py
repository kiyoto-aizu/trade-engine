import csv
import gzip
import hashlib
import sys
from datetime import date

import pytest

from src.domain.swing.models import MasterRow
from src.infrastructure.market_data import research_master_reader
from src.infrastructure.market_data.research_master_reader import ResearchMasterFile, ResearchMasterTimeline


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="snapshot pinning requires Windows")


def master_file(tmp_path, month, rows):
    path = tmp_path / f"equities_master_{month}.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Date", "Code", "ScaleCat", "Mkt", "ProdCat"))
        writer.writerows(rows)
    return ResearchMasterFile(path, hashlib.sha256(path.read_bytes()).hexdigest())


def test_timeline_uses_only_latest_prior_rows_and_verifies_all_sources(tmp_path):
    jan = master_file(tmp_path, "203001", [
        ("2030-01-03", "X0010", "TOPIX Small 1", "0111", "011"),
        ("2030-01-03", "X0020", "", "0111", "011"),
        ("2030-01-05", "X0010", "TOPIX Mid400", "0111", "011"),
    ])
    feb = master_file(tmp_path, "203002", [
        ("2030-02-01", "X0010", "TOPIX Core30", "0111", "011"),
    ])
    timeline = ResearchMasterTimeline((jan, feb))
    with pytest.raises(ValueError, match="not verified"):
        _ = timeline.evidence
    with timeline:
        assert timeline.as_of(date(2030, 1, 2)) == ()
        assert timeline.as_of(date(2030, 1, 3)) == (
            MasterRow("X0010", date(2030, 1, 3), "TOPIX Small 1", "0111", "011"),
            MasterRow("X0020", date(2030, 1, 3), None, "0111", "011"),
        )
        assert timeline.as_of(date(2030, 1, 6))[0].scale_category == "TOPIX Mid400"
        with pytest.raises(ValueError, match="ordered"):
            timeline.as_of(date(2030, 1, 4))
    assert timeline.evidence == ((jan.path.name, jan.sha256), (feb.path.name, feb.sha256))
    assert timeline.last_source_day == date(2030, 2, 1)


def test_timeline_rejects_missing_month_hash_and_unread_future_corruption(tmp_path):
    jan = master_file(tmp_path, "203001", [("2030-01-03", "X0010", "A", "B", "C")])
    mar = master_file(tmp_path, "203003", [("2030-03-03", "X0010", "A", "B", "C")])
    with pytest.raises(ValueError, match="consecutive"):
        ResearchMasterTimeline((jan, mar))
    with pytest.raises(ValueError, match="manifest"):
        with ResearchMasterTimeline((ResearchMasterFile(jan.path, "0" * 64),)):
            pass
    feb = master_file(tmp_path, "203002", [("2030-02-03", "X0010", "A", "B", "C")])
    changed = ResearchMasterFile(feb.path, "f" * 64)
    timeline = ResearchMasterTimeline((jan, changed))
    with pytest.raises(ValueError, match="manifest"):
        with timeline:
            assert len(timeline.as_of(date(2030, 1, 3))) == 1
    with pytest.raises(ValueError, match="not verified"):
        _ = timeline.evidence
    with pytest.raises(ValueError, match="cannot be reused"):
        with timeline:
            pass


@pytest.mark.parametrize("rows,match", [
    ([("2030-01-03", "X0010", "A", "B", "C"), ("2030-01-03", "X0010", "A", "B", "C")], "duplicate"),
    ([("2030-01-04", "X0010", "A", "B", "C"), ("2030-01-03", "X0020", "A", "B", "C")], "order"),
    ([("2030-02-03", "X0010", "A", "B", "C")], "date"),
    ([], "empty"),
])
def test_timeline_rejects_invalid_source_rows(tmp_path, rows, match):
    source = master_file(tmp_path, "203001", rows)
    with pytest.raises(ValueError, match=match):
        with ResearchMasterTimeline((source,)):
            pass


def test_timeline_rejects_changes_after_read(tmp_path, monkeypatch):
    source = master_file(tmp_path, "203001", [("2030-01-03", "X0010", "A", "B", "C")])
    hashes = iter((source.sha256, "f" * 64))
    monkeypatch.setattr(research_master_reader, "_sha256", lambda _: next(hashes))
    with pytest.raises(ValueError, match="changed while reading"):
        with ResearchMasterTimeline((source,)) as timeline:
            timeline.as_of(date(2030, 1, 3))


def test_timeline_rejects_incomplete_front_and_end_coverage(tmp_path):
    jan = master_file(tmp_path, "203001", [("2030-01-03", "X0010", "A", "B", "C")])
    with pytest.raises(ValueError, match="through"):
        ResearchMasterTimeline((jan,), through=date(2030, 6, 1))
    mar = master_file(tmp_path, "203003", [("2030-03-03", "X0010", "A", "B", "C")])
    with pytest.raises(ValueError, match="first signal"):
        ResearchMasterTimeline(
            (mar,), through=date(2030, 3, 1), starts_at=date(2030, 2, 1),
        )


def test_caught_source_failure_cannot_create_verified_evidence(tmp_path):
    source = master_file(tmp_path, "203001", [
        ("2030-01-03", "X0010", "A", "B", "C"),
        ("2030-01-03", "X0010", "A", "B", "C"),
    ])
    timeline = ResearchMasterTimeline((source,))
    with pytest.raises(ValueError, match="verification failed"):
        with timeline:
            with pytest.raises(ValueError, match="duplicate"):
                timeline.as_of(date(2030, 1, 3))
    with pytest.raises(ValueError, match="not verified"):
        _ = timeline.evidence
