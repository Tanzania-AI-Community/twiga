"""
This module contains the security logic for our webhook.
"""

import hashlib
import hmac
import logging

from fastapi import HTTPException, Request

from app.config import settings
from app.monitoring.metrics import record_webhook_signature_failure

logger = logging.getLogger(__name__)


def validate_signature(payload: bytes, signature: str) -> bool:
    # Use the meta app secret to hash the payload
    expected_signature = hmac.new(
        bytes(settings.meta_app_secret.get_secret_value(), "utf-8"),
        msg=payload,
        digestmod=hashlib.sha256,
    ).hexdigest()

    # Compare bytes: compare_digest raises on non-ASCII strings
    return hmac.compare_digest(expected_signature.encode(), signature.encode())


# Dependency to ensure that incoming requests to our webhook are valid and signed with the correct signature.
async def signature_required(request: Request) -> None:
    if settings.mock_whatsapp:
        logger.debug("Skipping signature verification because mock WhatsApp is enabled")
        return

    signature = request.headers.get("X-Hub-Signature-256", "")[7:]  # Removing 'sha256='
    payload = await request.body()

    if not validate_signature(payload, signature):
        # Alerted on through its own metric, so it is not logged as an error.
        record_webhook_signature_failure()
        logger.warning("Signature verification failed!")
        raise HTTPException(status_code=403, detail="Invalid signature")


# Dependency to ensure that incoming requests to our flows webhook are signed with the correct signature.
async def flows_signature_required(request: Request) -> None:
    if settings.mock_whatsapp:
        logger.debug(
            "Skipping business signature verification because mock WhatsApp is enabled"
        )
        return

    signature = request.headers.get("X-Hub-Signature-256", "")[7:]  # Removing 'sha256='
    payload = await request.body()

    if not validate_signature(payload, signature):
        record_webhook_signature_failure()
        logger.warning("Business signature verification failed!")
        # NOTE : We are using a custom status code here, 432. And user will see A generic error on the client.
        raise HTTPException(status_code=432, detail="Invalid business signature")


# Dependency to ensure that alerts come from Grafana, which shares our Meta app secret.
async def alert_secret_required(request: Request) -> None:
    secret = settings.meta_app_secret.get_secret_value()
    authorization = request.headers.get("Authorization", "")

    if not secret or not hmac.compare_digest(
        f"Bearer {secret}".encode(), authorization.encode()
    ):
        logger.warning("Rejected an alert request with an invalid secret")
        raise HTTPException(status_code=401, detail="Invalid secret")
