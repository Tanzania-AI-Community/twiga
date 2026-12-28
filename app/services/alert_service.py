"""
Forwards Grafana alerts to the admins on WhatsApp.
"""

import asyncio
import logging
from time import monotonic

from app.clients.whatsapp_client import whatsapp_client
from app.config import settings
from app.models.alert_models import GrafanaAlert, GrafanaNotification
from app.monitoring.error_log_handler import uncounted_error_logs

logger = logging.getLogger(__name__)

MAX_SUMMARY_LENGTH = 500
SECONDS_BETWEEN_TEXTS = 60 * 60

# When each alert was last sent. A restart forgets this, which at worst repeats a text.
_last_sent: dict[str, float] = {}


async def notify_admins(notification: GrafanaNotification) -> bool:
    """
    Send an alert to every admin, at most once an hour for each kind of alert.
    Returns False only if nobody could be reached.
    """
    recipients = settings.admin_alert_recipients
    if not recipients:
        logger.warning("Alert not sent: ADMIN_ALERT_NUMBERS is empty")
        return True

    alerts = [alert for alert in notification.alerts if _is_due(alert)]
    if not alerts:
        logger.info("Alert not sent: admins were already told in the last hour")
        return True

    # A failed alert must not count as an error, or alerts would trigger each other.
    with uncounted_error_logs():
        results = await asyncio.gather(
            *(
                whatsapp_client.send_text_template_message(
                    recipient,
                    settings.alert_template_id,
                    _template_parameters(alerts),
                )
                for recipient in recipients
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Unexpected alert error: {type(result).__name__}")

    sent = results.count(True)
    if sent:
        _last_sent.update((alert.name, monotonic()) for alert in alerts)
    logger.info(f"Alert accepted for {sent} of {len(recipients)} admins")
    return sent > 0


def _is_due(alert: GrafanaAlert) -> bool:
    last_sent = _last_sent.get(alert.name)
    return last_sent is None or monotonic() - last_sent >= SECONDS_BETWEEN_TEXTS


def _template_parameters(alerts: list[GrafanaAlert]) -> list[str]:
    """The template's variables in order: summary and environment."""
    summary = "; ".join(dict.fromkeys(alert.summary for alert in alerts))
    return [summary[:MAX_SUMMARY_LENGTH], settings.environment.value]
