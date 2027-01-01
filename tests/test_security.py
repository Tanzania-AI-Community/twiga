import hashlib
import hmac
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.config import settings
from app.security import flows_signature_required, signature_required

APP_SECRET = "test-app-secret"
BODY = b'{"entry": []}'


@pytest.fixture(autouse=True)
def app_secret(monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", SecretStr(APP_SECRET))
    monkeypatch.setattr(settings, "mock_whatsapp", False)


def request_signed_with(secret: str) -> MagicMock:
    signature = hmac.new(secret.encode(), BODY, hashlib.sha256).hexdigest()
    return MagicMock(
        headers={"X-Hub-Signature-256": f"sha256={signature}"},
        body=AsyncMock(return_value=BODY),
    )


def signature_failures() -> float:
    return REGISTRY.get_sample_value("twiga_webhook_signature_failures_total")


def logged_errors() -> float:
    return REGISTRY.get_sample_value("twiga_log_errors_total")


@pytest.mark.parametrize(
    "check, status_code", [(signature_required, 403), (flows_signature_required, 432)]
)
async def test_bad_signature_is_rejected_and_counted_separately(check, status_code):
    failures, errors = signature_failures(), logged_errors()

    with pytest.raises(HTTPException) as exc_info:
        await check(request_signed_with("wrong-secret"))

    assert exc_info.value.status_code == status_code
    assert signature_failures() == failures + 1
    assert logged_errors() == errors


@pytest.mark.parametrize("check", [signature_required, flows_signature_required])
async def test_valid_signature_is_accepted_and_not_counted(check):
    failures = signature_failures()

    await check(request_signed_with(APP_SECRET))

    assert signature_failures() == failures


@pytest.mark.parametrize("check", [signature_required, flows_signature_required])
@pytest.mark.parametrize(
    "signature, body", [("sha256=\u00e9", BODY), ("sha256=bad", b"\xff"), ("", BODY)]
)
async def test_malformed_requests_are_rejected_and_not_a_crash(check, signature, body):
    failures = signature_failures()
    request = MagicMock(
        headers={"X-Hub-Signature-256": signature}, body=AsyncMock(return_value=body)
    )

    with pytest.raises(HTTPException):
        await check(request)

    assert signature_failures() == failures + 1
