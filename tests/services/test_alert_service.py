import logging
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.clients.whatsapp_client import whatsapp_client
from app.config import Environment, settings
from app.main import app

SECRET = "test-app-secret"
ADMINS = ["255700000001", "255700000002"]


def alert(status="firing", summary="12 errors in 3 minutes") -> dict:
    return {
        "status": status,
        "labels": {"alertname": "ErrorSpike"},
        "annotations": {"summary": summary} if summary else {},
    }


def post_alert(*alerts, status="firing", authorization=f"Bearer {SECRET}"):
    # Not used as a context manager, so the app's startup does not run.
    return TestClient(app).post(
        "/internal/alerts",
        # Grafana sends more fields than the ones Twiga reads.
        json={"receiver": "twiga", "status": status, "alerts": alerts or [alert()]},
        headers={"Authorization": authorization},
    )


def logged_errors() -> float:
    return REGISTRY.get_sample_value("twiga_log_errors_total")


@pytest.fixture(autouse=True)
def send(monkeypatch) -> AsyncMock:
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(whatsapp_client, "send_text_template_message", sender)
    monkeypatch.setattr(settings, "meta_app_secret", SecretStr(SECRET))
    monkeypatch.setattr(settings, "admin_alert_numbers", ",".join(ADMINS))
    monkeypatch.setattr(settings, "alert_template_id", "twiga_error_alert")
    monkeypatch.setattr(settings, "environment", Environment.PRODUCTION)
    return sender


def test_every_admin_receives_the_alert(send):
    assert post_alert().status_code == 200

    parameters = ["firing", "12 errors in 3 minutes", "production"]
    assert [call.args for call in send.await_args_list] == [
        (admin, "twiga_error_alert", parameters) for admin in ADMINS
    ]


def test_recovery_is_sent(send):
    response = post_alert(alert("resolved", "0 errors in 3 minutes"), status="resolved")

    assert response.status_code == 200
    assert send.await_args.args[2][:2] == ["resolved", "0 errors in 3 minutes"]


def test_grouped_alerts_are_combined_without_the_resolved_ones(send):
    post_alert(alert(summary="A"), alert(summary="B"), alert("resolved", "C"))

    assert send.await_args.args[2][1] == "A; B"


def test_alert_name_is_used_when_there_is_no_summary(send):
    post_alert(alert(summary=None))

    assert send.await_args.args[2][1] == "ErrorSpike"


@pytest.mark.parametrize("authorization", ["", "Bearer wrong", SECRET, "Bearer é"])
def test_requests_without_the_secret_are_rejected(send, authorization):
    assert post_alert(authorization=authorization.encode()).status_code == 401
    send.assert_not_awaited()


def test_an_empty_app_secret_rejects_everything(monkeypatch, send):
    monkeypatch.setattr(settings, "meta_app_secret", SecretStr(""))

    assert post_alert(authorization="Bearer ").status_code == 401
    send.assert_not_awaited()


def test_no_admins_is_a_success_that_sends_nothing(monkeypatch, send):
    monkeypatch.setattr(settings, "admin_alert_numbers", "")

    assert post_alert().status_code == 200
    send.assert_not_awaited()


@pytest.mark.parametrize("failure", [False, RuntimeError("boom")])
def test_one_failed_admin_does_not_stop_the_others(send, failure):
    send.side_effect = [failure, True]

    assert post_alert().status_code == 200
    assert send.await_count == 2


def test_grafana_is_told_when_nobody_could_be_notified(send):
    send.return_value = False

    assert post_alert().status_code == 502


def test_failed_alerts_do_not_count_as_errors(send):
    async def fail(*_):
        logging.getLogger("tests.meta").error("rejected")
        raise RuntimeError("boom")

    send.side_effect = fail
    errors = logged_errors()

    assert post_alert().status_code == 502
    assert logged_errors() == errors

    logging.getLogger("tests.meta").error("a real error")
    assert logged_errors() == errors + 1
