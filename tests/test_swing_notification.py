from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest
import requests

from src.application.swing.notification_format import (
    CriticalReason, DailySummary, DataStatus, FillKind, HumanAction, Mode, StopStage,
    WeeklySummary, format_daily,
)
from src.application.swing.notification_service import (
    Channel, DeliveryResult, NotificationState, SwingNotificationService,
)
from src.domain.swing.models import ReasonCode
from src.infrastructure.notification import slack_notify
from src.infrastructure.notification.swing_slack import SwingSlackSender


class FakeState:
    def __init__(self):
        self.value = NotificationState()

    def load(self):
        return deepcopy(self.value)

    def save(self, value):
        self.value = deepcopy(value)


class FakeSender:
    def __init__(self):
        self.messages = []
        self.ok = True

    def send(self, channel, message):
        self.messages.append((channel, message))
        return self.ok


@pytest.fixture
def setup():
    sender = FakeSender()
    state = FakeState()
    return SwingNotificationService(sender, state), sender, state


@pytest.fixture
def daily():
    return DailySummary(
        date(2026, 12, 18), Mode.PAPER, StopStage.NORMAL, 2, 3, (9, 4), 2, 1, 32,
        ((ReasonCode.SLOT_FULL, 1),), 1, 0, DataStatus.OK, date(2026, 12, 18),
    )


@pytest.mark.parametrize("status", list(DataStatus))
def test_daily_always_reports_final_evening_including_no_trade(setup, daily, status):
    service, sender, _ = setup
    daily = replace(daily, data_status=status)
    assert service.daily(daily, evening_final=False) is DeliveryResult.SUPPRESSED
    assert not sender.messages
    assert service.daily(daily, evening_final=True) is DeliveryResult.SENT
    assert service.daily(daily, evening_final=True) is DeliveryResult.SUPPRESSED
    channel, message = sender.messages[0]
    assert channel is Channel.DAILY
    assert f"日足取込: {status.value}" in message
    assert "枠 2/3" in message and "D9・D4" in message
    assert "SLOT_FULL 1件" in message and "mode=paper 停止=NORMAL" in message


@pytest.mark.parametrize("kind", list(FillKind))
@pytest.mark.parametrize("partial", [False, True])
def test_fill_is_immediate_and_daily(setup, kind, partial):
    service, sender, _ = setup
    assert service.fill(kind, partial=partial, mode=Mode.LIVE, stop=StopStage.FREEZE,
                        slots_used=2, slots_total=3, fill_id=f"{kind.value}-{partial}") is DeliveryResult.SENT
    channel, message = sender.messages[0]
    assert channel is Channel.DAILY
    assert ("部分約定" if partial else "約定") in message
    assert "mode=LIVE 停止=FREEZE" in message


@pytest.mark.parametrize("reason", list(CriticalReason))
def test_each_critical_trigger_and_deduplication(setup, reason):
    service, sender, state = setup
    args = dict(mode=Mode.PAPER, stop=StopStage.HALT_NEW_ENTRIES, lock_skips=2)
    assert service.critical(reason, final=False, **args) is DeliveryResult.SUPPRESSED
    assert service.critical(reason, **args) is DeliveryResult.SENT
    assert service.critical(reason, **args) is DeliveryResult.SUPPRESSED
    assert sender.messages[0][0] is Channel.CRITICAL
    assert reason.value in sender.messages[0][1]
    # A new service instance must respect the persisted state.
    restarted = SwingNotificationService(sender, state)
    assert restarted.critical(reason, **args) is DeliveryResult.SUPPRESSED
    assert restarted.critical(reason, **{**args, "stop": StopStage.FREEZE}) is DeliveryResult.SENT
    assert restarted.resolve(reason) is DeliveryResult.RESOLVED
    assert restarted.critical(reason, **args) is DeliveryResult.SENT


def test_resolve_save_failure_keeps_active_critical_and_blocks_recurrence(setup):
    service, sender, state = setup
    args = dict(mode=Mode.PAPER, stop=StopStage.HALT_NEW_ENTRIES)
    assert service.critical(CriticalReason.MANUAL_REQUIRED, **args) is DeliveryResult.SENT
    original_save = state.save

    def fail_save(value):
        raise OSError("private-path")

    state.save = fail_save
    assert service.resolve(CriticalReason.MANUAL_REQUIRED) is DeliveryResult.FAILED
    state.save = original_save
    assert state.value.active_critical[CriticalReason.MANUAL_REQUIRED] == (
        Mode.PAPER, StopStage.HALT_NEW_ENTRIES,
    )
    assert service.critical(CriticalReason.MANUAL_REQUIRED, **args) is DeliveryResult.SUPPRESSED


