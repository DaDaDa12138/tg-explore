"""What happens when the stored session can never work again."""
from __future__ import annotations

import pytest
from app.db.models import STATUS_NEED_LOGIN, STATUS_ONLINE, Account
from app.obs.events import EventBus
from app.telegram import runtime as runtime_module
from app.telegram.runtime import AccountRuntime, RuntimeManager
from telethon import errors
from telethon.sessions import StringSession


class _DeadClient:
    """A client whose auth key Telegram has already killed."""

    def __init__(self, error: BaseException):
        self.error = error
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        raise self.error


class _Box:
    def decrypt(self, value: str) -> str:
        # start() feeds this into StringSession(), so it has to be a real one.
        return StringSession().save()


class _DeadOnConnectClient:
    """A key Telegram already killed fails during connect(), not afterwards."""

    def __init__(self, error: BaseException):
        self.error = error
        self.connected = False

    async def connect(self) -> None:
        raise self.error

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:  # pragma: no cover - never reached
        return True


async def _seed(db):
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000003", status=STATUS_ONLINE, session_enc="x"))


async def _status(db) -> str:
    async with db.read() as session:
        return (await session.get(Account, 1)).status


async def _last_error(db) -> str:
    async with db.read() as session:
        return (await session.get(Account, 1)).last_error or ""


@pytest.mark.parametrize(
    "error",
    [
        errors.AuthKeyDuplicatedError(request=None),
        errors.AuthKeyUnregisteredError(request=None),
        errors.SessionRevokedError(request=None),
    ],
)
async def test_a_dead_session_asks_for_a_new_login_instead_of_going_offline(
    db, settings, monkeypatch, error
):
    await _seed(db)
    client = _DeadClient(error)
    monkeypatch.setattr(runtime_module, "build_client", lambda **kwargs: client)
    runtime = AccountRuntime(settings=settings, db=db, box=_Box(), bus=EventBus(), account_id=1)

    with pytest.raises(RuntimeError):
        await runtime.start()

    # The UI must show "log in again", not a vague offline state.
    assert await _status(db) == STATUS_NEED_LOGIN
    assert client.connected is False


async def test_a_duplicated_session_explains_the_other_host(db, settings, monkeypatch):
    await _seed(db)
    client = _DeadClient(errors.AuthKeyDuplicatedError(request=None))
    monkeypatch.setattr(runtime_module, "build_client", lambda **kwargs: client)
    runtime = AccountRuntime(settings=settings, db=db, box=_Box(), bus=EventBus(), account_id=1)

    with pytest.raises(RuntimeError):
        await runtime.start()

    async with db.read() as session:
        message = (await session.get(Account, 1)).last_error
    assert "另一台主机" in message


async def test_a_failed_start_through_the_manager_keeps_the_login_status(db, settings, monkeypatch):
    """start_account() calls stop() on failure; that must not reset the status."""
    await _seed(db)
    client = _DeadClient(errors.AuthKeyDuplicatedError(request=None))
    monkeypatch.setattr(runtime_module, "build_client", lambda **kwargs: client)
    manager = RuntimeManager(settings=settings, db=db, box=_Box(), bus=EventBus())

    assert await manager.start_account(1, raise_on_error=False) is None
    assert await _status(db) == STATUS_NEED_LOGIN


async def test_a_key_killed_during_connect_still_asks_for_a_login(db, settings, monkeypatch):
    await _seed(db)
    client = _DeadOnConnectClient(errors.AuthKeyDuplicatedError(request=None))
    monkeypatch.setattr(runtime_module, "build_client", lambda **kwargs: client)
    manager = RuntimeManager(settings=settings, db=db, box=_Box(), bus=EventBus())

    assert await manager.start_account(1, raise_on_error=False) is None
    assert await _status(db) == STATUS_NEED_LOGIN
    assert "另一台主机" in (await _last_error(db))


async def test_a_network_blip_during_start_does_not_mark_the_account_dead(db, settings, monkeypatch):
    await _seed(db)
    client = _DeadClient(ConnectionError("temporary"))
    monkeypatch.setattr(runtime_module, "build_client", lambda **kwargs: client)
    runtime = AccountRuntime(settings=settings, db=db, box=_Box(), bus=EventBus(), account_id=1)

    with pytest.raises(RuntimeError):
        await runtime.start()

    # A retryable failure must leave the status alone so the next attempt can work.
    assert await _status(db) == STATUS_ONLINE
