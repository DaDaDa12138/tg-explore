"""Runtime-level behaviour that does not need a live Telegram connection."""
from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace

from app.db.models import D_SENDING, D_SENT, Account, Delivery, Destination, Folder, Route, Source
from app.obs.events import EventBus
from app.telegram import runtime as runtime_module
from app.telegram.folders import FolderInfo
from app.telegram.progress import THREAD_OWNER
from app.telegram.runtime import AccountRuntime, SourceRef
from app.utils import now
from sqlalchemy import select
from telethon.tl import types


async def _seed(db, folder_ids=(7,)):
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000001", status="online"))
        for folder_id in folder_ids:
            session.add(Folder(account_id=1, folder_id=folder_id, kind="filter", title=f"F{folder_id}"))
        session.add(Source(id=1, account_id=1, channel_id=111, title="src", last_msg_id=0))


def _runtime(settings, db):
    runtime = AccountRuntime(settings=settings, db=db, box=None, bus=EventBus(), account_id=1)
    runtime.client = object()
    return runtime


async def test_sync_folders_only_touches_known_folders(db, settings, monkeypatch):
    await _seed(db)
    runtime = _runtime(settings, db)
    seen: list[int] = []

    async def fake_fetch(_client):
        return [
            FolderInfo(folder_id=7, kind="filter", title="F7", emoticon=None, exclude_archived=False),
            FolderInfo(folder_id=9, kind="filter", title="F9", emoticon=None, exclude_archived=False),
        ]

    async def fake_sync(_session, _account_id, _client, info, channels=None, tops=None):
        seen.append(info.folder_id)
        return {"folder_id": info.folder_id, "added": 0}

    resolved: list[int] = []

    async def fake_resolve(_client, infos, tops=None):
        resolved.extend(info.folder_id for info in infos)
        return {info.folder_id: [] for info in infos}

    monkeypatch.setattr(runtime_module, "fetch_folders", fake_fetch)
    monkeypatch.setattr(runtime_module, "sync_folder", fake_sync)
    monkeypatch.setattr(runtime_module, "resolve_folder_channels", fake_resolve)

    result = await runtime.sync_folders()
    assert seen == [7]
    # Membership is resolved for known folders only, in a single pass.
    assert resolved == [7]
    assert result == {"folders": 1, "added": 0}


async def test_a_restart_does_not_sweep_the_channels_nobody_reads(db, settings):
    await _seed(db)
    async with db.write() as session:
        session.add(Source(id=2, account_id=1, channel_id=222, title="idle"))
        session.add(Destination(id=1, account_id=1, channel_id=999, title="dst"))
        session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, enabled=True))
    runtime = _runtime(settings, db)

    await runtime.reload_sources()

    # Something reads 111, so a restart is a chance to catch up on what it missed.
    assert runtime.sources[111].used is True
    assert runtime.sources[111].polled_at == 0.0
    # 222 feeds nothing: stamping it keeps the first sweep from spending its whole
    # budget on channels that were already on an hourly cadence.
    assert runtime.sources[222].used is False
    assert runtime.sources[222].polled_at > 0.0


