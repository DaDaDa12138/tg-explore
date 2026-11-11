"""The log file on the data volume: written, rotated by size, replaced on restart."""
from __future__ import annotations

import logging

import pytest
from app.obs import logfile


@pytest.fixture(autouse=True)
def clean_handlers():
    yield
    logfile.detach()


def _write(message: str) -> None:
    logger = logging.getLogger("app.test.logfile")
    logger.setLevel(logging.INFO)
    logger.info(message)


def test_the_log_lands_under_the_data_directory(tmp_path):
    target = logfile.install(tmp_path)
    assert target == tmp_path / "logs" / "tgcopy.log"
    _write("first line")
    assert "first line" in target.read_text(encoding="utf-8")


def test_installing_twice_does_not_double_every_line(tmp_path):
    logfile.install(tmp_path)
    target = logfile.install(tmp_path)
    _write("only once")
    assert target is not None
    assert target.read_text(encoding="utf-8").count("only once") == 1


def test_a_new_data_directory_replaces_the_old_file(tmp_path):
    first = logfile.install(tmp_path / "a")
    _write("into a")
    second = logfile.install(tmp_path / "b")
    _write("into b")
    assert first is not None and second is not None
    assert "into a" in first.read_text(encoding="utf-8")
    assert "into b" not in first.read_text(encoding="utf-8")
    assert "into b" in second.read_text(encoding="utf-8")


def test_a_volume_that_refuses_the_file_does_not_stop_start_up(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(logfile, "RotatingFileHandler", boom)
    assert logfile.install(tmp_path) is None
    _write("the app keeps logging to the console")
