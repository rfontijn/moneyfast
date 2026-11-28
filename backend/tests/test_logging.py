import json
import logging
from datetime import datetime, timedelta

import pytest

from app.core.logging import JsonFormatter, configure_logging


def test_json_formatter_omits_exception_details_and_arbitrary_secret_fields() -> None:
    error = ValueError("sensitive-value")
    record = logging.LogRecord("app.test", logging.ERROR, "", 0, "Operation failed", (), None)
    record.exc_info = (ValueError, error, None)
    record.database_password = "sensitive-value"
    record.request_id = "request-123"
    record.scan_id = "scan-123"

    formatted = JsonFormatter().format(record)
    payload = json.loads(formatted)

    assert payload["level"] == "ERROR"
    assert payload["request_id"] == "request-123"
    assert payload["scan_id"] == "scan-123"
    assert payload["error_type"] == "ValueError"
    assert datetime.fromisoformat(payload["timestamp"]).utcoffset() == timedelta(0)
    assert "sensitive-value" not in formatted


def test_configured_log_level_and_stdout_json(capsys: pytest.CaptureFixture[str]) -> None:
    loggers = [
        logging.getLogger(name)
        for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine")
    ]
    original = [(logger, logger.handlers[:], logger.level, logger.propagate) for logger in loggers]
    try:
        configure_logging("WARNING")
        logger = logging.getLogger("app.test")
        logger.info("should-not-appear")
        logger.warning("visible-event", extra={"event": "test_event"})
        output = capsys.readouterr().out
        payload = json.loads(output)
        assert payload["event"] == "test_event"
        assert payload["level"] == "WARNING"
        assert "should-not-appear" not in output
    finally:
        for logger, handlers, level, propagate in original:
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
