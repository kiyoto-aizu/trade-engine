"""ペーパー口座の変化を内部台帳に一度だけ取り込む。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class PositionChange:
    symbol: str
    before: int
    after: int


@dataclass(frozen=True)
class PaperAccountEvent:
    sequence: int
    cash_before: Decimal
    cash_after: Decimal
    positions: tuple[PositionChange, ...]


@dataclass(frozen=True)
class PaperLedger:
    cash: Decimal
    positions: Mapping[str, int]
    applied_sequence: int = 0
    applied_events: tuple[PaperAccountEvent, ...] = ()


def account_event(
    *, sequence: int, cash_before: Decimal, cash_after: Decimal,
    positions_before: Mapping[str, int], positions_after: Mapping[str, int],
) -> PaperAccountEvent | None:
    if sequence <= 0 or not all(value.is_finite() and value >= 0 for value in (cash_before, cash_after)):
        raise ValueError("invalid paper account event")
    for positions in (positions_before, positions_after):
        if any(not symbol or quantity <= 0 for symbol, quantity in positions.items()):
            raise ValueError("invalid paper account position")
    changes = tuple(
        PositionChange(symbol, positions_before.get(symbol, 0), positions_after.get(symbol, 0))
        for symbol in sorted(set(positions_before) | set(positions_after))
        if positions_before.get(symbol, 0) != positions_after.get(symbol, 0)
    )
    if not changes and cash_before == cash_after:
        return None
    return PaperAccountEvent(sequence, cash_before, cash_after, changes)


def apply_account_events(ledger: PaperLedger, events: Sequence[PaperAccountEvent]) -> PaperLedger:
    if (
        ledger.applied_sequence < 0 or not ledger.cash.is_finite() or ledger.cash < 0
        or ledger.applied_sequence != len(ledger.applied_events)
        or any(not symbol or quantity <= 0 for symbol, quantity in ledger.positions.items())
    ):
        raise ValueError("invalid paper ledger")
    if len(events) < ledger.applied_sequence or tuple(events[:ledger.applied_sequence]) != ledger.applied_events:
        raise ValueError("paper account event history changed")
    positions = dict(ledger.positions)
    cash = ledger.cash
    sequence = ledger.applied_sequence
    previous = 0
    for event in events:
        if event.sequence <= previous:
            raise ValueError("paper account events are not strictly ordered")
        previous = event.sequence
        if event.sequence <= sequence:
            continue
        if event.sequence != sequence + 1 or event.cash_before != cash:
            raise ValueError("paper account event does not match ledger")
        if not event.cash_after.is_finite() or event.cash_after < 0:
            raise ValueError("invalid paper account event cash")
        seen: set[str] = set()
        for change in event.positions:
            if (
                not change.symbol or change.symbol in seen or change.before < 0 or change.after < 0
                or change.before == change.after or positions.get(change.symbol, 0) != change.before
            ):
                raise ValueError("paper account event position mismatch")
            seen.add(change.symbol)
            if change.after:
                positions[change.symbol] = change.after
            else:
                positions.pop(change.symbol, None)
        cash = event.cash_after
        sequence = event.sequence
    return PaperLedger(cash, positions, sequence, tuple(events))
