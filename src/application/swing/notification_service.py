"""Notification orchestration independent of the F2 trading state."""

from dataclasses import dataclass, field
from copy import deepcopy
from datetime import date
from enum import StrEnum
import logging
from typing import Protocol

from src.application.swing.notification_format import (
    CriticalReason, DailySummary, FillKind, HumanAction, Mode, StopStage, WeeklySummary,
    format_critical, format_daily, format_fill, format_human_action, format_weekly,
)

logger = logging.getLogger(__name__)
MAX_FILL_ID_LENGTH = 128


class Channel(StrEnum):
    DAILY = "daily"
    CRITICAL = "critical"
    ANALYSIS = "analysis"


class DeliveryResult(StrEnum):
    SENT = "SENT"
    SUPPRESSED = "SUPPRESSED"
    FAILED = "FAILED"
    RESOLVED = "RESOLVED"


@dataclass
class NotificationState:
    active_critical: dict[CriticalReason, tuple[Mode, StopStage]] = field(default_factory=dict)
    failed_notifications: int = 0
    last_daily: date | None = None
    last_weekly: date | None = None
    sent_fills: tuple[str, ...] = ()


class NotificationStatePort(Protocol):
    """Durably store notification-only state; caller serializes access across processes."""

    def load(self) -> NotificationState: ...

    def save(self, state: NotificationState) -> None: ...


class NotificationSenderPort(Protocol):
    def send(self, channel: Channel, message: str) -> bool: ...


class SwingNotificationService:
    def __init__(self, sender: NotificationSenderPort, state: NotificationStatePort):
        self._sender = sender
        self._state = state

    def _load(self) -> NotificationState | None:
        try:
            state = self._state.load()
            return NotificationState(
                dict(state.active_critical), state.failed_notifications, state.last_daily,
                state.last_weekly, tuple(state.sent_fills),
            )
        except Exception:
            logger.error("F2 notification state load failed: NOTIFICATION_STATE_FAILED")
            return None

    def _save(self, state: NotificationState) -> bool:
        try:
            self._state.save(state)
            return True
        except Exception:
            logger.error("F2 notification state save failed: NOTIFICATION_STATE_FAILED")
            return False

    def _send(self, channel: Channel, message: str, state: NotificationState) -> bool:
        try:
            sent = self._sender.send(channel, message)
        except Exception:
            sent = False
        if sent is not True:
            logger.error("F2 notification failed: NOTIFICATION_SEND_FAILED channel=%s", channel.value)
            state.failed_notifications += 1
            self._save(state)
            return False
        return True

    def _send_critical(self, message: str, state: NotificationState) -> bool:
        sent = False
        for _ in range(2):
            try:
                sent = self._sender.send(Channel.CRITICAL, message)
            except Exception:
                sent = False
            if sent is True:
                return True
        logger.error("F2 notification failed: NOTIFICATION_SEND_FAILED channel=critical")
        state.failed_notifications += 1
        self._save(state)
        return False

    def daily(self, summary: DailySummary, *, evening_final: bool) -> DeliveryResult:
        if type(evening_final) is not bool:
            raise ValueError("invalid evening final flag")
        if not evening_final:
            return DeliveryResult.SUPPRESSED
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        if state.last_daily == summary.day:
            return DeliveryResult.SUPPRESSED
        if not self._send(Channel.DAILY, format_daily(summary, state.failed_notifications), state):
            return DeliveryResult.FAILED
        state.failed_notifications = 0
        state.last_daily = summary.day
        return DeliveryResult.SENT if self._save(state) else DeliveryResult.FAILED

    def fill(self, kind: FillKind, *, partial: bool, mode: Mode, stop: StopStage,
             slots_used: int, slots_total: int, fill_id: str) -> DeliveryResult:
        message = format_fill(kind, partial, mode, stop, slots_used, slots_total)
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        if not isinstance(fill_id, str) or not fill_id or len(fill_id) > MAX_FILL_ID_LENGTH:
            raise ValueError("invalid fill id")
        if fill_id in state.sent_fills:
            return DeliveryResult.SUPPRESSED
        sent = self._send(Channel.DAILY, message, state)
        if sent is not True:
            return DeliveryResult.FAILED
        state.sent_fills = state.sent_fills + (fill_id,)
        return DeliveryResult.SENT if self._save(state) else DeliveryResult.FAILED

    def human_action(self, action: HumanAction, *, mode: Mode, stop: StopStage) -> DeliveryResult:
        return self._ordinary(Channel.DAILY, format_human_action(action, mode, stop))

    def weekly(self, summary: WeeklySummary) -> DeliveryResult:
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        if state.last_weekly == summary.day:
            return DeliveryResult.SUPPRESSED
        if not self._send(Channel.ANALYSIS, format_weekly(summary), state):
            return DeliveryResult.FAILED
        state.last_weekly = summary.day
        return DeliveryResult.SENT if self._save(state) else DeliveryResult.FAILED

    def _ordinary(self, channel: Channel, message: str) -> DeliveryResult:
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        return DeliveryResult.SENT if self._send(channel, message, state) else DeliveryResult.FAILED

    def critical(self, reason: CriticalReason, *, mode: Mode, stop: StopStage,
                 final: bool = True, lock_skips: int = 0, slot: int | None = None) -> DeliveryResult:
        message = format_critical(reason, mode, stop, slot)
        if type(final) is not bool or type(lock_skips) is not int or lock_skips < 0:
            raise ValueError("invalid critical event")
        if not final or (reason is CriticalReason.LOCK_SKIPPED and lock_skips < 2):
            return DeliveryResult.SUPPRESSED
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        if state.active_critical.get(reason) == (mode, stop):
            return DeliveryResult.SUPPRESSED
        if not self._send_critical(message, state):
            return DeliveryResult.FAILED
        state.active_critical[reason] = (mode, stop)
        return DeliveryResult.SENT if self._save(state) else DeliveryResult.FAILED

    def resolve(self, reason: CriticalReason) -> DeliveryResult:
        if not isinstance(reason, CriticalReason):
            raise ValueError("invalid critical reason")
        state = self._load()
        if state is None:
            return DeliveryResult.FAILED
        if reason not in state.active_critical:
            return DeliveryResult.SUPPRESSED
        resolved = deepcopy(state)
        del resolved.active_critical[reason]
        if not self._save(resolved):
            return DeliveryResult.FAILED
        return DeliveryResult.RESOLVED
