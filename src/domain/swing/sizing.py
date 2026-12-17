"""内部台帳による資産・予算・数量・寄指の指値・現金の引き当て（詳細設計20 5.4節）。

予算・数量・指値は割り算が避けられないため Fraction で厳密に計算し、境界（100株ちょうど、予算ちょうど）を誤らない。
口座の買付可能額は上限の確認にだけ使い、数量の計算には使わない。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal, localcontext
from fractions import Fraction

from src.domain.swing.models import (
    F2_PARAMS_V1,
    EXACT_DECIMAL_CONTEXT,
    Candidate,
    EntryPlan,
    EntryPlanResult,
    EntryRequest,
    EntrySkip,
    LedgerDrift,
    PendingBuy,
    PositionValuation,
    ReasonCode,
    SizingContext,
)
from src.domain.swing.price_limit import calculate_upper_limit
from src.domain.swing.tick_size import TickGroup, is_on_tick, round_down_to_tick


def calculate_equity(ledger_cash: Decimal, positions: Sequence[PositionValuation]) -> Decimal:
    """前日引け資産 E = 内部台帳の現金 + Σ（保有数量 × 終値）。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return ledger_cash + sum((position.quantity * position.mark_price for position in positions), Decimal(0))


def calculate_available_cash(ledger_cash: Decimal, pending_buys: Sequence[PendingBuy]) -> Decimal:
    """内部台帳の使える現金。発注中と UNKNOWN の買付の分をすべて引き当てる。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return ledger_cash - sum((buy.reserved_cost for buy in pending_buys), Decimal(0))


def calculate_budget(
    equity: Decimal,
    available_cash: Decimal,
    max_positions: int,
    max_order_amount: Decimal,
    fee_rate: Decimal,
) -> Fraction:
    """予算 B = min（1注文の上限, E ÷ 最大保有数, 使える現金 ÷ (1 + 手数料率)）。"""
    if max_positions <= 0:
        raise ValueError(f"max positions must be positive: {max_positions}")
    return min(
        Fraction(max_order_amount),
        Fraction(equity) / max_positions,
        Fraction(available_cash) / (1 + Fraction(fee_rate)),
    )


def calculate_lot_quantity(budget: Fraction, price: Decimal, lot_size: int) -> int:
    """数量 Q = floor（B ÷ (価格 × 売買単位)）× 売買単位。"""
    if price <= 0 or lot_size <= 0:
        raise ValueError(f"price and lot size must be positive: {price}, {lot_size}")
    if budget <= 0:
        return 0
    return math.floor(budget / (Fraction(price) * lot_size)) * lot_size


def calculate_entry_limit_price(
    budget: Fraction, quantity: int, tick_group: TickGroup, upper_limit: Decimal
) -> Decimal:
    """寄指の指値 L = min（B ÷ Q を呼値で切り捨てた値, 翌日の値幅上限）。"""
    if quantity <= 0:
        raise ValueError(f"quantity must be positive: {quantity}")
    return min(round_down_to_tick(budget / quantity, tick_group), upper_limit)


def calculate_order_cost(quantity: int, price: Decimal, fee_rate: Decimal) -> Decimal:
    """買付の引き当て額 Q × L × (1 + 手数料率)。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        return quantity * price * (1 + fee_rate)


def is_within_account_buying_power(
    account_buying_power: Decimal,
    unknown_buy_costs: Sequence[Decimal],
    committed_costs: Sequence[Decimal],
    order_cost: Decimal,
) -> bool:
    """本番の上限確認。口座の買付可能額から UNKNOWN の買付と、同じ計画で先に計画した買付を差し引いて収まるか。"""
    with localcontext(EXACT_DECIMAL_CONTEXT):
        remaining = account_buying_power - sum(unknown_buy_costs, Decimal(0)) - sum(committed_costs, Decimal(0))
        return order_cost <= remaining


