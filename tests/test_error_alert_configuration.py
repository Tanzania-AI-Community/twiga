from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI

from app.config import Environment, Settings, settings
from app.main import lifespan

REQUIRED = {
    "META_API_VERSION": "v22.0",
    "META_APP_ID": "test",
    "META_APP_SECRET": "test",
    "WHATSAPP_CLOUD_NUMBER_ID": "test",
    "WHATSAPP_VERIFY_TOKEN": "test",
    "WHATSAPP_API_TOKEN": "test",
    "DATABASE_URL": "postgresql+asyncpg://test:test@127.0.0.1/test",
}


@pytest.fixture
def load_settings(monkeypatch):
    """Load settings from environment variables, as the deployed app does."""

    def load(**env: str) -> Settings:
        monkeypatch.delenv("ADMIN_ALERT_NUMBERS", raising=False)
        monkeypatch.setenv("MOCK_WHATSAPP", "False")
        for name, value in (REQUIRED | env).items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return load


def test_alerts_have_no_recipients_by_default(load_settings):
    assert load_settings().admin_alert_recipients == []


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", []),
        (" , ", []),
        ("not-a-number", []),
        ("255700000001", ["255700000001"]),
        ("255700000001, 255700000002,", ["255700000001", "255700000002"]),
        ("+255 700-000-001,255700000001", ["255700000001"]),
    ],
)
def test_admin_numbers_are_read_from_the_environment(load_settings, value, expected):
    config = load_settings(ADMIN_ALERT_NUMBERS=value)

    assert config.admin_alert_recipients == expected


@pytest.mark.parametrize(
    "environment, numbers, warns",
    [
        (Environment.PRODUCTION, "", True),
        (Environment.PRODUCTION, "255700000001", False),
        (Environment.LOCAL, "", False),
    ],
)
async def test_startup_warns_when_production_has_no_admins(
    monkeypatch, environment, numbers, warns
):
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "admin_alert_numbers", numbers)
    monkeypatch.setattr(settings, "mock_whatsapp", False)

    with (
        patch("app.main.init_db", AsyncMock()),
        patch("app.main.db_engine", AsyncMock()),
        patch("app.main.init_redis", AsyncMock()),
        patch("app.main.disconnect_redis", AsyncMock()),
        patch("app.main.logger") as logger,
    ):
        async with lifespan(FastAPI()):
            pass

    warnings = [call.args[0] for call in logger.warning.call_args_list]
    assert any("ADMIN_ALERT_NUMBERS" in message for message in warnings) == warns
