"""F2 adapter for the shared Slack transport."""

from src.infrastructure.notification import slack_notify


class SwingSlackSender:
    def send(self, channel: str, message: str) -> bool:
        senders = {
            "daily": slack_notify.notify_daily,
            "critical": slack_notify.notify_critical,
            "analysis": slack_notify.notify_analysis,
        }
        channel_name = channel.value if hasattr(channel, "value") else str(channel)
        if channel_name not in senders:
            raise ValueError("invalid notification channel")
        return senders[channel_name](message)