def calculate_ledger_drift(account_buying_power: Decimal, ledger_available_cash: Decimal) -> LedgerDrift:
    """口座の買付可能額が内部台帳の使える現金を下回っているか（本番の `AFTER_CLOSE`、通知のみ）。"""
    ratio = None
    if ledger_available_cash > 0:
        ratio = float(Fraction(account_buying_power) / Fraction(ledger_available_cash))
    return LedgerDrift(is_account_below_ledger=account_buying_power < ledger_available_cash, ratio=ratio)


def to_entry_requests(candidates: Sequence[Candidate]) -> tuple[EntryRequest, ...]:
    """候補を発注計画の入力にする（ペーパー・バックテスト。値幅上限は表から計算する）。"""
    return tuple(
        EntryRequest(code=candidate.code, close=candidate.close, tick_group=candidate.tick_group)
        for candidate in candidates
    )


def plan_entries(requests: Sequence[EntryRequest], context: SizingContext) -> EntryPlanResult:
    """優先順位の順に、空き枠の数まで寄指の買付を計画する。見送った候補は枠を使わず、次の候補へ進む。"""
    if context.lot_size != F2_PARAMS_V1.lot_size:
        raise ValueError(
            f"lot size mismatch: context={context.lot_size}, params={F2_PARAMS_V1.lot_size}"
        )
    equity = calculate_equity(context.ledger_cash, context.positions)
    available = calculate_available_cash(context.ledger_cash, context.pending_buys)
    held_codes = {position.code for position in context.positions} | {buy.code for buy in context.pending_buys}
    occupied = len(context.positions) + len(context.pending_buys)
    capacity = max(0, min(context.max_positions - occupied, context.remaining_new_entries))
    unknown_costs = [buy.reserved_cost for buy in context.pending_buys if buy.is_unknown]
    plans: list[EntryPlan] = []
    skips: list[EntrySkip] = []

    for request in requests:
        reason = None
        if request.code in held_codes:
            reason = ReasonCode.ALREADY_HELD
        elif request.code in context.excluded_codes:
            reason = ReasonCode.EXCLUDED_HOLDING
        elif len(plans) >= capacity:
            reason = ReasonCode.SLOT_FULL
        elif request.close <= 0:
            reason = ReasonCode.LIMIT_VIOLATION
        if reason is not None:
            skips.append(EntrySkip(request.code, reason))
            continue

        budget = calculate_budget(
            equity, available, context.max_positions, context.max_order_amount, context.fee_rate
        )
        quantity = calculate_lot_quantity(budget, request.close, context.lot_size)
        if quantity < context.lot_size:
            skips.append(
                EntrySkip(
                    request.code,
                    ReasonCode.SIZE_BELOW_LOT,
                    budget=Decimal(budget.numerator) / Decimal(budget.denominator),
                    available_cash=available,
                )
            )
            continue
        upper_limit = request.upper_limit
        if upper_limit is None:
            upper_limit = calculate_upper_limit(request.close, request.tick_group)
        if (
            upper_limit <= 0
            or upper_limit < request.close
            or not is_on_tick(upper_limit, request.tick_group)
        ):
            skips.append(EntrySkip(request.code, ReasonCode.LIMIT_VIOLATION))
            continue
        limit_price = calculate_entry_limit_price(budget, quantity, request.tick_group, upper_limit)
        cost = calculate_order_cost(quantity, limit_price, context.fee_rate)
        if limit_price <= 0 or cost <= 0:
            skips.append(EntrySkip(request.code, ReasonCode.LIMIT_VIOLATION))
            continue
        if context.account_buying_power is not None and not is_within_account_buying_power(
            context.account_buying_power, unknown_costs, [plan.reserved_cost for plan in plans], cost
        ):
            skips.append(EntrySkip(request.code, ReasonCode.CASH_INSUFFICIENT))
            continue

        plans.append(
            EntryPlan(
                code=request.code,
                quantity=quantity,
                limit_price=limit_price,
                reserved_cost=cost,
                budget=Decimal(math.floor(budget)),
            )
        )
        held_codes.add(request.code)
        with localcontext(EXACT_DECIMAL_CONTEXT):
            available -= cost

    return EntryPlanResult(
        equity=equity, plans=tuple(plans), skips=tuple(skips), remaining_available_cash=available
    )
