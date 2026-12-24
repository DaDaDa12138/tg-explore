"""Part topology and exact range reads.

The streamer is the only place that turns Telegram documents back into one
file. A hole or an overlap in the part table must raise, never be papered over
by shifting the next part's bytes into the requested offset.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.library.cache import MissingPart
from app.library.stream import LibraryStreamer, parts_of


class FakeCache:
    chunk_bytes = 8

    def __init__(self) -> None:
        self.blocks: dict[tuple[int, int], bytes] = {}

    def path_for(self, library_id, sha256, part_idx, chunk_idx, **identity) -> Path:
        return Path("/nonexistent-fake-cache") / str(library_id) / str(part_idx) / f"{chunk_idx}.bin"

    @asynccontextmanager
    async def lease_path(self, path):
        yield path

    async def get(
        self,
        *,
        library_id,
        sha256,
        part_idx,
        chunk_idx,
        loader,
        expected=None,
        **identity,
    ):
        key = (
            int(part_idx),
            int(chunk_idx),
            int(identity.get("message_id", 0)),
            int(identity.get("channel_id", 0)),
            str(identity.get("version", "")),
            int(identity.get("offset", 0)),
        )
        if key not in self.blocks:
            self.blocks[key] = await loader()
        return self.blocks[key]


class FakeMessage:
    def __init__(self, data: bytes, message_id: int) -> None:
        self.data = data
        self.id = int(message_id)
        self.document = SimpleNamespace(id=f"doc-{message_id}", size=len(data))


class FakeMessages:
    def __init__(self, payload: dict[int, bytes]) -> None:
        self.payload = payload
        self.calls: list[int] = []
        self.cache: dict[tuple[int, str], FakeMessage] = {}

    async def get(self, runtime, library, message_id, **kwargs):
        document_id = str(kwargs.get("document_id") or "")
        force = bool(kwargs.get("force"))
        key = (int(message_id), document_id)
        if not force and document_id and key in self.cache:
            return self.cache[key]
        self.calls.append(int(message_id))
        message = FakeMessage(self.payload[int(message_id)], int(message_id))
        observed = document_id or str(message.document.id)
        self.cache[(int(message_id), observed)] = message
        return message


class FakeSender:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int, int]] = []

    async def read_range(self, message, offset, length):
        data = getattr(message, "data", message)
        self.calls.append((len(data), int(offset), int(length)))
        return data[offset : offset + length]


class FakeRuntime:
    def __init__(self) -> None:
        self.client = object()
        self.sender = FakeSender()


def make_streamer(parts: list[dict], *, blob: bytes | None = None, size: int | None = None):
    payload = blob if blob is not None else bytes(range(256)) * 4
    total = size if size is not None else max((p["offset"] + p["length"] for p in parts), default=0)
    file_row = SimpleNamespace(id=1, sha256="deadbeef", parts_json=parts, size=total)
    library = SimpleNamespace(id=7, account_id=1)
    runtime = FakeRuntime()
    streamer = LibraryStreamer(
        db=None,
        runtimes={1: runtime},
        cache=FakeCache(),
        messages=FakeMessages(
            {
                p["message_id"]: payload[p["offset"] : p["offset"] + p["length"]]
                for p in parts
            }
        ),
    )
    return streamer, library, file_row, runtime


def contiguous(parts: int = 2, length: int = 100) -> list[dict]:
    return [
        {"idx": i, "offset": i * length, "length": length, "message_id": 10 + i}
        for i in range(parts)
    ]


@pytest.mark.asyncio
async def test_iter_range_reads_across_part_boundaries():
    streamer, library, row, _ = make_streamer(contiguous())
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 0, 200):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[:200]


@pytest.mark.asyncio
async def test_iter_range_supports_partial_and_suffix_ranges():
    streamer, library, row, _ = make_streamer(contiguous())
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 125, 75):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[125:200]
    tail = bytearray()
    async for chunk in streamer.iter_range(library, row, 190, 10):
        tail.extend(chunk)
    assert bytes(tail) == (bytes(range(256)) * 4)[190:200]


@pytest.mark.asyncio
async def test_iter_range_refuses_a_gap_instead_of_shortening_the_body():
    parts = [
        {"idx": 0, "offset": 0, "length": 100, "message_id": 10},
        {"idx": 1, "offset": 200, "length": 100, "message_id": 11},
    ]
    streamer, library, row, _ = make_streamer(parts)
    with pytest.raises(MissingPart):
        async for _chunk in streamer.iter_range(library, row, 50, 200):
            pass


@pytest.mark.asyncio
async def test_iter_range_refuses_overlapping_parts():
    parts = [
        {"idx": 0, "offset": 0, "length": 150, "message_id": 10},
        {"idx": 1, "offset": 100, "length": 200, "message_id": 11},
    ]
    streamer, library, row, _ = make_streamer(parts)
    with pytest.raises(MissingPart):
        async for _chunk in streamer.iter_range(library, row, 120, 60):
            pass


@pytest.mark.asyncio
async def test_iter_range_refuses_a_range_before_the_first_part():
    parts = [{"idx": 0, "offset": 100, "length": 100, "message_id": 10}]
    streamer, library, row, _ = make_streamer(parts)
    with pytest.raises(MissingPart):
        async for _chunk in streamer.iter_range(library, row, 0, 20):
            pass


@pytest.mark.asyncio
async def test_read_exact_uses_the_same_contiguity_rules():
    parts = [
        {"idx": 0, "offset": 0, "length": 100, "message_id": 10},
        {"idx": 1, "offset": 200, "length": 100, "message_id": 11},
    ]
    streamer, library, row, _ = make_streamer(parts)
    with pytest.raises(MissingPart):
        await streamer.read_exact(library, row, 50, 200)
    assert await streamer.read_exact(library, row, 0, 100) == (bytes(range(256)) * 4)[:100]


@pytest.mark.asyncio
async def test_read_exact_never_asks_for_a_negative_local_offset():
    parts = [
        {"idx": 0, "offset": 0, "length": 100, "message_id": 10},
        {"idx": 1, "offset": 100, "length": 100, "message_id": 11},
    ]
    streamer, library, row, runtime = make_streamer(parts)
    out = await streamer.read_exact(library, row, 50, 100)
    assert out == (bytes(range(256)) * 4)[50:150]
    assert all(offset >= 0 and length > 0 for _size, offset, length in runtime.sender.calls)


def test_parts_of_rejects_duplicate_indexes():
    row = SimpleNamespace(
        parts_json=[
            {"idx": 0, "offset": 0, "length": 10, "message_id": 1},
            {"idx": 0, "offset": 10, "length": 10, "message_id": 2},
        ]
    )
    with pytest.raises(MissingPart):
        parts_of(row)


def test_parts_of_rejects_zero_length_parts():
    row = SimpleNamespace(parts_json=[{"idx": 0, "offset": 0, "length": 0, "message_id": 1}])
    with pytest.raises(MissingPart):
        parts_of(row)


@pytest.mark.asyncio
async def test_read_exact_trims_an_overreading_transport():
    class OverreadingSender(FakeSender):
        async def read_range(self, message, offset, length):
            data = getattr(message, "data", message)
            return data[offset : offset + int(length) + 8]

    streamer, library, row, runtime = make_streamer(contiguous(parts=1, length=100))
    runtime.sender = OverreadingSender()
    data = await streamer.read_exact(library, row, 10, 50)
    assert data == (bytes(range(256)) * 4)[10:60]


@pytest.mark.asyncio
async def test_stream_passes_document_version_to_the_cache():
    seen = []

    class RecordingCache(FakeCache):
        async def get(self, **kwargs):
            seen.append(kwargs)
            return await super().get(**kwargs)

    streamer, library, row, _ = make_streamer(contiguous(parts=1, length=100))
    streamer.cache = RecordingCache()
    row.mtime_ns = 123456789
    row.tg_file_id = "document-1"
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 0, 10):
        out.extend(chunk)
    assert len(out) == 10
    assert seen
    assert seen[0]["version"]
    assert seen[0]["document_id"] == "doc-10"
    assert seen[0]["part_length"] == 100


def test_parts_of_rejects_missing_message_id():
    row = SimpleNamespace(parts_json=[{"idx": 0, "offset": 0, "length": 10}])
    with pytest.raises(MissingPart):
        parts_of(row)


@pytest.mark.asyncio
async def test_stream_passes_per_part_document_identity_to_the_cache():
    seen = []

    class RecordingCache(FakeCache):
        async def get(self, **kwargs):
            seen.append(kwargs)
            return await super().get(**kwargs)

    parts = [
        {
            "idx": 0,
            "offset": 0,
            "length": 100,
            "message_id": 10,
            "channel_id": 777001,
            "document_id": 111,
            "document_size": 100,
        },
        {
            "idx": 1,
            "offset": 100,
            "length": 100,
            "message_id": 11,
            "channel_id": 777001,
            "document_id": 222,
            "document_size": 100,
        },
    ]
    streamer, library, row, _ = make_streamer(parts)
    streamer.cache = RecordingCache()
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 0, 200):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[:200]
    assert {item["document_id"] for item in seen} == {"111", "222"}
    assert {item["channel_id"] for item in seen} == {777001}
    assert {item["part_idx"] for item in seen} == {0, 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "negative_start",
        "negative_length",
        "beyond_size",
        "gap",
        "overlap",
        "duplicate_idx",
        "negative_document_size",
        "account_mismatch",
        "channel_mismatch",
        "document_size_mismatch",
        "document_size_mismatch_legacy",
    ],
)
async def test_invalid_reads_are_rejected_locally_before_metadata_or_payload(case):
    parts = contiguous(parts=2, length=100)
    size = None
    library_extra = {}
    start, length = 0, 100
    if case == "negative_start":
        start = -1
    elif case == "negative_length":
        length = -1
    elif case == "beyond_size":
        size = 50
        length = 100
    elif case == "gap":
        parts = [
            {"idx": 0, "offset": 0, "length": 100, "message_id": 10},
            {"idx": 1, "offset": 200, "length": 100, "message_id": 11},
        ]
        start, length = 50, 200
    elif case == "overlap":
        parts = [
            {"idx": 0, "offset": 0, "length": 150, "message_id": 10},
            {"idx": 1, "offset": 100, "length": 100, "message_id": 11},
        ]
        start, length = 120, 60
    elif case == "duplicate_idx":
        parts = [
            {"idx": 0, "offset": 0, "length": 100, "message_id": 10},
            {"idx": 0, "offset": 100, "length": 100, "message_id": 11},
        ]
    elif case == "negative_document_size":
        parts[0]["document_size"] = -1
    elif case == "account_mismatch":
        parts[0]["remote_account_id"] = 2
    elif case == "channel_mismatch":
        parts[0]["channel_id"] = 777002
        library_extra["channel_id"] = 777001
    elif case == "document_size_mismatch":
        parts[0]["document_id"] = 123
        parts[0]["document_size"] = 99
    elif case == "document_size_mismatch_legacy":
        parts[0]["document_size"] = 99

    streamer, library, row, runtime = make_streamer(parts, size=size)
    for key, value in library_extra.items():
        setattr(library, key, value)
    messages = streamer.messages
    with pytest.raises(MissingPart):
        async for _chunk in streamer.iter_range(library, row, start, length):
            pass
    assert messages.calls == []
    assert runtime.sender.calls == []


@pytest.mark.asyncio
async def test_only_touched_legacy_parts_need_metadata_resolution():
    parts = contiguous(parts=3, length=100)
    for part in parts[:2]:
        part["document_id"] = 1000 + part["idx"]
        part["document_size"] = 100
    streamer, library, row, runtime = make_streamer(parts)
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 0, 100):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[:100]
    assert streamer.messages.calls == [10]

    out.clear()
    async for chunk in streamer.iter_range(library, row, 250, 50):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[250:300]
    assert streamer.messages.calls == [10, 12]


@pytest.mark.asyncio
async def test_all_touched_legacy_parts_are_resolved_before_the_first_byte():
    parts = contiguous(parts=2, length=100)
    streamer, library, row, _runtime = make_streamer(parts)
    seen_before_first_byte: list[int] = []
    async for _chunk in streamer.iter_range(library, row, 50, 100):
        seen_before_first_byte = list(streamer.messages.calls)
        break
    assert seen_before_first_byte == [10, 11]


def test_parts_of_rejects_weak_legacy_numeric_types_and_overflow():
    base = {"idx": 0, "offset": 0, "length": 10, "message_id": 10}
    cases = [
        ("length", True),
        ("length", 10.0),
        ("length", "10"),
        ("message_id", 2**63),
        ("offset", -1),
        ("document_size", 2**63),
        ("channel_id", True),
        ("remote_account_id", 2**64),
    ]
    for field, value in cases:
        row = SimpleNamespace(parts_json=[{**base, field: value}])
        with pytest.raises(MissingPart) as raised:
            parts_of(row)
        message = str(raised.value)
        assert "part 0" in message and field in message


def test_parts_of_rejects_marked_user_or_group_channel_ids():
    for value in (-123, -100777001):
        row = SimpleNamespace(
            parts_json=[
                {"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": value}
            ]
        )
        with pytest.raises(MissingPart) as raised:
            parts_of(row)
        assert "channel_id is not a channel peer" in str(raised.value)


def test_parts_of_rejects_unknown_channel_duplicate_messages():
    row = SimpleNamespace(
        parts_json=[
            {"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": 0},
            {"idx": 1, "offset": 10, "length": 10, "message_id": 10, "channel_id": 777001},
        ]
    )
    with pytest.raises(MissingPart) as raised:
        parts_of(row)
    assert "duplicate message identity" in str(raised.value)


def test_parts_of_rejects_a_third_duplicate_in_an_earlier_channel():
    row = SimpleNamespace(
        parts_json=[
            {"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": 777001},
            {"idx": 1, "offset": 10, "length": 10, "message_id": 10, "channel_id": 777002},
            {"idx": 2, "offset": 20, "length": 10, "message_id": 10, "channel_id": 777001},
        ]
    )
    with pytest.raises(MissingPart) as raised:
        parts_of(row)
    assert "duplicate message identity" in str(raised.value)


def test_parts_of_rejects_raw_and_marked_duplicate_channel_messages():
    from app.telegram.peers import marked_channel_id

    raw = 777001
    marked = marked_channel_id(raw)
    row = SimpleNamespace(
        parts_json=[
            {"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": marked},
            {"idx": 1, "offset": 10, "length": 10, "message_id": 10, "channel_id": raw},
        ]
    )
    with pytest.raises(MissingPart) as raised:
        parts_of(row)
    assert "duplicate message identity" in str(raised.value)


@pytest.mark.asyncio
async def test_plan_is_reused_without_reloading_parts(monkeypatch):
    parts = contiguous(parts=2, length=100)
    for part in parts:
        part["document_id"] = 1000 + part["idx"]
        part["document_size"] = 100
    streamer, library, row, runtime = make_streamer(parts)
    plan = await streamer.build_read_plan(library, row, 0, 200, parts=parts)
    assert plan.identity_locked is True
    assert plan.touched_parts

    async def fail_load(*_args, **_kwargs):
        raise AssertionError("load_parts must not be called when a plan is supplied")

    monkeypatch.setattr("app.library.stream.load_parts", fail_load)
    # Simulate a database snapshot change after the plan was built: the
    # existing plan must still serve its own immutable parts.
    row.parts_json = [
        {"idx": 0, "offset": 0, "length": 50, "message_id": 99, "document_id": 999, "document_size": 50}
    ]
    out = bytearray()
    async for chunk in streamer.iter_range(library, row, 0, 200, plan=plan):
        out.extend(chunk)
    assert bytes(out) == (bytes(range(256)) * 4)[:200]
    assert runtime.sender.calls


@pytest.mark.asyncio
async def test_plan_fails_closed_when_file_snapshot_changes():
    parts = contiguous(parts=2, length=100)
    for part in parts:
        part["document_id"] = 1000 + part["idx"]
        part["document_size"] = 100
    streamer, library, row, runtime = make_streamer(parts)
    plan = await streamer.build_read_plan(library, row, 0, 200, parts=parts)
    row.size = 300
    with pytest.raises(MissingPart, match="file snapshot"):
        async for _chunk in streamer.iter_range(library, row, 0, 200, plan=plan):
            pass
    assert runtime.sender.calls == []


@pytest.mark.asyncio
async def test_plan_fails_closed_when_library_scope_changes():
    parts = contiguous(parts=2, length=100)
    for part in parts:
        part["document_id"] = 1000 + part["idx"]
        part["document_size"] = 100
    streamer, library, row, runtime = make_streamer(parts)
    plan = await streamer.build_read_plan(library, row, 0, 200, parts=parts)

    library.account_id = 999
    with pytest.raises(MissingPart, match="another account"):
        async for _chunk in streamer.iter_range(library, row, 0, 200, plan=plan):
            pass

    library.account_id = 1
    library.channel_id = 777002
    with pytest.raises(MissingPart, match="another channel"):
        async for _chunk in streamer.iter_range(library, row, 0, 200, plan=plan):
            pass
    assert runtime.sender.calls == []


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _FakeScalars(self._rows)


class _FakeRead:
    def __init__(self, rows):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _query):
        return _FakeResult(self._rows)


class _FakeDB:
    def __init__(self, rows):
        self._rows = rows

    def read(self):
        return _FakeRead(self._rows)


async def test_load_parts_never_borrows_empty_uuid_or_parts_json_for_concrete_version():
    from app.library.stream import load_parts

    file_row = SimpleNamespace(
        id=1,
        version_uuid="v2",
        parts_json=[{"idx": 0, "offset": 0, "length": 4, "message_id": 9}],
        size=4,
    )
    with pytest.raises(MissingPart, match="refusing an empty-UUID or parts_json fallback"):
        await load_parts(_FakeDB([]), file_row)


async def test_load_parts_keeps_legacy_empty_uuid_fallback():
    from app.library.stream import load_parts

    file_row = SimpleNamespace(
        id=1,
        version_uuid="",
        parts_json=[{"idx": 0, "offset": 0, "length": 4, "message_id": 9}],
        size=4,
    )
    parts = await load_parts(_FakeDB([]), file_row)
    assert [part["message_id"] for part in parts] == [9]
