"""母集団・規模区分・マスタのスナップショット（詳細設計20 5.2節・5.3節・5.5節）。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date

from src.domain.swing.models import F2Params, ListedPeriod, MasterRow, SignalMode
from src.domain.swing.tick_size import TickGroup

# コード値の意味（0111=プライム、0112=スタンダード、0113=グロース、011=内国株式）は PR-2 で仕様書と照合し、契約テストに固定する。
PRODUCTION_MARKET_CODES = frozenset({"0111", "0112", "0113"})
PRODUCTION_PRODUCT_CATEGORY = "011"
TOPIX500_SCALE_CATEGORIES = frozenset({"TOPIX Core30", "TOPIX Large70", "TOPIX Mid400"})


def is_common_stock_code(code: str) -> bool:
    """5桁のコードの末尾が 0 の銘柄（普通株）。"""
    return len(code) == 5 and code[4] == "0"


def is_in_production_universe(row: MasterRow) -> bool:
    """本番設定モードの母集団 U(t)（マスタ(t) の市場区分・商品区分・コード末尾）。"""
    return (
        row.market_code in PRODUCTION_MARKET_CODES
        and row.product_category == PRODUCTION_PRODUCT_CATEGORY
        and is_common_stock_code(row.code)
    )


def select_production_universe(snapshot: dict[str, MasterRow]) -> frozenset[str]:
    return frozenset(code for code, row in snapshot.items() if is_in_production_universe(row))


def select_research_universe(
    codes: Iterable[str], listed_periods: Sequence[ListedPeriod], on: date
) -> frozenset[str]:
    """研究互換モードの母集団 U(t)（t に上場中で、コード末尾が 0）。上場期間はコードの先頭4文字で引く。"""
    listed_symbols = {
        period.symbol
        for period in listed_periods
        if period.listed_from <= on and (period.listed_to is None or on <= period.listed_to)
    }
    return frozenset(code for code in codes if is_common_stock_code(code) and code[:4] in listed_symbols)


def is_target_scale_category(scale_category: str | None, params: F2Params) -> bool:
    """C2。文字列の完全一致（`TOPIX Small 1` は空白を含む）。"""
    return scale_category in params.target_scale_categories


def determine_tick_group(scale_category: str | None) -> TickGroup:
    """ペーパー・バックテストの呼値グループ。Core30・Large70・Mid400 を TOPIX500 とみなす。"""
    if scale_category in TOPIX500_SCALE_CATEGORIES:
        return TickGroup.TOPIX500
    return TickGroup.STANDARD


def select_master_snapshot(
    rows: Sequence[MasterRow], on: date, mode: SignalMode
) -> dict[str, MasterRow]:
    """t の判定に使うマスタ。

    本番設定モードは `Date = t` の行だけを使い、前日以前では代用しない。
    研究互換モードは、銘柄ごとに t 以前で最新の行を使う。どちらも t より後の行は使わない。
    """
    snapshot: dict[str, MasterRow] = {}
    seen: set[tuple[str, date]] = set()
    for row in rows:
        if row.date > on or (mode is SignalMode.PRODUCTION and row.date != on):
            continue
        if (row.code, row.date) in seen:
            raise ValueError(f"duplicate master row: {row.code} {row.date}")
        seen.add((row.code, row.date))
        current = snapshot.get(row.code)
        if current is None or current.date < row.date:
            snapshot[row.code] = row
    return snapshot
