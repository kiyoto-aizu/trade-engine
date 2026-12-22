"""F2スイング戦略の domain の型と定数（詳細設計20 5章・6章）。

保有・注文・意図の型は、状態遷移と一緒に PR-3 で定義する。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, Rounded
from enum import StrEnum

from src.domain.swing.tick_size import TickGroup

# 本番設定モードの計算に使う。丸めが起きたら例外にし、誤差を黙って入れない。
EXACT_DECIMAL_CONTEXT = Context(
    prec=100,
    traps=[Inexact, Rounded, InvalidOperation, DivisionByZero, Overflow],
)


class SignalMode(StrEnum):
    """判定のモード（詳細設計20 1.3節・5.9節）。"""

    PRODUCTION = "production"
    RESEARCH = "research"


class Phase(StrEnum):
    """1営業日のフェーズ（詳細設計20 1.3節）。"""

    EVENING = "EVENING"
    PRE_OPEN = "PRE_OPEN"
    AFTER_OPEN = "AFTER_OPEN"
    PRE_CLOSE = "PRE_CLOSE"
    AFTER_CLOSE = "AFTER_CLOSE"


class ReasonCode(StrEnum):
    """理由コード（詳細設計20 5.12節）。"""

    NO_TRADE_DATA_MISSING = "NO_TRADE_DATA_MISSING"
    DATA_MASTER_MISSING = "DATA_MASTER_MISSING"
    DATA_NOT_READY = "DATA_NOT_READY"
    BREADTH_DENOMINATOR_ZERO = "BREADTH_DENOMINATOR_ZERO"
    SIZE_BELOW_LOT = "SIZE_BELOW_LOT"
    SLOT_FULL = "SLOT_FULL"
    ALREADY_HELD = "ALREADY_HELD"
    EXCLUDED_HOLDING = "EXCLUDED_HOLDING"
    ENTRY_NOT_OPENED = "ENTRY_NOT_OPENED"
    ENTRY_ABOVE_LIMIT = "ENTRY_ABOVE_LIMIT"
    EXIT_OVERDUE = "EXIT_OVERDUE"
    TP_OUT_OF_RANGE = "TP_OUT_OF_RANGE"
    DATA_ADJ_FACTOR_MISSING = "DATA_ADJ_FACTOR_MISSING"
    CASH_INSUFFICIENT = "CASH_INSUFFICIENT"
    MISSED_PHASE = "MISSED_PHASE"
    LIMIT_VIOLATION = "LIMIT_VIOLATION"
    HALT_NEW_ENTRIES = "HALT_NEW_ENTRIES"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    FREEZE = "FREEZE"
    MANUAL_REQUIRED = "MANUAL_REQUIRED"
    LOCK_SKIPPED = "LOCK_SKIPPED"


class AdjustmentAnomalyKind(StrEnum):
    """`DATA_ADJ_FACTOR_MISSING` の内訳（詳細設計20 5.1節）。"""

    ADJ_FACTOR_MISSING = "ADJ_FACTOR_MISSING"
    UNEXPLAINED_PRICE_JUMP = "UNEXPLAINED_PRICE_JUMP"


PRIORITY_DEEPEST_DEVIATION_FIRST = "deepest_sma_deviation_then_code"


@dataclass(frozen=True)
class F2Params:
    """売買条件。環境変数では変えない。変えるときは版を上げてレビューを経る（詳細設計20 8章）。"""

    version: str
    target_scale_categories: frozenset[str]
    max_sma_deviation: Decimal
    max_breadth_ratio: Decimal
    min_turnover_average: Decimal
    max_close_price: Decimal
    min_history_bars: int
    sma_period: int
    turnover_period: int
    take_profit_ratio: Decimal
    max_holding_days: int
    lot_size: int
    priority: str = PRIORITY_DEEPEST_DEVIATION_FIRST
    stop_loss_ratio: Decimal | None = None
    max_slots: int = 3

    def __post_init__(self) -> None:
        # 実装している優先順位と決済規則以外を、版の記録だけで変えられないようにする。
        if self.priority != PRIORITY_DEEPEST_DEVIATION_FIRST:
            raise ValueError(f"unsupported priority: {self.priority}")
        if self.stop_loss_ratio is not None:
            raise ValueError("stop loss is not supported (U1)")


F2_PARAMS_V1 = F2Params(
    version="f2-v1",
    target_scale_categories=frozenset({"TOPIX Core30", "TOPIX Large70", "TOPIX Mid400", "TOPIX Small 1"}),
    max_sma_deviation=Decimal("-0.10"),
    max_breadth_ratio=Decimal("0.40"),
    min_turnover_average=Decimal("50000000"),
    max_close_price=Decimal("2000"),
    min_history_bars=60,
    sma_period=25,
    turnover_period=20,
    take_profit_ratio=Decimal("0.03"),
    max_holding_days=10,
    lot_size=100,
)


@dataclass(frozen=True)
class DailyBar:
    """J-Quants の日足1行。価格は文字列から変換した Decimal。

    `adj_*` は提供値 `AdjO〜AdjC` で、研究互換モードだけで使う。
    """

    code: str
    date: date
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    turnover_value: Decimal | None
    adj_factor: Decimal | None
    adj_open: Decimal | None = None
    adj_high: Decimal | None = None
    adj_low: Decimal | None = None
    adj_close: Decimal | None = None


@dataclass(frozen=True)
class MasterRow:
    """規模区分マスタ（J-Quants `equities/master`）の1行。"""

    code: str
    date: date
    scale_category: str | None
    market_code: str | None
    product_category: str | None


@dataclass(frozen=True)
class ListedPeriod:
    """研究互換モードの母集団（`listed_securities.csv`）の1行。symbol は4文字の銘柄コード。"""

    symbol: str
    listed_from: date
    listed_to: date | None


@dataclass(frozen=True)
class AdjustedClose:
    date: date
    close: Decimal
    adjusted_close: Decimal


@dataclass(frozen=True)
class AdjustmentAnomaly:
    code: str
    date: date
    kind: AdjustmentAnomalyKind


@dataclass(frozen=True)
class AdjustedCloseSeries:
    """終値がある日の調整済み終値（古い順）。異常があれば closes は空にする。"""

    code: str
    closes: tuple[AdjustedClose, ...]
    anomaly: AdjustmentAnomaly | None = None
    skipped_limit_checks: int = 0


@dataclass(frozen=True)
class WindowSum:
    """直近 count 本の合計。本番は Decimal、研究互換は float。"""

    total: Decimal | float
    count: int


@dataclass(frozen=True)
class BreadthResult:
    """市場全体の比率（25日線を上回る銘柄の割合）の分子と分母。"""

    numerator: int
    denominator: int

    @property
    def ratio(self) -> float:
        """記録・表示用。判定には使わない。"""
        return self.numerator / self.denominator


@dataclass(frozen=True)
class Candidate:
    """C1〜C7 を満たした銘柄と、判定に使った特徴量。"""

    code: str
    close: Decimal
    adjusted_close: Decimal
    sma: WindowSum
    turnover: WindowSum
    history_bars: int
    sma_deviation: float
    scale_category: str
    tick_group: TickGroup


@dataclass(frozen=True)
class SignalInput:
    """シグナル日 t の判定の入力。

    business_days は t を含む営業日（本番設定モードは窓の120営業日）。t より後の入力は使わない。
    """

    mode: SignalMode
    signal_date: date
    business_days: Sequence[date]
    bars_by_code: Mapping[str, Sequence[DailyBar]]
    master_rows: Sequence[MasterRow]
    listed_periods: Sequence[ListedPeriod] = ()
    params: F2Params = F2_PARAMS_V1


@dataclass(frozen=True)
class SignalDecision:
    """シグナル日 t の判定結果。no_trade_reason があれば、その日は新規の買付をしない。"""

    signal_date: date
    mode: SignalMode
    params_version: str
    no_trade_reason: ReasonCode | None
    universe_size: int
    breadth: BreadthResult | None
    is_breadth_satisfied: bool
    candidates: tuple[Candidate, ...]
    anomalies: tuple[AdjustmentAnomaly, ...]
    skipped_limit_checks: int


@dataclass(frozen=True)
class PositionValuation:
    """資産 E の計算に使う保有。数量は分割を調整した値、価格は t の終値（ない日は直前の値）。"""

    code: str
    quantity: int
    mark_price: Decimal


@dataclass(frozen=True)
class PendingBuy:
    """発注中または送信結果が分からない（UNKNOWN）買付。reserved_cost は Q × L × (1 + 手数料率)。"""

    code: str
    reserved_cost: Decimal
    is_unknown: bool = False


@dataclass(frozen=True)
class SizingContext:
    """発注計画の入力（詳細設計20 5.4節）。

    account_buying_power は本番の `/wallet/cash`。None なら口座での上限確認をしない（ペーパー・バックテスト）。
    """

    ledger_cash: Decimal
    positions: tuple[PositionValuation, ...]
    pending_buys: tuple[PendingBuy, ...]
    excluded_codes: frozenset[str]
    remaining_new_entries: int
    max_positions: int
    max_order_amount: Decimal
    fee_rate: Decimal
    lot_size: int = 100
    account_buying_power: Decimal | None = None


@dataclass(frozen=True)
class EntryRequest:
    """発注計画にかける候補。upper_limit は本番で `/symbol` の値を使うときに渡す。"""

    code: str
    close: Decimal
    tick_group: TickGroup
    upper_limit: Decimal | None = None


@dataclass(frozen=True)
class EntryPlan:
    """寄指（前場）の買付計画。budget は記録用で、1円未満を切り捨てた値。"""

    code: str
    quantity: int
    limit_price: Decimal
    reserved_cost: Decimal
    budget: Decimal


@dataclass(frozen=True)
class EntrySkip:
    code: str
    reason: ReasonCode
    budget: Decimal | None = None
    available_cash: Decimal | None = None


@dataclass(frozen=True)
class EntryPlanResult:
    equity: Decimal
    plans: tuple[EntryPlan, ...]
    skips: tuple[EntrySkip, ...]
    remaining_available_cash: Decimal


@dataclass(frozen=True)
class LedgerDrift:
    """内部台帳と口座のずれ（本番）。ratio は 口座の買付可能額 ÷ 内部台帳の使える現金（通知用）。"""

    is_account_below_ledger: bool
    ratio: float | None
