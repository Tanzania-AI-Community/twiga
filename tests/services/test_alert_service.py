import logging
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.clients.whatsapp_client import whatsapp_client
from app.config import Environment, settings
from app.main import app
from app.services import alert_service

SECRET = "test-app-secret"
ADMINS = ["255700000001", "255700000002"]


def alert(summary="12 errors in 5 minutes", name="ErrorSpike") -> dict:
    return {
        "status": "firing",
        "labels": {"alertname": name},
        "annotations": {"summary": summary} if summary else {},
    }


def post_alert(*alerts, authorization=f"Bearer {SECRET}"):
    # Not used as a context manager, so the app's startup does not run.
    return TestClient(app).post(
        "/internal/alerts",
        # Grafana sends more fields than the ones Twiga reads.
        json={"receiver": "twiga", "status": "firing", "alerts": alerts or [alert()]},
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
    monkeypatch.setattr(alert_service, "_last_sent", {})
    return sender


@pytest.fixture
def clock(monkeypatch):
    """Set the current time, in minutes."""

    def set_minutes(minutes: float) -> None:
        monkeypatch.setattr(alert_service, "monotonic", lambda: minutes * 60)

    set_minutes(0)
    return set_minutes


def test_every_admin_receives_the_alert(send):
    assert post_alert().status_code == 200

    parameters = ["12 errors in 5 minutes", "production"]
    assert [call.args for call in send.await_args_list] == [
        (admin, "twiga_error_alert", parameters) for admin in ADMINS
    ]


def test_grouped_alerts_are_combined(send):
    post_alert(alert("A"), alert("B"))

    assert send.await_args.args[2][0] == "A; B"


def test_alert_name_is_used_when_there_is_no_summary(send):
    post_alert(alert(summary=None))

    assert send.await_args.args[2][0] == "ErrorSpike"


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


def test_an_ongoing_problem_is_sent_again_after_an_hour(send, clock):
    texts = []
    for minutes in (0, 5, 59, 60, 65, 120):
        clock(minutes)
        assert post_alert().status_code == 200
        texts.append(send.await_count // len(ADMINS))

    assert texts == [1, 1, 1, 2, 2, 3]


def test_another_kind_of_alert_is_not_held_back(send, clock):
    post_alert(alert(name="ErrorSpike"))
    post_alert(alert(name="FailedRequests"))

    assert send.await_count == 2 * len(ADMINS)


def test_an_alert_that_reached_nobody_is_tried_again(send, clock):
    send.return_value = False
    assert post_alert().status_code == 502

    send.return_value = True
    assert post_alert().status_code == 200
    assert send.await_count == 2 * len(ADMINS)
