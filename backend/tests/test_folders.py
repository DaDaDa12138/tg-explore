"""Folder sync: a new source must start at "now" without a history request."""

from __future__ import annotations

from types import SimpleNamespace

from app.db.models import Account, Source
from app.telegram import folders as folders_module
from app.telegram.folders import FolderInfo, sync_folder
from sqlalchemy import select
from telethon.tl import types


def _channel(channel_id: int, title: str = "chan", access_hash: int = 1) -> types.Channel:
    return types.Channel(id=channel_id, title=title, photo=None, date=None, broadcast=True, access_hash=access_hash)


def _info(folder_id: int = 7) -> FolderInfo:
    return FolderInfo(folder_id=folder_id, kind="filter", title=f"F{folder_id}", emoticon=None, exclude_archived=False)


async def _seed(db, *, channel_id: int | None = None, cursor: int = 0, baselined: bool = False) -> None:
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000001", status="online"))
        if channel_id is not None:
            session.add(
                Source(id=1, account_id=1, channel_id=channel_id, title="old", last_msg_id=cursor, baselined=baselined)
            )


async def _source(db, channel_id: int) -> Source:
    async with db.read() as session:
        return await session.scalar(select(Source).where(Source.channel_id == channel_id))


async def test_a_new_source_starts_at_the_dialog_top(db):
    await _seed(db)

    async with db.write() as session:
        summary = await sync_folder(session, 1, None, _info(), channels=[_channel(111)], tops={111: 555})

    assert summary["added"] == 1
    # Baselined during the sync, so the catch-up loop never asks for history.
    assert summary["baselined"] == 1
    source = await _source(db, 111)
    assert source.last_msg_id == 555
    assert source.baselined is True


async def test_an_unbaselined_source_is_baselined_by_the_sync(db):
    await _seed(db, channel_id=111)

    async with db.write() as session:
        summary = await sync_folder(session, 1, None, _info(), channels=[_channel(111)], tops={111: 900})

    assert summary["added"] == 0
    assert summary["baselined"] == 1
    assert (await _source(db, 111)).last_msg_id == 900


async def test_a_source_that_already_has_a_cursor_is_left_alone(db):
    await _seed(db, channel_id=111, cursor=100, baselined=True)

    async with db.write() as session:
        summary = await sync_folder(session, 1, None, _info(), channels=[_channel(111)], tops={111: 900})

    # Re-baselining a live source would silently skip everything in between.
    assert summary["baselined"] == 0
    assert (await _source(db, 111)).last_msg_id == 100


async def test_without_dialog_tops_a_new_source_waits_for_the_catchup_loop(db):
    await _seed(db)

    async with db.write() as session:
        summary = await sync_folder(session, 1, None, _info(), channels=[_channel(111)])

    assert summary["added"] == 1
    assert summary["baselined"] == 0
    assert (await _source(db, 111)).baselined is False


async def test_a_restricted_channel_is_recorded_so_the_ui_can_explain_it(db):
    await _seed(db)
    gated = types.Channel(
        id=111, title="gated", photo=None, date=None, broadcast=True, access_hash=1, restricted=True
    )

    async with db.write() as session:
        await sync_folder(session, 1, None, _info(), channels=[gated], tops={111: 555})

    # The dialog entity carries the flag for free; without it the source would just
    # look like a channel with a 555-message backlog that never moves.
    assert (await _source(db, 111)).restricted is True


async def test_telegrams_reason_for_withholding_a_channel_is_kept(db):
    """The operator cannot tell an age gate from a ban; Telegram's own text can."""
    await _seed(db)
    banned = types.Channel(
        id=111,
        title="banned",
        photo=None,
        date=None,
        broadcast=True,
        access_hash=1,
        restricted=True,
        restriction_reason=[
            types.RestrictionReason(
                platform="all",
                reason="terms",
                text="This channel can't be displayed because it violated Telegram's Terms of Service.",
            )
        ],
    )

    async with db.write() as session:
        await sync_folder(session, 1, None, _info(), channels=[banned], tops={111: 555})

    assert (await _source(db, 111)).block_reason == (
        "This channel can't be displayed because it violated Telegram's Terms of Service."
    )


async def test_hiding_unreadable_sources_switches_off_only_the_dead_ones(db):
    from app.api.routes_folders import HideUnreadableRequest, hide_unreadable_sources

    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000001", status="online"))
        session.add(Account(id=2, phone="+10000000002", status="online"))
        session.add(Source(account_id=1, channel_id=111, title="dead", unreadable=True))
        session.add(Source(account_id=1, channel_id=112, title="fine", unreadable=False))
        session.add(Source(account_id=2, channel_id=113, title="other account", unreadable=True))

    result = await hide_unreadable_sources(
        HideUnreadableRequest(account_id=1),
        db=db,
        runtimes=SimpleNamespace(get=lambda _account_id: None),
        _user=None,
    )

    assert result == {"hidden": 1}
    async with db.read() as session:
        rows = {row.title: row.enabled for row in (await session.scalars(select(Source))).all()}
    # Nothing is deleted: the account keeps its channels, only the dead one is off.
    assert rows == {"dead": False, "fine": True, "other account": True}


async def test_bulk_toggling_only_touches_sources_of_that_account(db):
    from app.api.routes_folders import BulkSourceRequest, bulk_sources

    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000001", status="online"))
        session.add(Account(id=2, phone="+10000000002", status="online"))
        session.add(Source(id=1, account_id=1, channel_id=111, title="a"))
        session.add(Source(id=2, account_id=1, channel_id=112, title="b"))
        session.add(Source(id=3, account_id=2, channel_id=113, title="c"))

    reloaded: list[int] = []
    runtime = SimpleNamespace(reload_sources=lambda: _note(reloaded, 1))
    result = await bulk_sources(
        BulkSourceRequest(account_id=1, ids=[1, 2, 3], enabled=False),
        db=db,
        runtimes=SimpleNamespace(get=lambda account_id: runtime if account_id == 1 else None),
        _user=None,
    )

    # The id from the other account is ignored instead of reported as missing.
    assert result == {"updated": 2}
    assert reloaded == [1]
    async with db.read() as session:
        rows = {row.id: row.enabled for row in (await session.scalars(select(Source))).all()}
    assert rows == {1: False, 2: False, 3: True}


async def test_bulk_toggling_with_no_ids_does_nothing(db):
    from app.api.routes_folders import BulkSourceRequest, bulk_sources

    result = await bulk_sources(
        BulkSourceRequest(account_id=1, ids=[], enabled=True),
        db=db,
        runtimes=SimpleNamespace(get=lambda _account_id: None),
        _user=None,
    )
    assert result == {"updated": 0}


async def _note(bucket: list[int], value: int) -> None:
    bucket.append(value)


def test_top_message_reads_the_dialog_summary():
    # Dialog carries the newest message id; Telethon also exposes it as dialog.message.
    assert folders_module._top_message(SimpleNamespace(dialog=SimpleNamespace(top_message=42), message=None)) == 42
    assert folders_module._top_message(
        SimpleNamespace(dialog=SimpleNamespace(top_message=0), message=SimpleNamespace(id=7))
    ) == 7
    assert folders_module._top_message(SimpleNamespace(dialog=SimpleNamespace(top_message=None), message=None)) == 0
