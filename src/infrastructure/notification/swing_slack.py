"""F2 adapter for the shared Slack transport."""

from src.application.swing.notification_service import Channel
from src.infrastructure.notification import slack_notify


class SwingSlackSender:
    def send(self, channel: Channel, message: str) -> bool:
        senders = {
            Channel.DAILY: slack_notify.notify_daily,
            Channel.CRITICAL: slack_notify.notify_critical,
            Channel.ANALYSIS: slack_notify.notify_analysis,
        }
        return senders[channel](message)