async def test_catchup_rounds_walk_a_window_over_many_sources(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    # 477 sources each polling once a minute is what earned account 2 its FloodWait.
    runtime.settings.catchup_sources_per_round = 3
    # With no cadences every channel is due every round, so the window is the plain
    # round-robin: whoever waited longest goes first, and it wraps instead of starving.
    runtime.settings.catchup_idle_interval = 0
    runtime.settings.catchup_cold_interval = 0
    runtime.sources = {
        index: SourceRef(id=index, channel_id=index, access_hash=index, title=f"s{index}")
        for index in range(1, 8)
    }

    seen: list[list[int]] = []

    async def fake_catchup(source):
        seen.append([source.id])
        return 0

    runtime.catchup_source = fake_catchup

    assert [ref.id for ref in runtime._catchup_window()] == [1, 2, 3]
    await runtime._catchup_round()
    assert [ref.id for ref in runtime._catchup_window()] == [4, 5, 6]
    await runtime._catchup_round()
    # The window wraps instead of stopping, so no channel is starved.
    assert [ref.id for ref in runtime._catchup_window()] == [7, 1, 2]
    assert seen == [[1], [2], [3], [4], [5], [6]]


async def test_a_channel_something_reads_never_waits_for_its_cadence(db, settings):
    """440 of account 2's 454 channels are routed nowhere; the 38 that are cannot wait."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_sources_per_round = 3
    runtime.settings.catchup_idle_interval = 1800.0
    runtime.settings.catchup_cold_interval = 0
    runtime.sources = {
        index: SourceRef(id=index, channel_id=index, access_hash=index, title=f"s{index}")
        for index in range(1, 8)
    }
    runtime.sources[5].used = True

    async def fake_catchup(source):
        return 0

    runtime.catchup_source = fake_catchup

    # The routed channel opens every window; the idle ones fill the rest, oldest first.
    assert [ref.id for ref in runtime._catchup_window()] == [5, 1, 2]
    await runtime._catchup_round()
    assert [ref.id for ref in runtime._catchup_window()] == [5, 3, 4]
    await runtime._catchup_round()
    assert [ref.id for ref in runtime._catchup_window()] == [5, 6, 7]
    await runtime._catchup_round()
    # Every idle channel has just been polled, so only the routed one is due again.
    assert [ref.id for ref in runtime._catchup_window()] == [5]


async def test_an_idle_channel_is_due_again_once_its_cadence_is_up(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_sources_per_round = 3
    runtime.settings.catchup_idle_interval = 1800.0
    clock = time.monotonic()
    runtime.sources = {
        1: SourceRef(id=1, channel_id=1, access_hash=1, title="s1", polled_at=clock - 60),
        2: SourceRef(id=2, channel_id=2, access_hash=2, title="s2", polled_at=clock - 3000),
        3: SourceRef(id=3, channel_id=3, access_hash=3, title="s3", polled_at=clock - 5000),
    }

    assert [ref.id for ref in runtime._catchup_window()] == [3, 2]


async def test_a_busy_channel_is_polled_even_when_it_was_just_read(db, settings):
    """A live event that got lost on a busy channel is the one worth catching fast."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_sources_per_round = 3
    runtime.settings.catchup_idle_interval = 1800.0
    runtime.settings.catchup_cold_interval = 900.0
    clock = time.monotonic()
    runtime.sources = {
        1: SourceRef(id=1, channel_id=1, access_hash=1, title="s1", used=True, polled_at=clock - 5),
        2: SourceRef(
            id=2, channel_id=2, access_hash=2, title="s2", used=True, polled_at=clock - 5,
            hot_until=clock + 600,
        ),
    }

    # Only the hot one is due: the quiet routed channel has its own, slower cadence.
    assert [ref.id for ref in runtime._catchup_window()] == [2]


async def test_a_quiet_routed_channel_waits_out_the_cold_cadence(db, settings):
    """45 of the 51 routed channels produce nothing most minutes; each poll is a request."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_cold_interval = 900.0
    clock = time.monotonic()
    runtime.sources = {
        1: SourceRef(id=1, channel_id=1, access_hash=1, title="s1", used=True, polled_at=clock - 100),
        2: SourceRef(id=2, channel_id=2, access_hash=2, title="s2", used=True, polled_at=clock - 2000),
    }

    assert [ref.id for ref in runtime._catchup_window()] == [2]


def test_the_cadence_is_spread_so_a_folder_does_not_come_due_at_once():
    """A folder discovered in one sweep is stamped together and came due together."""
    from app.telegram.runtime import _spread

    values = [_spread(source_id, 900.0) for source_id in range(1, 61)]
    assert min(values) >= 675.0 and max(values) <= 1125.0
    # Deterministic, so a reload does not reshuffle the schedule.
    assert _spread(7, 900.0) == _spread(7, 900.0)
    # Spread out rather than all in the same second.
    assert len({round(value) for value in values}) > 30
    # No cadence at all stays "every round".
    assert _spread(3, 0) == 0


async def test_hot_channels_are_taken_before_cold_and_idle_ones(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_sources_per_round = 3
    runtime.settings.catchup_idle_interval = 0
    runtime.settings.catchup_cold_interval = 900.0
    clock = time.monotonic()
    runtime.sources = {
        1: SourceRef(id=1, channel_id=1, access_hash=1, title="idle"),
        2: SourceRef(id=2, channel_id=2, access_hash=2, title="idle"),
        3: SourceRef(id=3, channel_id=3, access_hash=3, title="cold", used=True, polled_at=clock - 2000),
        4: SourceRef(id=4, channel_id=4, access_hash=4, title="hot", used=True, hot_until=clock + 60),
        5: SourceRef(id=5, channel_id=5, access_hash=5, title="idle"),
    }

    assert [ref.id for ref in runtime._catchup_window()] == [4, 3, 1]


async def test_a_channel_that_produced_is_marked_hot(db, settings):
    """Requests follow value: only a channel that yielded a queued message goes hot."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_hot_window = 1800.0
    runtime.sources = {1: SourceRef(id=1, channel_id=1, access_hash=1, title="s1", used=True)}
    source = runtime.sources[1]

    class _Ingestor:
        def __init__(self, created):
            self.created = created

        async def enqueue(self, source, messages, origin):
            return {"created": self.created, "skipped": 0, "feeds": 0}

    message = SimpleNamespace(id=10)
    runtime.ingestor = _Ingestor(created=0)
    await runtime._dispatch([message], source, "live")
    assert source.hot_until == 0.0, "an ad-only channel must not buy a faster cadence"

    runtime.ingestor = _Ingestor(created=1)
    before = time.monotonic()
    await runtime._dispatch([SimpleNamespace(id=11)], source, "live")
    assert source.hot_until >= before + 1800.0


async def test_polled_channels_are_recorded_in_a_single_write(db, settings):
    """Sixty silent channels used to mean sixty write transactions a minute."""
    await _seed(db)
    async with db.write() as session:
        session.add(Source(id=2, account_id=1, channel_id=112, title="s2"))
        session.add(Source(id=3, account_id=1, channel_id=113, title="s3"))
    runtime = _runtime(settings, db)
    refs = [SourceRef(id=index, channel_id=100 + index, access_hash=index, title=f"s{index}") for index in (1, 2, 3)]

    for ref in refs:
        await runtime._touch_source(ref)
        await runtime._touch_source(ref)
    assert runtime._touched == [1, 2, 3]

    async with db.read() as session:
        assert (await session.get(Source, 1)).last_synced_at is None, "nothing is written until the round ends"

    await runtime.flush_touched()
    assert runtime._touched == []
    async with db.read() as session:
        rows = (await session.scalars(select(Source).order_by(Source.id))).all()
    assert [row.last_synced_at is not None for row in rows] == [True, True, True]
    assert [ref.last_synced_at is not None for ref in refs] == [True, True, True]


async def test_a_destination_that_did_not_change_is_not_rewritten(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _DialogClient([_channel(900, "新频道", "newchan")])

    assert (await runtime.sync_destinations())["added"] == 1
    # 83 channels rewritten every five minutes was 24k updates a day on rows that
    # had not moved, all of them through the single writer the queue waits on.
    assert await runtime.sync_destinations() == {"added": 0, "updated": 0, "lost": 0, "total": 1}

    async with db.write() as session:
        row = await session.scalar(select(Destination).where(Destination.channel_id == 900))
        row.last_synced_at = now() - timedelta(seconds=runtime_module.DESTINATION_STAMP_SECONDS + 60)
    # An hour later the row is restamped even though nothing changed, so the UI
    # still shows a recent sync.
    assert await runtime.sync_destinations() == {"added": 0, "updated": 1, "lost": 0, "total": 1}


async def test_a_destination_that_changed_is_rewritten_at_once(db, settings):
    await _seed(db)
    async with db.write() as session:
        session.add(Destination(account_id=1, channel_id=900, title="旧标题", can_post=True, last_synced_at=now()))
    runtime = _runtime(settings, db)
    runtime.client = _DialogClient([_channel(900, "新标题", "newchan")])

    assert (await runtime.sync_destinations())["updated"] == 1
    async with db.read() as session:
        row = await session.scalar(select(Destination).where(Destination.channel_id == 900))
    assert row.title == "新标题"


async def test_a_throttled_round_leaves_the_rest_of_the_window_for_the_next(db, settings):
    """A FloodWait mid-round must not consume the channels behind it."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.settings.catchup_sources_per_round = 3
    runtime.sources = {
        index: SourceRef(id=index, channel_id=index, access_hash=index, title=f"s{index}")
        for index in range(1, 8)
    }
    polled: list[int] = []

    async def fake_catchup(source):
        polled.append(source.id)
        if source.id == 2:
            await runtime.note_flood(30)
        return 0

    runtime.catchup_source = fake_catchup

    attempted = await runtime._catchup_round()

    # It stopped at the throttle instead of burning through the whole window.
    assert attempted == 2
    assert polled == [1, 2]
    # The next round resumes at source 3 rather than at source 4.
    assert [ref.id for ref in runtime._catchup_window()] == [3, 4, 5]


async def test_catchup_waits_out_a_flood_instead_of_skipping_the_round(db, settings, monkeypatch):
    """A throttled tick used to skip the whole round and park the cursor.

    Account 2 is in a flood window most of the time, so "come back next minute"
    meant the loop never advanced and the last channels in its 477-source list
    stayed stale for ten hours.
    """
    await _seed(db)
    runtime = _runtime(settings, db)
    clock = {"t": 1000.0}
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: clock["t"])

    async def fake_sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr(runtime_module.asyncio, "sleep", fake_sleep)

    runtime.throttled_for = lambda: max(0.0, 1005.0 - clock["t"])
    assert await runtime._await_throttle(limit=30.0) is True
    assert clock["t"] == 1005.0

    clock["t"] = 1000.0
    runtime.throttled_for = lambda: 3600.0
    # A window longer than the budget gives up instead of blocking the loop.
    assert await runtime._await_throttle(limit=10.0) is False


async def test_a_small_account_still_polls_every_source(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.sources = {index: SourceRef(id=index, channel_id=index, access_hash=index, title="s") for index in range(1, 6)}

    window = runtime._catchup_window()

    assert [ref.id for ref in window] == [1, 2, 3, 4, 5]


async def test_sync_folders_without_folders_skips_api(db, settings, monkeypatch):
    await _seed(db, folder_ids=())
    runtime = _runtime(settings, db)
    called = False

    async def fake_fetch(_client):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(runtime_module, "fetch_folders", fake_fetch)
    assert await runtime.sync_folders() == {"folders": 0, "added": 0}
    assert called is False


async def test_a_source_that_answers_with_nothing_is_marked_unreadable(db, settings):
    """24 of account 2's 477 sources return no messages at all.

    The dialog list keeps advertising a head (up to 56273 messages behind), so they
    looked like a permanent backlog. One probe for the newest message separates a
    dead channel from a quiet one, and it only runs when there is a gap.
    """
    await _seed(db)
    async with db.write() as session:
        row = await session.get(Source, 1)
        row.baselined = True
        row.head_msg_id = 56273
    runtime = _runtime(settings, db)
    probed: list[int] = []

    class FakeClient:
        def iter_messages(self, *args, **kwargs):
            async def empty():
                return
                yield  # pragma: no cover - the history really is empty

            return empty()

        async def get_messages(self, peer, limit=1):
            probed.append(limit)
            return []

    runtime.client = FakeClient()
    ref = SourceRef(id=1, channel_id=111, access_hash=42, title="dead", head_msg_id=56273, baselined=True)

    assert await runtime.catchup_source(ref) == 0
    assert probed == [1]
    async with db.read() as session:
        row = await session.get(Source, 1)
    assert row.unreadable is True
    assert "no messages" in row.last_error
    assert ref.unreadable is True


async def test_an_unreadable_source_is_retried_on_a_slow_cadence(db, settings):
    """Probing a proved-dead source every round wastes the catch-up window."""
    await _seed(db)
    runtime = _runtime(settings, db)

    class FakeClient:
        def __getattr__(self, name):  # pragma: no cover - must not be reached
            raise AssertionError("a proved-dead source must not hit the API every round")

    runtime.client = FakeClient()
    ref = SourceRef(
        id=1,
        channel_id=111,
        access_hash=42,
        title="dead",
        head_msg_id=56273,
        baselined=True,
        unreadable=True,
        last_synced_at=now(),
    )

    assert await runtime.catchup_source(ref) == 0


async def test_a_quiet_source_is_touched_without_a_probe(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)

    class FakeClient:
        def iter_messages(self, *args, **kwargs):
            async def empty():
                return
                yield  # pragma: no cover

            return empty()

        async def get_messages(self, *args, **kwargs):  # pragma: no cover - no gap, no probe
            raise AssertionError("a caught-up channel needs no probe")

    runtime.client = FakeClient()
    ref = SourceRef(id=1, channel_id=111, access_hash=42, title="quiet", head_msg_id=10, last_msg_id=10, baselined=True)

    assert await runtime.catchup_source(ref) == 0
    # The stamp is collected in memory and written once per round (see flush_touched).
    assert ref.last_synced_at is not None
    await runtime.flush_touched()
    async with db.read() as session:
        assert (await session.get(Source, 1)).last_synced_at is not None


async def test_a_probe_that_only_sees_the_head_keeps_the_cursor_put(db, settings):
    """The newest message is readable while everything behind it is not.

    Jumping the cursor to it would skip messages Telegram only withheld for now, so
    the source is marked unreadable and the cursor stays where it is until live
    updates move it or a later probe finds the range readable.
    """
    await _seed(db)
    runtime = _runtime(settings, db)

    class FakeClient:
        def iter_messages(self, *args, **kwargs):
            async def empty():
                return
                yield  # pragma: no cover

            return empty()

        async def get_messages(self, peer, limit=1):
            return [types.Message(id=5200, peer_id=types.PeerChannel(111), date=None, message="x")]

    runtime.client = FakeClient()
    ref = SourceRef(
        id=1,
        channel_id=111,
        access_hash=42,
        title="half",
        head_msg_id=5000,
        baselined=True,
        unreadable=True,
        last_synced_at=now() - timedelta(hours=1),
    )

    assert await runtime.catchup_source(ref) == 0
    assert ref.last_msg_id == 0
    assert ref.head_msg_id == 5200
    async with db.read() as session:
        row = await session.get(Source, 1)
    assert row.unreadable is True
    assert row.last_msg_id == 0


async def test_a_stale_head_is_corrected_when_the_probe_answers(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)

    class FakeClient:
        def iter_messages(self, *args, **kwargs):
            async def empty():
                return
                yield  # pragma: no cover

            return empty()

        async def get_messages(self, peer, limit=1):
            return [types.Message(id=40, peer_id=types.PeerChannel(111), date=None, message="x")]

    runtime.client = FakeClient()
    ref = SourceRef(id=1, channel_id=111, access_hash=42, title="src", head_msg_id=99, last_msg_id=40, baselined=True)

    assert await runtime.catchup_source(ref) == 0
    async with db.read() as session:
        row = await session.get(Source, 1)
    assert row.unreadable is False
    # The live read beats the head of the last folder sync, so the fake lag is gone.
    assert row.head_msg_id == 40
    assert row.last_error is None


async def test_a_source_that_starts_answering_forgets_why_it_was_blocked(db, settings):
    """The stored reason is for the operator; it must not outlive the block."""
    await _seed(db)
    async with db.write() as session:
        row = await session.get(Source, 1)
        row.unreadable = True
        row.block_reason = "This channel can't be displayed because it violated Telegram's Terms of Service."
    runtime = _runtime(settings, db)
    ref = SourceRef(
        id=1, channel_id=111, access_hash=42, title="src", head_msg_id=99, last_msg_id=40, baselined=True, unreadable=True
    )

    await runtime._clear_unreadable(ref)  # what catch-up does when a batch finally arrives

    async with db.read() as session:
        row = await session.get(Source, 1)
    assert row.unreadable is False
    assert row.block_reason is None


async def test_enabling_sensitive_content_releases_the_dead_sources(db, settings):
    await _seed(db)
    async with db.write() as session:
        (await session.get(Source, 1)).unreadable = True
    runtime = _runtime(settings, db)
    calls: list[str] = []

    class FakeClient:
        async def __call__(self, request):
            calls.append(type(request).__name__)
            return True

    runtime.client = FakeClient()

    assert await runtime.enable_sensitive() == {"sensitive_enabled": True, "cleared": 1}
    assert calls == ["SetContentSettingsRequest"]
    async with db.read() as session:
        assert (await session.get(Source, 1)).unreadable is False
    # The in-memory snapshot must see it too, otherwise the next round still skips.
    assert runtime.sources[111].unreadable is False


async def test_refresh_sensitive_reads_the_account_switch(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)

    class FakeClient:
        async def __call__(self, request):
            assert type(request).__name__ == "GetContentSettingsRequest"
            return types.account.ContentSettings(sensitive_enabled=True, sensitive_can_change=True)

    runtime.client = FakeClient()

    assert await runtime.refresh_sensitive() is True
    assert runtime.sensitive_enabled is True


async def test_catchup_baselines_fresh_source_without_replaying_history(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    calls: list[dict] = []

    class FakeClient:
        async def get_messages(self, peer, limit=1):
            calls.append({"peer": peer, "limit": limit})
            return [types.Message(id=999, peer_id=types.PeerChannel(111), date=None, message="x")]

        def iter_messages(self, *args, **kwargs):  # pragma: no cover - must not be used
            raise AssertionError("history must not be replayed for a fresh source")

    class FakeIngestor:
        async def enqueue(self, *args, **kwargs):  # pragma: no cover - must not be used
            raise AssertionError("nothing should be enqueued")

    runtime.client = FakeClient()
    runtime.ingestor = FakeIngestor()
    ref = SourceRef(id=1, channel_id=111, access_hash=42, title="src", last_msg_id=0)

    assert await runtime.catchup_source(ref) == 0
    assert ref.last_msg_id == 999
    assert calls and calls[0]["limit"] == 1

    async with db.read() as session:
        assert (await session.get(Source, 1)).last_msg_id == 999


async def test_sync_folders_reloads_sources_when_channels_appear(db, settings, monkeypatch):
    await _seed(db)
    runtime = _runtime(settings, db)
    reloaded = False

    async def fake_fetch(_client):
        return [FolderInfo(folder_id=7, kind="filter", title="F7", emoticon=None, exclude_archived=False)]

    async def fake_sync(_session, _account_id, _client, info, channels=None, tops=None):
        return {"folder_id": info.folder_id, "added": 3}

    async def fake_resolve(_client, infos, tops=None):
        return {info.folder_id: [] for info in infos}

    async def fake_reload():
        nonlocal reloaded
        reloaded = True

    monkeypatch.setattr(runtime_module, "fetch_folders", fake_fetch)
    monkeypatch.setattr(runtime_module, "sync_folder", fake_sync)
    monkeypatch.setattr(runtime_module, "resolve_folder_channels", fake_resolve)
    monkeypatch.setattr(runtime, "reload_sources", fake_reload)

    assert await runtime.sync_folders() == {"folders": 1, "added": 3}
    assert reloaded is True

def _channel(channel_id, title, username=None):
    return types.Channel(
        id=channel_id,
        title=title,
        photo=None,
        date=None,
        creator=True,
        broadcast=True,
        access_hash=channel_id * 10,
        username=username,
    )


class _Dialog:
    def __init__(self, entity):
        self.entity = entity


class _DialogClient:
    """Serves iter_dialogs and ChannelFull for the destination scan."""

    def __init__(self, channels, slowmode=0):
        self.channels = channels
        self.slowmode = slowmode
        self.full_requests = 0

    async def iter_dialogs(self, limit=None):
        for channel in self.channels:
            yield _Dialog(channel)

    async def __call__(self, request):
        self.full_requests += 1
        # channels.getFullChannel answers with messages.ChatFull, not messages.ChannelFull.
        return types.messages.ChatFull(
            full_chat=types.ChannelFull(
                id=1,
                about="",
                read_inbox_max_id=0,
                read_outbox_max_id=0,
                unread_count=0,
                chat_photo=None,
                notify_settings=types.PeerNotifySettings(),
                bot_info=[],
                pts=0,
                slowmode_seconds=self.slowmode,
            ),
            chats=[],
            users=[],
        )


async def test_sync_destinations_registers_new_channels(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _DialogClient([_channel(900, "新频道", "newchan")], slowmode=30)

    result = await runtime.sync_destinations()
    assert result["added"] == 1
    assert result["total"] == 1

    async with db.read() as session:
        row = await session.scalar(select(Destination).where(Destination.channel_id == 900))
    assert row.title == "新频道"
    assert row.username == "newchan"
    assert row.slowmode_seconds == 30
    assert row.can_post is True
    assert row.last_synced_at is not None


async def test_sync_destinations_skips_dismissed_channels(db, settings):
    await _seed(db)
    async with db.write() as session:
        session.add(
            Destination(account_id=1, channel_id=900, title="移除过的", can_post=False, dismissed=True)
        )
    runtime = _runtime(settings, db)
    runtime.client = _DialogClient([_channel(900, "移除过的")])

    assert await runtime.sync_destinations() == {"added": 0, "updated": 0, "lost": 0, "total": 1}
    async with db.read() as session:
        row = await session.scalar(select(Destination).where(Destination.channel_id == 900))
    assert row.dismissed is True, "a channel the user removed must not come back on its own"
    assert row.can_post is False


async def test_sync_destinations_flags_lost_posting_rights(db, settings):
    await _seed(db)
    async with db.write() as session:
        session.add(Destination(account_id=1, channel_id=901, title="旧频道", can_post=True))
    runtime = _runtime(settings, db)
    runtime.client = _DialogClient([])

    result = await runtime.sync_destinations()
    assert result["lost"] == 1
    async with db.read() as session:
        row = await session.scalar(select(Destination).where(Destination.channel_id == 901))
    assert row.can_post is False


async def test_transfer_progress_is_attributed_to_the_delivery_that_caused_it(db, settings):
    """A busy account must not look like progress for an unrelated thread."""
    await _seed(db)
    runtime = _runtime(settings, db)

    runtime._on_transfer_progress("download 1", 10, 10, 100)
    assert runtime.thread_progress == {}, "no owner in scope, nothing to attribute"

    token = THREAD_OWNER.set(77)
    try:
        runtime._on_transfer_progress("download 2", 20, 20, 100)
    finally:
        THREAD_OWNER.reset(token)

    assert set(runtime.thread_progress) == {77}
    assert runtime.thread_progress[77] == runtime.last_transfer_at


async def test_a_history_flood_does_not_stop_the_transfers(db, settings):
    """Catch-up used to write the account's flood window.

    A GetHistory penalty then parked every worker for its duration, which is why
    sixty of the eighty-nine FloodWaits in an eight hour sample arrived while no
    file was moving at all.
    """
    await _seed(db)
    runtime = _runtime(settings, db)

    runtime.note_history_flood(30)

    assert runtime.history_left() > 0
    # Nothing a worker looks at has changed.
    assert runtime.throttled_for() == 0
    async with db.read() as session:
        account = await session.get(Account, 1)
        assert account.status == "online"
        assert account.flood_until is None


async def test_the_history_path_slows_down_after_a_penalty(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    ceiling = runtime.history_pacer.rate

    runtime.note_history_flood(5)
    runtime.note_history_flood(5)

    # Two penalties inside the shrink window are a trend, not noise.
    assert runtime.history_pacer.rate < ceiling


async def test_catchup_leaves_telegram_alone_while_history_is_throttled(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)

    class _Untouchable:
        def __getattr__(self, name):
            raise AssertionError(f"the client was used for {name}")

    runtime.client = _Untouchable()
    runtime.note_history_flood(60)

    assert await runtime.catchup_source(SourceRef(id=1, channel_id=111, access_hash=222, title="s")) == 0


async def test_the_history_wait_gives_up_when_the_window_outlasts_the_budget(db, settings, monkeypatch):
    await _seed(db)
    runtime = _runtime(settings, db)
    clock = {"t": 1000.0}
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: clock["t"])

    async def fake_sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr(runtime_module.asyncio, "sleep", fake_sleep)

    runtime.history_left = lambda: max(0.0, 1005.0 - clock["t"])
    assert await runtime._await_history(limit=30.0) is True
    assert clock["t"] == 1005.0

    clock["t"] = 1000.0
    runtime.history_left = lambda: 3600.0
    # A window longer than the budget gives up instead of blocking the loop.
    assert await runtime._await_history(limit=10.0) is False

async def _seed_audit(db, status: str):
    async with db.write() as session:
        session.add(Account(id=1, phone="+100", status="online"))
        session.add(Source(id=1, account_id=1, channel_id=111, title="src"))
        session.add(Destination(id=1, account_id=1, channel_id=222, access_hash=9, title="dst"))
        await session.flush()
        session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward"))
        await session.flush()
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=1,
                strategy="forward",
                status=status,
                origin="live",
                dst_channel_id=222,
                received_at=now(),
            )
        )


def _fake_audit(called: list[tuple[int, bool]]):
    async def fake(_client, _db, channel_id, _previous, **kwargs):
        called.append((int(channel_id), bool(kwargs.get("busy"))))
        return {
            "at": "now", "scanned": 0, "oldest": 0, "newest": 0, "baseline": 0,
            "missing": [], "missing_count": 0, "foreign": [], "foreign_count": 0,
        }

    return fake


async def test_an_audit_tells_the_comparison_a_send_is_in_flight(db, settings, monkeypatch):
    # Ids are written to the row when a part settles, so a channel with a send in
    # flight holds messages the ledger cannot know about yet. The audit still runs --
    # a busy channel is the one most worth watching -- but it is told to judge only
    # what the ledger could already hold.
    await _seed_audit(db, D_SENDING)
    runtime = _runtime(settings, db)
    called: list[tuple[int, bool]] = []
    monkeypatch.setattr(runtime_module.reconcile, "audit", _fake_audit(called))
    assert await runtime.audit_destinations() == 1
    assert called == [(222, True)]


async def test_an_audit_of_an_idle_channel_judges_everything(db, settings, monkeypatch):
    await _seed_audit(db, D_SENT)
    runtime = _runtime(settings, db)
    called: list[tuple[int, bool]] = []
    monkeypatch.setattr(runtime_module.reconcile, "audit", _fake_audit(called))
    assert await runtime.audit_destinations() == 1
    assert called == [(222, False)]


async def test_a_failed_dialog_scan_asks_for_a_quick_retry(db, settings):
    """One bad page must not hide a new channel for a whole interval."""
    from telethon import errors as tg_errors

    await _seed(db)
    runtime = _runtime(settings, db)

    class BrokenDialogs:
        def iter_dialogs(self, limit=None):
            async def walk():
                raise tg_errors.RpcCallFailError(request=None)
                yield  # pragma: no cover

            return walk()

    runtime.client = BrokenDialogs()
    assert (await runtime.sync_destinations())['failed'] == 1



async def test_a_catchup_pays_the_history_pacer_once_per_page(db, settings):
    """A 250-message backlog is three GetHistory pages, not one pacer slot."""
    await _seed(db)
    runtime = _runtime(settings, db)
    paced: list[int] = []

    async def fake_pace() -> None:
        paced.append(1)

    runtime._pace = fake_pace

    class FakeClient:
        def iter_messages(self, *args, **kwargs):
            async def pages():
                for index in range(250):
                    yield SimpleNamespace(id=index + 1, message="x", grouped_id=None, action=None, media=None)

            return pages()

    class FakeIngestor:
        async def enqueue(self, source, messages, origin):
            return {"created": 0}

    runtime.client = FakeClient()
    runtime.ingestor = FakeIngestor()
    ref = SourceRef(
        id=1, channel_id=111, access_hash=42, title="busy", last_msg_id=0, head_msg_id=250, baselined=True
    )

    await runtime.catchup_source(ref)
    # One before the first request, then one after each full 100-message page.
    assert len(paced) == 3
