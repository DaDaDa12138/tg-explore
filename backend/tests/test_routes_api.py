"""Helpers behind route editing: folder id translation and duplicate detection."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.api.routes_routes import (
    RouteUpdate,
    _folder_pk,
    _reject_duplicate,
    _reject_echo,
    _reject_overlap,
    update_route,
)
from app.db.models import (
    D_PENDING,
    D_SENT,
    D_SKIPPED,
    Account,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    Source,
)
from app.utils import now
from fastapi import HTTPException
from sqlalchemy import select


async def _seed(db):
    async with db.write() as session:
        session.add(Account(phone="+10000000000"))
    async with db.write() as session:
        session.add(Folder(account_id=1, folder_id=2, title="News"))
        session.add(Source(account_id=1, channel_id=555, title="源频道"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
    async with db.read() as session:
        folder = await session.scalar(select(Folder))
        source = await session.scalar(select(Source))
        destination = await session.scalar(select(Destination))
    return folder, source, destination


async def test_folder_pk_translates_the_telegram_folder_id(db):
    await _seed(db)
    async with db.read() as session:
        assert await _folder_pk(session, 1, 2) == 1


async def test_folder_pk_still_accepts_a_primary_key(db):
    await _seed(db)
    async with db.read() as session:
        assert await _folder_pk(session, 1, 1) == 1


async def test_folder_pk_rejects_an_unknown_folder(db):
    await _seed(db)
    async with db.read() as session:
        with pytest.raises(HTTPException) as info:
            await _folder_pk(session, 1, 99)
    assert info.value.status_code == 404
    assert "folder_id=99" in info.value.detail


async def test_folder_pk_rejects_a_folder_of_another_account(db):
    await _seed(db)
    async with db.read() as session:
        with pytest.raises(HTTPException) as info:
            await _folder_pk(session, 2, 2)
    assert info.value.status_code == 404


async def test_duplicate_route_is_reported(db):
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        session.add(Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward"))
    async with db.write() as session:
        with pytest.raises(HTTPException) as info:
            await _reject_duplicate(session, 1, destination.id, folder.id, None)
    assert info.value.status_code == 409


async def test_duplicate_check_ignores_the_route_being_edited(db):
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        route = Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward")
        session.add(route)
    async with db.write() as session:
        # Same scope, but this is the row being edited, so it must not conflict with itself.
        await _reject_duplicate(session, 1, destination.id, folder.id, None, exclude_id=route.id)

async def test_a_folder_that_contains_its_own_destination_is_refused(db):
    folder, _source, destination = await _seed(db)
    # The destination is also a channel of the folder, which is exactly the case that
    # turns one rule into a loop: the copy lands in the folder, the folder is read, the
    # copy is forwarded again.
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=777, title="目标频道（也在分组里）"))
    async with db.write() as session:
        session.add(FolderSource(folder_id=folder.id, source_id=2))
    async with db.read() as session:
        with pytest.raises(HTTPException) as info:
            await _reject_echo(session, 1, destination.id, folder.id, None)
    assert info.value.status_code == 400
    assert "目标频道" in info.value.detail


async def test_a_single_source_rule_on_its_own_destination_is_refused(db):
    _folder, _source, destination = await _seed(db)
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=777, title="自己"))
    async with db.read() as session:
        with pytest.raises(HTTPException) as info:
            await _reject_echo(session, 1, destination.id, None, 2)
    assert info.value.status_code == 400


async def test_a_folder_without_its_destination_is_allowed(db):
    folder, source, destination = await _seed(db)
    async with db.write() as session:
        session.add(FolderSource(folder_id=folder.id, source_id=source.id))
    async with db.read() as session:
        await _reject_echo(session, 1, destination.id, folder.id, None)


async def _seed_route(db):
    from app.db.models import FolderSource

    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000001"))
    async with db.write() as session:
        session.add(Folder(id=1, account_id=1, folder_id=2, kind="filter", title="News"))
        session.add(Source(id=1, account_id=1, channel_id=555, title="源频道", head_msg_id=10, last_msg_id=4))
        session.add(
            Destination(id=1, account_id=1, channel_id=777, title="目标频道", username="destchan")
        )
        session.add(Route(id=1, account_id=1, folder_id=1, destination_id=1, mode="forward"))
    # The join row goes in last: SQLite enforces the foreign keys immediately.
    async with db.write() as session:
        session.add(FolderSource(folder_id=1, source_id=1))


async def test_route_detail_reports_its_sources_and_traffic(db):
    from app.api.routes_routes import get_route
    from app.db.models import D_FAILED, D_SENT, Delivery

    await _seed_route(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=7,
                dst_channel_id=777,
                status=D_SENT,
                strategy="copy",
                sent_at=now(),
            )
        )
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=8,
                dst_channel_id=777,
                status=D_FAILED,
                error="MEDIA_EMPTY",
            )
        )

    body = await get_route(1, db=db, _user=None)

    assert body["route"]["destination"]["username"] == "destchan"
    assert [row["lag"] for row in body["sources"]] == [6]
    assert body["strategies"] == {"forward": 0, "copy": 1, "reupload": 0}
    assert [row["error"] for row in body["errors"]] == ["MEDIA_EMPTY"]
    assert body["recent"][0]["src_msg_id"] in (7, 8)
    # 24 hourly buckets, so the chart never has to fill gaps in the browser.
    assert len(body["series"]) == 24


async def test_route_detail_of_an_unknown_rule_is_a_404(db):
    from app.api.routes_routes import get_route

    await _seed_route(db)
    with pytest.raises(HTTPException) as info:
        await get_route(99, db=db, _user=None)
    assert info.value.status_code == 404


async def test_a_preview_needs_a_connected_account(db):
    from app.api.routes_routes import preview

    await _seed_route(db)
    with pytest.raises(HTTPException) as info:
        await preview(1, 30, db=db, runtimes=SimpleNamespace(get=lambda _id: None), _user=None)
    assert info.value.status_code == 409


async def test_a_preview_classifies_the_rules_recent_posts(db):
    from app.api.routes_routes import preview
    from app.db.models import D_SENT, Delivery

    await _seed_route(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=7,
                dst_channel_id=777,
                status=D_SENT,
                strategy="forward",
                sent_at=now(),
            )
        )

    class FakeClient:
        async def get_messages(self, peer, ids):
            return SimpleNamespace(
                id=ids,
                message="https://t.me/YAdaohang",
                photo=None,
                document=None,
                web_preview=None,
                entities=None,
                date=None,
                action=None,
                grouped_id=None,
            )

    runtime = SimpleNamespace(
        client=FakeClient(),
        sources={555: SimpleNamespace(access_hash=1)},
        account_id=1,
    )
    body = await preview(
        1, 30, db=db, runtimes=SimpleNamespace(get=lambda _id: runtime), _user=None
    )
    assert body["route_id"] == 1
    assert body["counts"] == {"send": 0, "filtered": 0, "ad": 1, "unknown": 0}
    assert body["items"][0]["msg_id"] == 7


async def test_a_different_destination_is_not_a_duplicate(db):
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        session.add(Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward"))
    async with db.write() as session:
        await _reject_duplicate(session, 1, 999, folder.id, None)


class _WorkerSpy:
    """Records what the API asks the account runtime to do with a rule's worker."""

    def __init__(self) -> None:
        self.ensured: list[int] = []
        self.dropped: list[int] = []
        self.reloads = 0

    def ensure_worker(self, route_id: int, _dst_channel_id: int) -> None:
        self.ensured.append(route_id)

    async def drop_worker(self, route_id: int) -> None:
        self.dropped.append(route_id)

    async def reload_sources(self) -> None:
        # Which channels the catch-up window polls every round depends on this.
        self.reloads += 1


