import logging

import pytest
from prometheus_client import REGISTRY, generate_latest

from app.monitoring import error_log_handler
from app.monitoring.error_log_handler import ErrorLogHandler, install_error_log_handler


def total_errors() -> float:
    return REGISTRY.get_sample_value("twiga_log_errors_total")


def errors_for(logger_name: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "twiga_log_errors_by_logger_total", {"logger": logger_name}
        )
        or 0
    )


def counting_handlers(logger: logging.Logger) -> list[logging.Handler]:
    return [h for h in logger.handlers if isinstance(h, ErrorLogHandler)]


@pytest.fixture
def uvicorn_logger():
    """Restore the uvicorn logger, which is shared by the whole process."""
    logger = logging.getLogger("uvicorn")
    handlers, propagate = logger.handlers[:], logger.propagate
    logger.handlers.clear()
    yield logger
    logger.handlers[:], logger.propagate = handlers, propagate


def test_app_startup_attaches_one_handler_to_the_root_logger():
    install_error_log_handler()

    assert len(counting_handlers(logging.getLogger())) == 1


@pytest.mark.parametrize("level", [logging.ERROR, logging.CRITICAL])
def test_errors_are_counted_in_total_and_by_logger(level):
    name = f"tests.counted.{level}"
    total = total_errors()

    logging.getLogger(name).log(level, "failed")

    assert total_errors() == total + 1
    assert errors_for(name) == 1


def test_logged_exceptions_are_counted():
    total = total_errors()

    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("tests.exception").exception("failed")

    assert total_errors() == total + 1


def test_warnings_are_not_counted():
    total = total_errors()

    logging.getLogger("tests.warning").warning("careful")

    assert total_errors() == total


def test_message_content_never_reaches_the_metrics():
    logging.getLogger("tests.privacy").error("failed for %s", "255700000001")

    assert b"255700000001" not in generate_latest()


def test_a_failing_counter_does_not_break_logging(monkeypatch, capsys):
    def fail(_: str) -> None:
        raise RuntimeError("counter failed")

    monkeypatch.setattr(error_log_handler, "record_log_error", fail)

    logging.getLogger("tests.failure").error("failed")

    assert "counter failed" in capsys.readouterr().err


@pytest.mark.parametrize("propagate", [True, False])
def test_uvicorn_errors_are_counted_once(uvicorn_logger, propagate):
    uvicorn_logger.propagate = propagate
    install_error_log_handler()
    install_error_log_handler()
    total = total_errors()

    logging.getLogger("uvicorn.error").error("Exception in ASGI application")

    assert total_errors() == total + 1