def test_lock_skip_only_after_consecutive_skips(setup):
    service, sender, _ = setup
    assert service.critical(CriticalReason.LOCK_SKIPPED, mode=Mode.PAPER,
                            stop=StopStage.NORMAL, lock_skips=1) is DeliveryResult.SUPPRESSED
    assert not sender.messages


def test_failed_send_is_recorded_and_reported_on_next_successful_daily(setup, daily, caplog):
    service, sender, state = setup
    sender.ok = False
    assert service.critical(CriticalReason.FREEZE, mode=Mode.PAPER,
                            stop=StopStage.FREEZE) is DeliveryResult.FAILED
    assert state.value.failed_notifications == 1
    assert not state.value.active_critical
    assert "NOTIFICATION_SEND_FAILED" in caplog.text
    sender.ok = True
    assert service.daily(daily, evening_final=True) is DeliveryResult.SENT
    assert "NOTIFICATION_SEND_FAILED 1件" in sender.messages[-1][1]
    assert state.value.failed_notifications == 0


def test_critical_send_retries_once_and_counts_one_failure(setup):
    service, sender, state = setup
    attempts = []

    def fail_once_then_succeed(channel, message):
        attempts.append(channel)
        return len(attempts) == 2

    sender.send = fail_once_then_succeed
    assert service.critical(CriticalReason.FREEZE, mode=Mode.PAPER,
                            stop=StopStage.FREEZE) is DeliveryResult.SENT
    assert attempts == [Channel.CRITICAL, Channel.CRITICAL]
    assert state.value.failed_notifications == 0


def test_critical_send_failed_twice_counts_one_notification_failure(setup):
    service, sender, state = setup
    sender.ok = False
    assert service.critical(CriticalReason.FREEZE, mode=Mode.PAPER,
                            stop=StopStage.FREEZE) is DeliveryResult.FAILED
    assert state.value.failed_notifications == 1


def test_failed_daily_does_not_clear_previous_failures(setup, daily):
    service, sender, state = setup
    state.value.failed_notifications = 2
    sender.ok = False
    assert service.daily(daily, evening_final=True) is DeliveryResult.FAILED
    assert state.value.failed_notifications == 3
    assert state.value.last_daily is None


def test_daily_next_day_reports_after_previous_success(setup, daily):
    service, sender, _ = setup
    assert service.daily(daily, evening_final=True) is DeliveryResult.SENT
    assert service.daily(replace(daily, day=date(2026, 12, 21)),
                         evening_final=True) is DeliveryResult.SENT
    assert len(sender.messages) == 2


def test_sender_exception_is_recorded_without_logging_exception(setup, daily, caplog):
    service, sender, state = setup

    def fail(*args):
        raise RuntimeError("private-webhook")

    sender.send = fail
    assert service.daily(daily, evening_final=True) is DeliveryResult.FAILED
    assert state.value.failed_notifications == 1
    assert "private-webhook" not in caplog.text


def test_store_failure_is_explicit_and_never_sends(setup, daily, caplog):
    service, sender, state = setup

    def fail():
        raise OSError("private-path")

    state.load = fail
    assert service.daily(daily, evening_final=True) is DeliveryResult.FAILED
    assert not sender.messages
    assert "NOTIFICATION_STATE_FAILED" in caplog.text
    assert "private-path" not in caplog.text


def test_weekly_and_human_operations(setup):
    service, sender, _ = setup
    assert service.human_action(HumanAction.CLEAR_HALT, mode=Mode.PAPER,
                                stop=StopStage.NORMAL) is DeliveryResult.SENT
    weekly = WeeklySummary(date(2026, 12, 19), Mode.PAPER, StopStage.NORMAL,
                           3, 2, 1, 6.2, ((ReasonCode.SLOT_FULL, 4),), 0)
    assert service.weekly(weekly) is DeliveryResult.SENT
    assert [channel for channel, _ in sender.messages] == [Channel.DAILY, Channel.ANALYSIS]
    assert "平均保有6.2日" in sender.messages[-1][1]
    assert service.weekly(weekly) is DeliveryResult.SUPPRESSED
    with pytest.raises(ValueError):
        service.weekly(replace(weekly, day=date(2026, 12, 18)))


