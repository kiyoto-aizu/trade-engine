"""ネットワークを使わない F2 ペーパーブローカー。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

from src.domain.swing.journal_replay import IntentSnapshot
from src.domain.swing.models import DailyBar, EXACT_DECIMAL_CONTEXT
from src.domain.swing.order_models import Fill, OrderStatus, OrderType, PaperStage, SendOutcome, SendResult, Side
from src.domain.swing.order_reject_reasons import RejectCategory
from src.domain.swing.paper_account_events import account_event
from src.domain.swing.shadow_position import ShadowPosition
from src.domain.swing.tick_size import TickGroup
from src.domain.swing.trade_comparison import ComparisonResult, compare_paper_trades
from src.infrastructure.paper.swing_paper_fills import apply_paper_fill, calculate_paper_fill
from src.infrastructure.paper.swing_paper_models import PaperBrokerState, PaperOrder, PaperPosition, PaperTrade
from src.infrastructure.paper.swing_paper_prepare import prepare_paper_day
from src.infrastructure.paper.swing_paper_shadow import advance_paper_shadows, recover_paper_shadow_day
from src.infrastructure.paper.swing_paper_trades import (
    mark_missed_exit_opportunities, record_paper_exit, settle_paper_trade_fractions, validate_paper_tracking,
)

ReplayExitPolicy = Callable[[PaperPosition, DailyBar, PaperStage, date, Sequence[date]], Fill | None]


class SwingPaperOrderClient:
    """状態をメモリで保持し、約定判定は domain の関数へ委ねる。"""

    def __init__(
        self, state: PaperBrokerState, *, fee_rate: Decimal, replay_exit_policy: ReplayExitPolicy | None = None,
    ) -> None:
        if (
            not state.cash.is_finite() or state.cash < 0 or state.next_order_number <= 0
            or not fee_rate.is_finite() or not 0 <= fee_rate < 1
            or len({position.symbol for position in state.positions}) != len(state.positions)
            or len({order.order_id for order in state.orders}) != len(state.orders)
            or len({order.intent.intent_id for order in state.orders}) != len(state.orders)
            or any(not position.symbol or position.quantity <= 0 or position.entry_price <= 0
                   or position.target_price <= 0 for position in state.positions)
            or any(not order.order_id or order.intent.details is None for order in state.orders)
            or (
                replay_exit_policy is None and any(
                    order.intent.details is not None
                    and order.intent.details.order_type is OrderType.REPLAY_RESEARCH_EXIT
                    for order in state.orders
                )
            )
            or f"paper-{state.next_order_number:08d}" in {order.order_id for order in state.orders}
            or any(fraction.cash < 0 or not fraction.cash.is_finite() for fraction in state.pending_fractions)
            or len({item.trade_id for item in state.shadow_positions}) != len(state.shadow_positions)
            or len({item.trade_id for item in state.shadow_results}) != len(state.shadow_results)
            or bool({item.trade_id for item in state.shadow_positions} & {
                item.trade_id for item in state.shadow_results
            })
            or len({item.trade_id for item in state.shadow_gaps}) != len(state.shadow_gaps)
            or not {item.trade_id for item in state.shadow_gaps} <= {
                item.trade_id for item in state.shadow_positions
            }
            or len({item.trade_id for item in state.trades}) != len(state.trades)
            or any(event.sequence != index for index, event in enumerate(state.account_events, start=1))
        ):
            raise ValueError("invalid paper state")
        validate_paper_tracking(state)
        self._state = state
        self._fee_rate = fee_rate
        self._replay_exit_policy = replay_exit_policy

    def _commit_account(self, updated: PaperBrokerState) -> None:
        event = account_event(
            sequence=len(self._state.account_events) + 1,
            cash_before=self._state.cash, cash_after=updated.cash,
            positions_before={item.symbol: item.quantity for item in self._state.positions},
            positions_after={item.symbol: item.quantity for item in updated.positions},
        )
        if event is not None:
            updated = replace(updated, account_events=(*self._state.account_events, event))
        self._state = updated

    def snapshot(self) -> PaperBrokerState:
        return self._state

    def is_stage_processed(self, day: date, stage: PaperStage) -> bool:
        return (day, stage) in self._state.processed_stages

    def latest_prepared_day(self) -> date | None:
        return max(self._state.prepared_days) if self._state.prepared_days else None

    def required_history_days(self) -> frozenset[date]:
        days = {position.entry_day for position in self._state.positions}
        days.update(position.entry_day for position in self._state.shadow_positions)
        days.update(position.last_processed_day for position in self._state.shadow_positions
                    if position.last_processed_day is not None)
        return frozenset(days)

    def comparisons(self) -> ComparisonResult:
        return compare_paper_trades(
            self._state.trades, self._state.shadow_results,
            pending_fraction_trade_ids=frozenset(
                item.trade_id for item in self._state.pending_fractions if item.trade_id is not None
            ),
        )

    def send(self, intent: IntentSnapshot) -> SendResult:
        details = intent.details
        if (
            intent.status is not OrderStatus.INTENT_SAVED or details is None
            or intent.quantity <= 0 or not intent.symbol or not intent.intent_id
            or not details.price.is_finite() or details.price < 0
            or details.expires_on < details.target_day
        ):
            raise ValueError("invalid paper intent")
        if any(order.intent.intent_id == intent.intent_id for order in self._state.orders):
            raise ValueError("paper intent already exists")
        held = self._state.manual_symbols | {symbol for symbol, _ in self._state.unverified_action_days}
        if intent.symbol in held or (
            intent.side is Side.BUY and held
        ):
            return SendResult(SendOutcome.REJECTED)
        if not self._can_accept(intent):
            return SendResult(
                SendOutcome.REJECTED,
                reject_category=RejectCategory.INSUFFICIENT_QUANTITY if intent.side is Side.SELL else RejectCategory.OTHER,
            )
        order_id = f"paper-{self._state.next_order_number:08d}"
        order = PaperOrder(order_id, intent)
        self._state = replace(
            self._state, orders=(*self._state.orders, order),
            next_order_number=self._state.next_order_number + 1,
        )
        return SendResult(SendOutcome.ACCEPTED, order_id)

    def _can_accept(self, intent: IntentSnapshot) -> bool:
        details = intent.details
        if details is None:
            raise ValueError("missing order details")
        working = [order for order in self._state.orders if order.status is OrderStatus.WORKING]
        if intent.side is Side.BUY:
            if details.order_type is not OrderType.OPEN_LIMIT_MORNING or details.price <= 0:
                raise ValueError("invalid paper buy")
            if (intent.symbol, details.target_day) in self._state.action_expired_buys:
                return False
            if any(position.symbol == intent.symbol for position in self._state.positions) or any(
                order.intent.symbol == intent.symbol and order.intent.side is Side.BUY for order in working
            ):
                return False
            with localcontext(EXACT_DECIMAL_CONTEXT):
                reserved = sum(
                    (order.intent.quantity * order.intent.details.price * (1 + self._fee_rate)
                     for order in working if order.intent.side is Side.BUY and order.intent.details is not None),
                    Decimal(0),
                )
                cost = intent.quantity * details.price * (1 + self._fee_rate)
                return cost <= self._state.cash - reserved
        if intent.side is not Side.SELL:
            raise ValueError("invalid paper side")
        if details.order_type is OrderType.REPLAY_RESEARCH_EXIT:
            if self._replay_exit_policy is None or details.price <= 0:
                raise ValueError("research exit order requires replay policy")
        if details.order_type not in {
            OrderType.LIMIT, OrderType.FUNARI_MORNING, OrderType.FUNARI_AFTERNOON,
            OrderType.CLOSE_MORNING, OrderType.CLOSE_AFTERNOON,
            OrderType.REPLAY_RESEARCH_EXIT,
        }:
            raise ValueError("invalid paper sell")
        if details.order_type in {OrderType.CLOSE_MORNING, OrderType.CLOSE_AFTERNOON}:
            if details.price != 0:
                raise ValueError("invalid paper close price")
        elif details.price <= 0:
            raise ValueError("invalid paper limit price")
        position = next((p for p in self._state.positions if p.symbol == intent.symbol), None)
        reserved = sum(order.intent.quantity for order in working
                       if order.intent.side is Side.SELL and order.intent.symbol == intent.symbol)
        return position is not None and intent.quantity <= position.quantity - reserved

    def cancel(self, order_id: str) -> None:
        found = False
        orders = []
        for order in self._state.orders:
            if order.order_id == order_id:
                if order.status is not OrderStatus.WORKING:
                    raise ValueError("paper order is not working")
                if order.intent.symbol in self._state.manual_symbols or any(
                    symbol == order.intent.symbol for symbol, _ in self._state.unverified_action_days
                ):
                    raise ValueError("paper symbol requires manual intervention")
                order = replace(order, status=OrderStatus.CANCELLED)
                found = True
            orders.append(order)
        if not found:
            raise ValueError("paper order not found")
        self._state = replace(self._state, orders=tuple(orders))

    def prepare_day(
        self, *, day: date, bars: Mapping[str, DailyBar], tick_groups: Mapping[str, TickGroup],
        price_limits: Mapping[str, tuple[Decimal, Decimal]],
        manual_symbols: frozenset[str] = frozenset(),
    ) -> frozenset[str]:
        """寄付前に権利落ちを反映し、既存注文を失効させる。"""
        previous = self._state
        updated = prepare_paper_day(
            previous, day=day, bars=bars, tick_groups=tick_groups, price_limits=price_limits,
            manual_symbols=manual_symbols,
        )
        approximated = updated.approximated_actions - previous.approximated_actions
        affected = {position.trade_id for position in previous.positions
                    if position.trade_id is not None and (position.symbol, day) in approximated}
        updated = replace(
            updated,
            trades=tuple(
                replace(
                    trade,
                    unmanaged_days=trade.unmanaged_days | {day}
                    if trade.closed_on is None and trade.symbol in updated.manual_symbols
                    else trade.unmanaged_days,
                    factor_approximated=trade.factor_approximated or trade.trade_id in affected,
                )
                for trade in updated.trades
            ),
        )
        self._commit_account(updated)
        return self._state.manual_symbols

    def record_missed_day(self, day: date) -> None:
        self._state = replace(self._state, missed_days=self._state.missed_days | {day})

    def recover_shadow_day(
        self, *, trade_id: str, bar: DailyBar, business_days: Sequence[date],
        tick_group: TickGroup, price_limits: tuple[Decimal, Decimal],
    ) -> None:
        self._state = recover_paper_shadow_day(
            self._state, trade_id=trade_id, bar=bar, business_days=business_days,
            tick_group=tick_group, price_limits=price_limits, fee_rate=self._fee_rate,
        )

    def simulate(
        self, *, stage: PaperStage, day: date, bars: Mapping[str, DailyBar],
        business_days: Sequence[date], tick_groups: Mapping[str, TickGroup],
        price_limits: Mapping[str, tuple[Decimal, Decimal]] | None = None,
        allow_d1_take_profit: bool = True,
        allow_d10_morning_take_profit: bool = True,
    ) -> None:
        if not isinstance(stage, PaperStage):
            raise ValueError("invalid simulation stage")
        key = (day, stage)
        if key in self._state.processed_stages:
            return
        if day not in self._state.prepared_days:
            raise ValueError("paper day is not prepared")
        if (
            stage is PaperStage.INTRADAY and (day, PaperStage.OPEN) not in self._state.processed_stages
        ) or (
            stage is PaperStage.CLOSE and (day, PaperStage.INTRADAY) not in self._state.processed_stages
        ):
            raise ValueError("paper simulation stages out of order")
        positions = {position.symbol: position for position in self._state.positions}
        expected_replay_exits: dict[str, Fill] = {}
        if self._replay_exit_policy is not None:
            for position in positions.values():
                bar = bars.get(position.symbol)
                if bar is None or bar.code != position.symbol or bar.date != day:
                    raise ValueError("research exit lacks a daily bar")
                active = [
                    order for order in self._state.orders
                    if order.status is OrderStatus.WORKING and order.intent.side is Side.SELL
                    and order.intent.symbol == position.symbol and order.intent.details is not None
                    and order.intent.details.order_type is OrderType.REPLAY_RESEARCH_EXIT
                    and order.intent.details.target_day <= day <= order.intent.details.expires_on
                    and order.intent.quantity == position.quantity
                ]
                if len(active) != 1:
                    raise ValueError("research exit requires an active sell order")
                fill = self._replay_exit_policy(position, bar, stage, day, business_days)
                if fill is not None:
                    expected_replay_exits[position.symbol] = fill
        executed_replay_exits: set[str] = set()
        orders = list(self._state.orders)
        shadow_positions = list(self._state.shadow_positions)
        trades = self._state.trades
        cash = self._state.cash
        for index, order in enumerate(orders):
            details = order.intent.details
            if order.status is not OrderStatus.WORKING or details is None or day < details.target_day:
                continue
            if any(symbol == order.intent.symbol for symbol, _ in self._state.unverified_action_days):
                continue
            if day > details.expires_on:
                orders[index] = replace(order, status=OrderStatus.EXPIRED)
                continue
            bar = bars.get(order.intent.symbol)
            if bar is None or bar.date != day or bar.code != order.intent.symbol:
                raise ValueError("missing or mismatched paper daily bar")
            if bar.adj_factor is None and bar.close is not None:
                raise ValueError("paper adjustment factor is missing")
            if bar.adj_factor is not None and (not bar.adj_factor.is_finite() or bar.adj_factor <= 0):
                raise ValueError("invalid paper adjustment factor")
            if self._replay_exit_policy is not None and order.intent.side is Side.SELL:
                if details.order_type is not OrderType.REPLAY_RESEARCH_EXIT:
                    raise ValueError("research exit requires a simulated order")
                fill = expected_replay_exits.get(order.intent.symbol)
                if fill is not None and (
                    order.intent.symbol in executed_replay_exits or fill.quantity != order.intent.quantity
                ):
                    raise ValueError("research exit does not match the paper order")
            else:
                fill = calculate_paper_fill(
                    order, positions.get(order.intent.symbol), bar, stage, day, business_days,
                    allow_d1_take_profit=allow_d1_take_profit,
                    allow_d10_morning_take_profit=allow_d10_morning_take_profit,
                )
            if fill is not None:
                previous_position = positions.get(order.intent.symbol)
                cash = apply_paper_fill(cash, positions, order, fill, day, self._fee_rate, tick_groups)
                if order.intent.side is Side.BUY:
                    position = positions[order.intent.symbol]
                    with localcontext(EXACT_DECIMAL_CONTEXT):
                        cost = fill.price * fill.quantity * (1 + self._fee_rate)
                    shadow_positions.append(ShadowPosition(
                        order.intent.intent_id, position.symbol, day, fill.quantity,
                        fill.price, position.target_price, cost,
                    ))
                    trades += (PaperTrade(order.intent.intent_id, position.symbol, day, cost),)
                elif previous_position is not None:
                    trades = record_paper_exit(
                        trades, previous_position, fill, day=day, stage=stage, fee_rate=self._fee_rate,
                        business_days=business_days,
                    )
                    if self._replay_exit_policy is not None:
                        executed_replay_exits.add(order.intent.symbol)
                orders[index] = replace(
                    order, status=OrderStatus.FILLED, fill_price=fill.price, fill_day=day, fill_stage=stage,
                )
            elif order.intent.side is Side.BUY and stage is PaperStage.OPEN:
                orders[index] = replace(order, status=OrderStatus.EXPIRED)
            elif stage is PaperStage.CLOSE and day == details.expires_on:
                orders[index] = replace(order, status=OrderStatus.EXPIRED)
        if executed_replay_exits != set(expected_replay_exits):
            raise ValueError("research exit was not executed as planned")
        if cash < 0:
            raise ValueError("paper cash became negative")
        fractions = self._state.pending_fractions
        if stage is PaperStage.CLOSE:
            with localcontext(EXACT_DECIMAL_CONTEXT):
                cash += sum((fraction.cash for fraction in fractions if fraction.day == day), Decimal(0))
            trades = settle_paper_trade_fractions(trades, fractions, day)
            if day in self._state.missed_days or any(day in trade.unmanaged_days for trade in trades):
                trades = mark_missed_exit_opportunities(
                    trades, tuple(positions.values()), day=day, bars=bars, price_limits=price_limits or {},
                    business_days=business_days, allow_d1_take_profit=allow_d1_take_profit,
                    allow_d10_morning_take_profit=allow_d10_morning_take_profit,
                    missed_all=day in self._state.missed_days,
                    manual_symbols=self._state.manual_symbols,
                )
            fractions = tuple(fraction for fraction in fractions if fraction.day != day)
        updated = replace(
            self._state, cash=cash, positions=tuple(positions.values()), orders=tuple(orders),
            pending_fractions=fractions, processed_stages=self._state.processed_stages | {key},
            shadow_positions=tuple(shadow_positions), trades=trades,
        )
        if stage is PaperStage.CLOSE:
            updated = advance_paper_shadows(
                updated, day=day, bars=bars, business_days=business_days, tick_groups=tick_groups,
                price_limits=price_limits or {}, fee_rate=self._fee_rate,
            )
        self._commit_account(updated)
