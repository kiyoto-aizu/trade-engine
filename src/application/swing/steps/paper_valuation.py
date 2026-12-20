"""ペーパーの評価待ちを日付順に資産と最高値へ反映する。"""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from src.application.swing.paper_session_models import PaperPendingValuation, PaperSessionState
from src.application.swing.paper_session_ports import PaperPhaseInputProvider
from src.domain.swing.models import Phase, PositionValuation, ReasonCode
from src.domain.swing.safety import drawdown_halt
from src.domain.swing.sizing import calculate_equity


def validate_valuation_day(state: PaperSessionState, day: date) -> None:
    recorded = state.valued_days | {item.day for item in state.pending_valuations}
    if recorded and day < max(recorded):
        raise ValueError("paper valuation days are out of order")


def queue_paper_valuation(state: PaperSessionState, day: date) -> PaperSessionState:
    if day in state.valued_days:
        return state
    validate_valuation_day(state, day)
    if not any(item.day == day for item in state.pending_valuations):
        pending = PaperPendingValuation(day, state.ledger.cash, tuple(sorted(state.ledger.positions.items())))
        state = replace(state, pending_valuations=(*state.pending_valuations, pending))
    return state


def mark_paper_equity(
    state: PaperSessionState, market_input: PaperPhaseInputProvider,
    manual_symbols: frozenset[str], halt_ratio: Decimal,
) -> PaperSessionState:
    for pending in state.pending_valuations:
        market = market_input(Phase.AFTER_CLOSE, pending.day)
        positions = []
        for symbol, quantity in pending.positions:
            mark = market.mark_prices.get(symbol)
            is_manual = symbol in manual_symbols
            if is_manual or mark is None or not mark.is_finite() or mark <= 0:
                reason = ReasonCode.MANUAL_REQUIRED if is_manual else ReasonCode.NO_TRADE_DATA_MISSING
                skipped = (pending.day, Phase.AFTER_CLOSE, symbol, reason)
                return replace(
                    state, stop=replace(state.stop, is_halt_new_entries=True),
                    skipped=state.skipped if skipped in state.skipped else (*state.skipped, skipped),
                )
            positions.append(PositionValuation(symbol, quantity, mark))
        equity = calculate_equity(pending.cash, positions)
        peak = max(state.peak_equity, equity)
        halt = drawdown_halt(equity, peak, halt_ratio)
        state = replace(
            state, peak_equity=peak,
            stop=replace(state.stop, is_halt_new_entries=state.stop.is_halt_new_entries or halt),
            valued_days=state.valued_days | {pending.day},
            pending_valuations=state.pending_valuations[1:],
        )
    return state
