"""Pinned, sequential point-in-time reads of research monthly master files."""

from __future__ import annotations

import csv
import gzip
import io
import os
import re
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import TracebackType

from src.domain.swing.models import MasterRow
from src.infrastructure.market_data.research_history_reader import _pin_readonly, _sha256


@dataclass(frozen=True)
class ResearchMasterFile:
    path: Path
    sha256: str


class ResearchMasterTimeline:
    """Consume only as-of rows; results are provisional until the context exits successfully."""

    def __init__(
        self, sources: Sequence[ResearchMasterFile], *,
        through: date | None = None, starts_at: date | None = None,
    ) -> None:
        self._sources = tuple(sources)
        if not self._sources:
            raise ValueError("research master manifest is empty")
        if through is not None and type(through) is not date:
            raise ValueError("invalid research master date range")
        if starts_at is not None and type(starts_at) is not date:
            raise ValueError("invalid research master date range")
        self._through = through
        self._starts_at = starts_at
        months = []
        paths = set()
        for item in self._sources:
            if (
                not isinstance(item, ResearchMasterFile) or not isinstance(item.path, Path)
                or not isinstance(item.sha256, str) or re.fullmatch(r"[a-f0-9]{64}", item.sha256) is None
            ):
                raise ValueError("invalid research master manifest")
            match = re.fullmatch(r"equities_master_(\d{4})(\d{2})\.csv\.gz", item.path.name)
            if match is None:
                raise ValueError("invalid research master filename")
            year, month = (int(value) for value in match.groups())
            if year < 1 or not 1 <= month <= 12:
                raise ValueError("invalid research master month")
            if through is not None and year * 12 + month - 1 > through.year * 12 + through.month - 1:
                raise ValueError("research master manifest extends beyond its date range")
            resolved = item.path.resolve(strict=True)
            if resolved in paths or not resolved.is_file():
                raise ValueError("duplicate or missing research master file")
            paths.add(resolved)
            months.append(year * 12 + month - 1)
        if any(right != left + 1 for left, right in zip(months, months[1:])):
            raise ValueError("research master months must be consecutive and ordered")
        if through is not None and months[-1] != through.year * 12 + through.month - 1:
            raise ValueError("research master manifest does not cover through its date range")
        if starts_at is not None and months[0] > starts_at.year * 12 + starts_at.month - 1:
            raise ValueError("research master manifest does not cover from the first signal month")
        self._months = tuple(months)
        self._iterator: Generator[MasterRow, None, None] | None = None
        self._next: MasterRow | None = None
        self._started = False
        self._current: dict[str, MasterRow] = {}
        self._last_request: date | None = None
        self._last_source_day: date | None = None
        self._complete = False
        self._entered = False
        self._failed = False

    def __enter__(self) -> ResearchMasterTimeline:
        if self._entered:
            raise ValueError("research master timeline cannot be reused")
        self._entered = True
        self._iterator = self._rows()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> None:
        iterator = self._iterator
        if iterator is None:
            return
        try:
            if exc_type is None:
                if self._failed:
                    raise ValueError("research master verification failed")
                self._failed = True
                for _ in iterator:
                    pass
                self._failed = False
                self._complete = True
        finally:
            iterator.close()
            self._iterator = None
            self._next = None

    @property
    def evidence(self) -> tuple[tuple[str, str], ...]:
        if not self._complete:
            raise ValueError("research master sources are not verified")
        return tuple((item.path.name, item.sha256) for item in self._sources)

    @property
    def last_source_day(self) -> date:
        if not self._complete or self._last_source_day is None:
            raise ValueError("research master sources are not verified")
        return self._last_source_day

    def as_of(self, day: date) -> tuple[MasterRow, ...]:
        if self._iterator is None or self._failed or type(day) is not date:
            raise ValueError("research master timeline is not open")
        if self._through is not None and day > self._through:
            raise ValueError("research master request exceeds its date range")
        if self._last_request is not None and day < self._last_request:
            raise ValueError("research master requests must be ordered")
        if not self._started:
            self._next = self._read_next()
            self._started = True
        while self._next is not None and self._next.date <= day:
            self._current[self._next.code] = self._next
            self._next = self._read_next()
        self._last_request = day
        return tuple(self._current[code] for code in sorted(self._current))

    def _read_next(self) -> MasterRow | None:
        if self._iterator is None:
            raise ValueError("research master timeline is not open")
        self._failed = True
        result = next(self._iterator, None)
        self._failed = False
        return result

    def _rows(self) -> Generator[MasterRow, None, None]:
        for item, month in zip(self._sources, self._months, strict=True):
            path = item.path.resolve(strict=True)
            with _pin_readonly(path) as source:
                if _sha256(source) != item.sha256 or not os.path.samestat(os.fstat(source.fileno()), path.stat()):
                    raise ValueError("research master does not match the manifest")
                source.seek(0)
                previous_day = None
                seen: set[str] = set()
                monthly_rows = []
                with gzip.GzipFile(fileobj=source, mode="rb") as binary:
                    with io.TextIOWrapper(binary, encoding="utf-8-sig", newline="") as text:
                        reader = csv.DictReader(text)
                        names = reader.fieldnames or []
                        if len(names) != len(set(names)) or not {
                            "Date", "Code", "ScaleCat", "Mkt", "ProdCat",
                        }.issubset(names):
                            raise ValueError("invalid research master columns")
                        for row in reader:
                            if None in row or any(row[name] is None for name in (
                                "Date", "Code", "ScaleCat", "Mkt", "ProdCat",
                            )):
                                raise ValueError("invalid research master row")
                            try:
                                day = date.fromisoformat(row["Date"])
                            except ValueError as error:
                                raise ValueError("invalid research master date") from error
                            code = row["Code"]
                            if (
                                row["Date"] != day.isoformat() or day.year * 12 + day.month - 1 != month
                                or len(code) != 5 or (previous_day is not None and day < previous_day)
                            ):
                                raise ValueError("invalid research master order or date")
                            if day != previous_day:
                                seen.clear()
                                previous_day = day
                            if code in seen:
                                raise ValueError("duplicate research master row")
                            seen.add(code)
                            self._last_source_day = day
                            monthly_rows.append(MasterRow(
                                code, day, row["ScaleCat"] or None, row["Mkt"] or None, row["ProdCat"] or None,
                            ))
                if not monthly_rows:
                    raise ValueError("research master file is empty")
                if (
                    not os.path.samestat(os.fstat(source.fileno()), path.stat())
                    or _sha256(source) != item.sha256
                ):
                    raise ValueError("research master changed while reading")
            yield from monthly_rows