def test_fill_id_prevents_duplicate_send(setup):
    service, sender, _ = setup
    args = dict(kind=FillKind.BUY, partial=False, mode=Mode.PAPER,
                stop=StopStage.NORMAL, slots_used=1, slots_total=3)
    assert service.fill(**args, fill_id="fill-001") is DeliveryResult.SENT
    assert service.fill(**args, fill_id="fill-001") is DeliveryResult.SUPPRESSED
    assert len(sender.messages) == 1


def test_fill_id_is_required(setup):
    service, _, _ = setup
    with pytest.raises(ValueError):
        service.fill(FillKind.BUY, partial=False, mode=Mode.PAPER,
                     stop=StopStage.NORMAL, slots_used=1, slots_total=3, fill_id="")


def test_fill_id_length_is_bounded(setup):
    service, _, _ = setup
    with pytest.raises(ValueError):
        service.fill(FillKind.BUY, partial=False, mode=Mode.PAPER,
                     stop=StopStage.NORMAL, slots_used=1, slots_total=3,
                     fill_id="x" * 129)


def test_sent_fill_id_is_not_evicted(setup):
    service, _, state = setup
    state.value.sent_fills = tuple(f"fill-{index}" for index in range(10001))
    evicted_candidate = state.value.sent_fills[0]
    assert service.fill(FillKind.BUY, partial=False, mode=Mode.PAPER,
                        stop=StopStage.NORMAL, slots_used=1, slots_total=3,
                        fill_id=evicted_candidate) is DeliveryResult.SUPPRESSED


def test_only_allowlisted_aggregate_data_reaches_messages(setup, daily):
    service, sender, _ = setup
    assert service.daily(daily, evening_final=True) is DeliveryResult.SENT
    assert service.fill(FillKind.BUY, partial=True, mode=Mode.PAPER, stop=StopStage.NORMAL,
                        slots_used=2, slots_total=3, fill_id="allowlist-fill") is DeliveryResult.SENT
    assert service.critical(CriticalReason.MANUAL_REQUIRED, mode=Mode.PAPER,
                            stop=StopStage.NORMAL) is DeliveryResult.SENT
    for _, message in sender.messages:
        assert "ZX90" not in message
        assert "1234.56" not in message
        assert "987654.32" not in message
    with pytest.raises(TypeError):
        DailySummary(
            date(2026, 12, 18), Mode.PAPER, StopStage.NORMAL, 2, 3, (9,), 2, 1, 32,
            ((ReasonCode.SLOT_FULL, 1),), 1, 0, DataStatus.OK, date(2026, 12, 18),
            symbol="ZX90", price=1234.56, amount=987654.32,
        )
    with pytest.raises(ValueError):
        format_daily(replace(daily, skipped=(("ZX90", 1),)), 0)
    with pytest.raises(ValueError):
        format_daily(replace(daily, holding_days=("ZX90",)), 0)


def test_adapter_uses_existing_channels(monkeypatch):
    calls = []
    for name in ("daily", "critical", "analysis"):
        monkeypatch.setattr(slack_notify, f"notify_{name}",
                            lambda message, name=name: calls.append((name, message)) or True)
    sender = SwingSlackSender()
    for channel in Channel:
        assert sender.send(channel, "safe")
    assert calls == [(channel.value, "safe") for channel in Channel]


def test_shared_transport_never_logs_webhook_or_response(monkeypatch, caplog):
    monkeypatch.setattr(slack_notify.config, "_is_test_runtime", lambda: False)

    def fail(*args, **kwargs):
        raise requests.RequestException("private-webhook private-response")

    monkeypatch.setattr(slack_notify.requests, "post", fail)
    assert not slack_notify._send_slack_notify("safe", "private-webhook", "daily")
    assert "private-webhook" not in caplog.text
    assert "private-response" not in caplog.text
    assert "RequestException" in caplog.text


def test_shared_transport_logs_only_exception_type_and_status(monkeypatch, caplog):
    monkeypatch.setattr(slack_notify.config, "_is_test_runtime", lambda: False)
    error = requests.HTTPError("private-webhook")
    error.response = type("Response", (), {"status_code": 500, "text": "private-response"})()

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(slack_notify.requests, "post", fail)
    assert not slack_notify._send_slack_notify("safe", "private-webhook", "critical")
    assert "HTTPError" in caplog.text
    assert "status=500" in caplog.text
    assert "private-webhook" not in caplog.text
    assert "private-response" not in caplog.text