async def test_disabling_a_rule_stops_its_worker(db):
    from app.api.routes_routes import RouteUpdate, update_route

    await _seed_route(db)
    spy = _WorkerSpy()

    body = await update_route(
        1,
        RouteUpdate(enabled=False),
        db=db,
        runtimes=SimpleNamespace(get=lambda _id: spy),
        _user=None,
    )

    assert body["enabled"] is False
    # A rule switched off must stop draining: otherwise its parked rows keep flowing.
    assert spy.dropped == [1]
    assert spy.ensured == []


async def test_enabling_a_rule_starts_its_worker_again(db):
    from app.api.routes_routes import RouteUpdate, update_route

    await _seed_route(db)
    async with db.write() as session:
        route = await session.get(Route, 1)
        route.enabled = False
    spy = _WorkerSpy()

    body = await update_route(
        1,
        RouteUpdate(enabled=True),
        db=db,
        runtimes=SimpleNamespace(get=lambda _id: spy),
        _user=None,
    )

    assert body["enabled"] is True
    assert spy.ensured == [1]
    assert spy.dropped == []


async def test_a_rule_created_switched_off_does_not_start_a_worker(db):
    from app.api.routes_routes import RouteCreate, create_route

    await _seed_route(db)
    spy = _WorkerSpy()

    body = await create_route(
        RouteCreate(account_id=1, destination_id=1, source_id=1, enabled=False),
        db=db,
        runtimes=SimpleNamespace(get=lambda _id: spy),
        _user=None,
    )

    assert body["enabled"] is False
    assert spy.ensured == []



