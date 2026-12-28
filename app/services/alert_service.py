"""
Forwards Grafana alerts to the admins on WhatsApp.
"""

import asyncio
import logging

from app.clients.whatsapp_client import whatsapp_client
from app.config import settings
from app.models.alert_models import GrafanaNotification
from app.monitoring.error_log_handler import uncounted_error_logs

logger = logging.getLogger(__name__)

MAX_SUMMARY_LENGTH = 500


async def notify_admins(notification: GrafanaNotification) -> bool:
    """Send an alert to every admin. Returns False only if nobody could be reached."""
    recipients = settings.admin_alert_recipients
    if not recipients:
        logger.warning("Alert not sent: ADMIN_ALERT_NUMBERS is empty")
        return True

    # A failed alert must not count as an error, or alerts would trigger each other.
    with uncounted_error_logs():
        results = await asyncio.gather(
            *(
                whatsapp_client.send_text_template_message(
                    recipient,
                    settings.alert_template_id,
                    _template_parameters(notification),
                )
                for recipient in recipients
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Unexpected alert error: {type(result).__name__}")

    sent = results.count(True)
    logger.info(f"Alert accepted for {sent} of {len(recipients)} admins")
    return sent > 0


def _template_parameters(notification: GrafanaNotification) -> list[str]:
    """The template's variables in order: status, summary and environment."""
    # A firing notification can also list alerts that have already resolved.
    summaries = dict.fromkeys(
        alert.summary
        for alert in notification.alerts
        if alert.status == notification.status
    )
    summary = "; ".join(summaries) or "unknown problem"
    return [
        notification.status,
        summary[:MAX_SUMMARY_LENGTH],
        settings.environment.value,
    ]
