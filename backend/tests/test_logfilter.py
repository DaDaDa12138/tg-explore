"""Tests for the log filter that counts dropped sockets instead of printing them."""
from __future__ import annotations

import logging

from app.obs import logfilter

TRANSPORT = "telethon.network.connection.connection"


def _sink():
    records: list[str] = []

    class Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = Sink()
    handler.setLevel(logging.INFO)
    logfilter.install(handler)
    logger = logging.getLogger(TRANSPORT)
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.propagate = False
    return logger, handler, records


def test_a_dropped_socket_is_counted_not_written():
    logfilter.take()
    logger, handler, records = _sink()
    try:
        logger.warning("Server closed the connection: 0 bytes read on a total of 8 expected bytes")
        assert records == []
        assert logfilter.take() == 1
    finally:
        logger.removeHandler(handler)
        logger.propagate = True


def test_a_warning_about_something_else_still_gets_through():
    logfilter.take()
    logger, handler, records = _sink()
    try:
        logger.warning("Server closed the connection: 0 bytes read on a total of 8 expected bytes")
        logger.warning("Got a response for a different request")
        assert records == ["Got a response for a different request"]
        assert logfilter.take() == 1
    finally:
        logger.removeHandler(handler)
        logger.propagate = True


def test_another_logger_keeps_its_warnings():
    logfilter.take()
    logger, handler, records = _sink()
    other = logging.getLogger("app.pipeline.deliver")
    other.setLevel(logging.DEBUG)
    other.addHandler(handler)
    other.propagate = False
    try:
        other.warning("Server closed the connection: 0 bytes read")
        assert records == ["Server closed the connection: 0 bytes read"]
        assert logfilter.take() == 0
    finally:
        other.removeHandler(handler)
        other.propagate = True
        logger.removeHandler(handler)
        logger.propagate = True


def test_info_lines_are_never_dropped():
    logfilter.take()
    logger, handler, records = _sink()
    try:
        logger.info("Disconnected")
        assert records == ["Disconnected"]
        assert logfilter.take() == 0
    finally:
        logger.removeHandler(handler)
        logger.propagate = True


def test_installing_the_same_filter_twice_counts_once():
    logfilter.take()
    logger, handler, records = _sink()
    logfilter.install(handler)
    try:
        logger.warning("Disconnected")
        assert records == []
        assert logfilter.take() == 1
    finally:
        logger.removeHandler(handler)
        logger.propagate = True


def _access(path: str, name: str = "uvicorn.access") -> logging.LogRecord:
    return logging.LogRecord(
        name,
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", path, "1.1", 200),
        None,
    )


def test_the_health_check_access_line_is_dropped():
    noise = logfilter.HealthCheckNoise()

    assert noise.filter(_access("/healthz")) is False
    assert noise.filter(_access("/healthz?probe=1")) is False


def test_other_access_lines_are_kept():
    noise = logfilter.HealthCheckNoise()

    assert noise.filter(_access("/api/stats")) is True
    assert noise.filter(_access("/metrics")) is True
    assert noise.filter(_access("/healthz", name="app.other")) is True


def test_install_access_is_idempotent():
    logger = logging.getLogger("uvicorn.access")
    before = list(logger.filters)
    try:
        logfilter.install_access()
        logfilter.install_access()
        assert logger.filters.count(logfilter._access_filter) == 1
    finally:
        logger.filters = before
