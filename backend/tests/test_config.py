"""Configuration parsing: env formats that operators actually type."""
import pytest
from app.config import Settings
from pydantic import ValidationError


def _settings(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def test_per_account_rate_accepts_fraction(monkeypatch):
    s = _settings(monkeypatch, PER_ACCOUNT_RATE="20/60")
    assert abs(s.per_account_rate - 20 / 60) < 1e-9


def test_per_account_rate_accepts_float(monkeypatch):
    s = _settings(monkeypatch, PER_ACCOUNT_RATE="0.25")
    assert s.per_account_rate == 0.25


def test_public_api_id_is_refused(monkeypatch):
    with pytest.raises(ValidationError, match="公开流传"):
        _settings(monkeypatch, TELEGRAM_API_ID="2934000")


def test_a_custom_api_id_is_accepted(monkeypatch):
    s = _settings(monkeypatch, TELEGRAM_API_ID="1234567")
    assert s.uses_public_api is False


def test_api_credentials_have_no_default(monkeypatch):
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_API_HASH", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_an_empty_api_hash_is_refused(monkeypatch):
    with pytest.raises(ValidationError, match="TELEGRAM_API_HASH"):
        _settings(monkeypatch, TELEGRAM_API_HASH="   ")


def test_db_url_defaults_to_sqlite_in_data_dir(monkeypatch):
    s = _settings(monkeypatch, DATA_DIR="/tmp/tgcopy-cfg")
    assert s.db_url.startswith("sqlite+aiosqlite:////tmp/tgcopy-cfg")
