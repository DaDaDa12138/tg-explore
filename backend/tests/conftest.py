"""Shared pytest fixtures: isolated data dirs, databases and an API client."""
from __future__ import annotations

import os
import tempfile

_BOOTSTRAP_DIR = tempfile.mkdtemp(prefix="tgcopy-tests-")
os.environ.setdefault("DATA_DIR", _BOOTSTRAP_DIR)
os.environ.setdefault("SECRET_KEY", "unit-test-secret")
# Deliberately not a real application: tests must never depend on (or leak) one.
os.environ.setdefault("TELEGRAM_API_ID", "1000001")
os.environ.setdefault("TELEGRAM_API_HASH", "0123456789abcdef0123456789abcdef")

import pytest
from app.config import Settings
from app.db.session import Database


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path, secret_key="unit-test-secret")


@pytest.fixture
async def db(settings: Settings):
    database = Database(settings.db_url)
    await database.migrate()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
def client(settings: Settings):
    from app.main import create_app
    from fastapi.testclient import TestClient

    application = create_app(settings)
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture
def admin(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text
    return client.cookies.get("tgc_csrf")
