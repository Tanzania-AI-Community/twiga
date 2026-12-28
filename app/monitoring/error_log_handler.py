"""
Counts error logs as Prometheus metrics so that spikes can trigger an alert.
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar

from app.monitoring.metrics import record_log_error

_uncounted = ContextVar("uncounted_error_logs", default=False)


@contextmanager
def uncounted_error_logs():
    """Keep error logs in this asynchronous context out of the metrics."""
    token = _uncounted.set(True)
    try:
        yield
    finally:
        _uncounted.reset(token)


class ErrorLogHandler(logging.Handler):
    """Count logs at ERROR level or above without reading their content."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        if _uncounted.get():
            return
        try:
            # Only the logger name: messages can contain user data.
            record_log_error(record.name)
        except Exception:
            # Reports to stderr, never through logging, so it cannot recurse.
            self.handleError(record)


def install_error_log_handler() -> None:
    """Attach the handler to every logger that error logs end up in."""
    _attach(logging.getLogger())

    # Uvicorn logs unhandled exceptions but does not pass them to the root logger.
    uvicorn_logger = logging.getLogger("uvicorn")
    if not uvicorn_logger.propagate:
        _attach(uvicorn_logger)


def _attach(logger: logging.Logger) -> None:
    if not any(isinstance(h, ErrorLogHandler) for h in logger.handlers):
        logger.addHandler(ErrorLogHandler())
