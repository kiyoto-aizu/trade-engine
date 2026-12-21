"""F2スイングのテスト用の合成データ。銘柄コード・価格・日付はすべて架空の値。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal

from src.domain.swing.models import DailyBar, ListedPeriod, MasterRow, SignalInput, SignalMode

START = date(2030, 1, 7)
DEFAULT_TURNOVER = "60000000"


class SyntheticBusinessCalendar:
    def categories(self, start: date, end: date) -> Mapping[date, int | None]:
        return {
            start + timedelta(days=offset): 1 if (start + timedelta(days=offset)).weekday() < 5 else 0
            for offset in range((end - start).days + 1)
        }

    def business_days(self, start: date, end: date) -> frozenset[date]:
        categories = self.categories(start, end)
        if any(start + timedelta(days=offset) not in categories
               or categories[start + timedelta(days=offset)] not in {0, 1, 2, 3}
               for offset in range((end - start).days + 1)):
            raise ValueError("incomplete synthetic calendar")
        return frozenset(day for day, category in categories.items() if category in {1, 2})


def make_business_days(count: int, start: date = START) -> tuple[date, ...]:
    days: list[date] = []
    day = start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return tuple(days)


def code(number: int) -> str:
    return f"X{number:03d}0"


def make_bar(
    stock: str,
    day: date,
    close: str | Decimal | None,
    *,
    turnover: str | None = DEFAULT_TURNOVER,
    adj_factor: str | None = "1",
) -> DailyBar:
    """四本値が同じ日足。提供値 `AdjO〜AdjC` も同じ値にする（分割のない銘柄）。"""
    price = None if close is None else Decimal(str(close))
    return DailyBar(
        code=stock,
        date=day,
        open=price,
        high=price,
        low=price,
        close=price,
        turnover_value=None if turnover is None else Decimal(turnover),
        adj_factor=None if adj_factor is None else Decimal(adj_factor),
        adj_open=price,
        adj_high=price,
        adj_low=price,
        adj_close=price,
    )


def make_bars(
    stock: str, days: Sequence[date], closes: Sequence[str | Decimal | None], **kwargs
) -> list[DailyBar]:
    if len(days) != len(closes):
        raise ValueError("days and closes must have the same length")
    return [make_bar(stock, day, close, **kwargs) for day, close in zip(days, closes)]


def make_master(
    stock: str,
    day: date,
    scale: str | None = "TOPIX Small 1",
    market: str | None = "0111",
    product: str | None = "011",
) -> MasterRow:
    return MasterRow(code=stock, date=day, scale_category=scale, market_code=market, product_category=product)


def candidate_closes(count: int, last: str = "90", previous: str = "110", base: str = "100") -> list[str]:
    """直近25本の合計が 23 × base + previous + last になる終値（base=100, previous=110 なら SMA25 = (2410 + last) ÷ 25）。"""
    return [base] * (count - 2) + [previous, last]


def above_closes(count: int) -> list[str]:
    """25日線を上回る、C7（2,000円以下）を満たさない銘柄。"""
    return ["2500"] * (count - 1) + ["2600"]


def below_closes(count: int) -> list[str]:
    """25日線を下回る（乖離 −3%程度）、C7 を満たさない銘柄。"""
    return ["3000"] * (count - 1) + ["2900"]


def build_market(
    days: Sequence[date],
    candidates: Mapping[str, Sequence[str | Decimal | None]],
    *,
    above: int = 1,
    below: int = 3,
    first_filler: int = 900,
) -> dict[str, list[DailyBar]]:
    """候補になりうる銘柄に、比率を調整する銘柄（上回る above 件、下回る below 件）を加えた市場。"""
    market = {stock: make_bars(stock, days, closes) for stock, closes in candidates.items()}
    for offset in range(above):
        stock = code(first_filler + offset)
        market[stock] = make_bars(stock, days, above_closes(len(days)))
    for offset in range(below):
        stock = code(first_filler + above + offset)
        market[stock] = make_bars(stock, days, below_closes(len(days)))
    return market


def build_input(
    days: Sequence[date],
    bars_by_code: Mapping[str, Sequence[DailyBar]],
    *,
    mode: SignalMode = SignalMode.PRODUCTION,
    signal_date: date | None = None,
    scales: Mapping[str, str | None] | None = None,
    master_rows: Iterable[MasterRow] | None = None,
    listed_periods: Iterable[ListedPeriod] | None = None,
) -> SignalInput:
    """t のマスタと上場期間を全銘柄に付けた入力（明示した場合はそれを使う）。"""
    signal_date = signal_date or days[-1]
    scales = scales or {}
    if master_rows is None:
        master_rows = [
            make_master(stock, signal_date, scales.get(stock, "TOPIX Small 1")) for stock in bars_by_code
        ]
    if listed_periods is None:
        listed_periods = [ListedPeriod(stock[:4], days[0], None) for stock in bars_by_code]
    return SignalInput(
        mode=mode,
        signal_date=signal_date,
        business_days=tuple(days),
        bars_by_code=dict(bars_by_code),
        master_rows=tuple(master_rows),
        listed_periods=tuple(listed_periods),
    )