async def test_purging_a_switched_off_rule_drops_its_frozen_rows(db):
    from app.api.routes_routes import purge_route_queue
    from app.db.models import D_SENT, Delivery

    await _seed_route(db)
    async with db.write() as session:
        route = await session.get(Route, 1)
        route.enabled = False
        for msg_id in (1, 2):
            session.add(
                Delivery(route_id=1, source_id=1, src_channel_id=555, src_msg_id=msg_id, dst_channel_id=777)
            )
        session.add(
            Delivery(
                route_id=1, source_id=1, src_channel_id=555, src_msg_id=3, dst_channel_id=777, status=D_SENT
            )
        )

    body = await purge_route_queue(1, db=db, _user=None)

    assert body == {"ok": True, "removed": 2}
    async with db.read() as session:
        left = list(await session.scalars(select(Delivery)))
    # The history of what was actually delivered stays: only the frozen work goes.
    assert [row.status for row in left] == [D_SENT]


async def test_purging_a_live_rule_is_refused(db):
    from app.api.routes_routes import purge_route_queue

    await _seed_route(db)

    with pytest.raises(HTTPException) as info:
        await purge_route_queue(1, db=db, _user=None)

    assert info.value.status_code == 409
    assert "disable" in info.value.detail

async def test_moving_a_rule_drops_the_rows_still_queued(db):
    """A backlog selected for the old destination must not be dumped into the new one."""
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        session.add(Destination(account_id=1, channel_id=888, title="新目标"))
        session.add(Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward"))
    async with db.write() as session:
        route = await session.scalar(select(Route))
        moved = await session.scalar(select(Destination).where(Destination.channel_id == 888))
        route_id = route.id
        moved_id = moved.id
        session.add(
            Delivery(route_id=route_id, src_channel_id=555, src_msg_id=1, dst_channel_id=777, status=D_PENDING)
        )
        session.add(
            Delivery(route_id=route_id, src_channel_id=555, src_msg_id=2, dst_channel_id=777, status=D_SENT)
        )

    await update_route(
        route_id,
        RouteUpdate(destination_id=moved_id),
        db=db,
        runtimes=SimpleNamespace(get=lambda _account_id: None),
        _user=None,
    )

    async with db.read() as session:
        rows = {row.src_msg_id: row for row in (await session.scalars(select(Delivery))).all()}
    assert rows[1].status == D_SKIPPED
    assert rows[1].dst_channel_id == 777
    assert "目标频道已变更" in (rows[1].error or "")
    # History stays where it actually went.
    assert rows[2].status == D_SENT
    assert rows[2].dst_channel_id == 777


async def test_two_folders_that_share_a_source_into_one_destination_are_refused(db):
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        session.add(Folder(account_id=1, folder_id=3, title="Other"))
        session.add(FolderSource(folder_id=folder.id, source_id=1))
        session.add(FolderSource(folder_id=2, source_id=1))
        session.add(Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward"))
    async with db.write() as session:
        with pytest.raises(HTTPException) as info:
            await _reject_overlap(session, 1, destination.id, 2, None)
    assert info.value.status_code == 409
    assert "重复" in info.value.detail


async def test_rescoping_a_rule_skips_rows_from_the_old_source(db):
    folder, _source, destination = await _seed(db)
    async with db.write() as session:
        other = Folder(account_id=1, folder_id=3, title="Other")
        new_source = Source(account_id=1, channel_id=666, title="新来源")
        session.add_all([other, new_source])
        await session.flush()
        session.add(FolderSource(folder_id=folder.id, source_id=1))
        session.add(FolderSource(folder_id=other.id, source_id=new_source.id))
        session.add(Route(account_id=1, folder_id=folder.id, destination_id=destination.id, mode="forward"))
    async with db.write() as session:
        route = await session.scalar(select(Route))
        route_id = route.id
        session.add(
            Delivery(route_id=route_id, src_channel_id=555, src_msg_id=1, dst_channel_id=777, status=D_PENDING)
        )
        session.add(
            Delivery(route_id=route_id, src_channel_id=666, src_msg_id=2, dst_channel_id=777, status=D_PENDING)
        )

    await update_route(
        route_id,
        RouteUpdate(folder_id=3, source_id=None),
        db=db,
        runtimes=SimpleNamespace(get=lambda _account_id: None),
        _user=None,
    )

    async with db.read() as session:
        rows = {row.src_msg_id: row for row in (await session.scalars(select(Delivery))).all()}
    assert rows[1].status == D_SKIPPED
    assert "规则来源已变更" in (rows[1].error or "")
    assert rows[2].status == D_PENDING
