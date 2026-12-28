import json
import logging

import httpx
import pytest

from app.clients.whatsapp_client import WhatsAppClient
from app.config import settings

PHONE = "255700000001"


async def send(monkeypatch, receive, parameters=("firing", "12 errors", "production")):
    """Send a template to a fake Meta API."""
    monkeypatch.setattr(settings, "mock_whatsapp", False)
    client = WhatsAppClient()
    await client.client.aclose()
    async with httpx.AsyncClient(
        base_url=client.url, transport=httpx.MockTransport(receive)
    ) as client.client:
        return await client.send_text_template_message(
            PHONE, "twiga_error_alert", list(parameters)
        )


async def test_sends_the_parameters_in_order_without_a_header(monkeypatch):
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200)

    assert await send(monkeypatch, receive) is True

    assert requests[0].url.path.endswith("/messages")
    assert json.loads(requests[0].content) == {
        "messaging_product": "whatsapp",
        "to": PHONE,
        "type": "template",
        "template": {
            "name": "twiga_error_alert",
            "language": {"code": "en"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "firing"},
                        {"type": "text", "text": "12 errors"},
                        {"type": "text", "text": "production"},
                    ],
                }
            ],
        },
    }


async def test_removes_whitespace_that_meta_rejects(monkeypatch):
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200)

    await send(monkeypatch, receive, ["12 errors\n\tin     3 minutes"])

    template = json.loads(requests[0].content)["template"]
    text = template["components"][0]["parameters"][0]["text"]
    assert text == "12 errors in 3 minutes"


@pytest.mark.parametrize("status", [400, 401, 500])
async def test_reports_a_rejected_template(monkeypatch, caplog, status):
    assert await send(monkeypatch, lambda _: httpx.Response(status)) is False

    assert f"status {status}" in caplog.text
    assert PHONE not in caplog.text


async def test_reports_an_unreachable_api(monkeypatch, caplog):
    def fail(request):
        raise httpx.ConnectError("unreachable", request=request)

    assert await send(monkeypatch, fail) is False

    assert "ConnectError" in caplog.text


async def test_mock_mode_logs_the_message_instead_of_sending(monkeypatch, caplog):
    client = WhatsAppClient()
    monkeypatch.setattr(settings, "mock_whatsapp", True)
    caplog.set_level(logging.INFO)

    assert await client.send_text_template_message(PHONE, "alert", ["12 errors"])

    assert "12 errors" in caplog.text
