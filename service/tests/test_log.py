import json
import logging

import pytest
import structlog

from synapse_age_gate_service.log import configure_logging


def test_json_lines(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging()
    structlog.get_logger().info("something-happened", answer=42)
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "something-happened"
    assert record["answer"] == 42
    assert record["level"] == "info"


def test_stdlib_logs_join_the_stream(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging()
    logging.getLogger("uvicorn.error").info("server started")
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "server started"
    assert record["level"] == "info"
