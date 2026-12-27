"""Research-only opening queue calculation, without account or broker side effects."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from src.domain.swing.models import EXACT_DECIMAL_CONTEXT, F2_PARAMS_V1, ReasonCode
from src.domain.swing.sizing import calculate_budget, calculate_lot_quantity, calculate_order_cost


@dataclass(frozen=True)
class ResearchEntryCandidate:
    code: str
    open_price: Decimal | None


@dataclass(frozen=True)
class ResearchEntryFill:
    code: str
    quantity: int
    price: Decimal
    cost: Decimal


@dataclass(frozen=True)
class ResearchEntrySkip:
    code: str
    reason: ReasonCode


@dataclass(frozen=True)
class ResearchEntryQueueResult:
    fills: tuple[ResearchEntryFill, ...]
    skips: tuple[ResearchEntrySkip, ...]
    remaining_cash: Decimal


def simulate_research_entry_queue(
    candidates: Sequence[ResearchEntryCandidate], *, held_codes: frozenset[str],
    prior_equity: Decimal, available_cash: Decimal, max_positions: int,
    max_order_amount: Decimal, fee_rate: Decimal,
) -> ResearchEntryQueueResult:
    """Apply opening prices in priority order; prior equity stays fixed for the entire queue.

    An absent opening price means an observed non-opening, not an unverified missing data file.
    """
    amounts = (prior_equity, available_cash, max_order_amount, fee_rate)
    if (
        any(not isinstance(value, Decimal) or not value.is_finite() for value in amounts)
        or prior_equity <= 0 or available_cash < 0 or max_order_amount <= 0
        or not 0 <= fee_rate < 1 or type(max_positions) is not int or max_positions <= 0
        or not isinstance(held_codes, frozenset)
        or any(not isinstance(code, str) or not code for code in held_codes)
        or len(held_codes) > max_positions
    ):
        raise ValueError("invalid research entry queue settings")
    if any(
        not isinstance(candidate, ResearchEntryCandidate)
        or not isinstance(candidate.code, str) or not candidate.code
        or (candidate.open_price is not None and (
            not isinstance(candidate.open_price, Decimal)
            or not candidate.open_price.is_finite() or candidate.open_price <= 0
        ))
        for candidate in candidates
    ):
        raise ValueError("invalid research entry candidate")
    if len({candidate.code for candidate in candidates}) != len(candidates):
        raise ValueError("duplicate research entry candidate")

    cash = available_cash
    occupied = set(held_codes)
    fills: list[ResearchEntryFill] = []
    skips: list[ResearchEntrySkip] = []
    for candidate in candidates:
        if candidate.code in occupied:
            skips.append(ResearchEntrySkip(candidate.code, ReasonCode.ALREADY_HELD))
            continue
        if len(occupied) >= max_positions:
            skips.append(ResearchEntrySkip(candidate.code, ReasonCode.SLOT_FULL))
            continue
        if candidate.open_price is None:
            skips.append(ResearchEntrySkip(candidate.code, ReasonCode.ENTRY_NOT_OPENED))
            continue
        budget = calculate_budget(prior_equity, cash, max_positions, max_order_amount, fee_rate)
        quantity = calculate_lot_quantity(budget, candidate.open_price, F2_PARAMS_V1.lot_size)
        if quantity < F2_PARAMS_V1.lot_size:
            skips.append(ResearchEntrySkip(candidate.code, ReasonCode.SIZE_BELOW_LOT))
            continue
        cost = calculate_order_cost(quantity, candidate.open_price, fee_rate)
        with localcontext(EXACT_DECIMAL_CONTEXT):
            cash -= cost
        fills.append(ResearchEntryFill(candidate.code, quantity, candidate.open_price, cost))
        occupied.add(candidate.code)
    return ResearchEntryQueueResult(tuple(fills), tuple(skips), cash)
