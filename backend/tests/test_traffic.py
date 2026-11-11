"""Traffic accounting: hourly buckets, the billing cycle and the host counters."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.api import routes_traffic
from app.db.models import Account, Destination, Route, TrafficBucket
from app.obs import traffic
from app.traffic_store import (
    cycle_window,
    forecast,
    host_usage,
    load_traffic,
    quota_used,
    record_sample,
    save_traffic,
    zone,
)
from app.utils import now
from fastapi import HTTPException
from sqlalchemy import select

GB = 1024**3
SHANGHAI = zone("Asia/Shanghai")


async def _rows(db):
    async with db.read() as session:
        return (await session.scalars(select(TrafficBucket).order_by(TrafficBucket.account_id))).all()


async def test_the_meter_attributes_bytes_to_the_rule_and_the_delivery(db):
    meter = traffic.TrafficMeter()
    route_token = traffic.CURRENT_ROUTE.set(7)
    delivery_token = traffic.CURRENT_DELIVERY.set(31)
    try:
        meter.add(1, down=1000)
        meter.add(1, up=250)
        traffic.CURRENT_DELIVERY.reset(delivery_token)
        meter.add(2, down=10)
    finally:
        traffic.CURRENT_ROUTE.reset(route_token)

    assert meter.take_delivery(31) == (1000, 250)
    assert meter.take_delivery(31) == (0, 0), "bytes are handed over once"
    assert await meter.flush(db) == 2
    rows = await _rows(db)
    assert [(row.account_id, row.route_id, row.down_bytes, row.up_bytes) for row in rows] == [
        (1, 7, 1000, 250),
        (2, 7, 10, 0),
    ]


async def test_flushing_the_same_hour_twice_adds_up(db):
    meter = traffic.TrafficMeter()
    hour = traffic.hour_of(now())
    meter.add(1, down=100)
    assert await meter.flush(db) == 1
    meter.add(1, down=50)
    assert await meter.flush(db) == 1

    rows = await _rows(db)
    assert len(rows) == 1, "the same account, rule and hour share one row"
    assert rows[0].bucket == hour
    assert (rows[0].down_bytes, rows[0].up_bytes) == (150, 0)


async def test_a_failed_flush_keeps_its_buckets_for_the_next_tick(db):
    class BrokenDb:
        def write(self):
            raise RuntimeError("database is locked")

    meter = traffic.TrafficMeter()
    meter.add(1, down=100)
    with pytest.raises(RuntimeError):
        await meter.flush(BrokenDb())
    assert meter.pending() == 1, "a failed write must not lose the bytes"

    assert await meter.flush(db) == 1
    rows = await _rows(db)
    assert rows[0].down_bytes == 100


def test_the_cycle_starts_on_the_reset_day_in_local_time():
    at = datetime(2026, 10, 28, 6, 30)
    start, end = cycle_window(1, at, SHANGHAI)
    assert start == datetime(2026, 9, 30, 16, 0), "Oct 1st 00:00 in Shanghai is Sep 30th 16:00 UTC"
    assert end == datetime(2026, 10, 31, 16, 0)

    start, end = cycle_window(28, at, SHANGHAI)
    assert start == datetime(2026, 10, 27, 16, 0)
    assert end == datetime(2026, 11, 27, 16, 0)

    early = datetime(2026, 10, 2, 0, 0)
    start, _end = cycle_window(28, early, SHANGHAI)
    assert start == datetime(2026, 9, 27, 16, 0), "before the reset day the previous cycle is still open"


def test_a_reset_day_past_the_end_of_february_clamps_to_the_28th():
    start, end = cycle_window(31, datetime(2026, 3, 5, 0, 0), SHANGHAI)
    assert start == datetime(2026, 2, 27, 16, 0), "Feb 28th 00:00 Shanghai"
    assert end == datetime(2026, 3, 30, 16, 0)


def test_quota_used_follows_the_direction_the_provider_bills():
    assert quota_used(100, 20, "up") == 20
    assert quota_used(100, 20, "down") == 100
    assert quota_used(100, 20, "total") == 120


def _cycle(days: int = 30) -> tuple[datetime, datetime]:
    start = datetime(2026, 10, 1, 0, 0)
    return start, start + timedelta(days=days)


def test_a_forecast_needs_a_quota_and_a_cycle_that_has_run_a_while():
    start, end = _cycle()
    assert forecast(GB, 0, start, end, start + timedelta(days=5)) is None, "no quota, nothing to forecast"
    early = start + timedelta(hours=2)
    assert forecast(GB, 100 * GB, start, end, early) is None, "two hours of data is noise"


def test_a_forecast_extrapolates_the_pace_to_the_whole_cycle():
    start, end = _cycle()
    # 10 GB on day 5 of a 30 day cycle is 2 GB a day, so 60 GB by the reset.
    pace = forecast(10 * GB, 100 * GB, start, end, start + timedelta(days=5))
    assert pace is not None
    assert pace["per_day"] == 2 * GB
    assert pace["projected"] == 60 * GB
    assert pace["over"] is False
    assert pace["remaining"] == 90 * GB
    assert pace["days_left"] == pytest.approx(45.0, abs=0.1)
    assert pace["exhausts_at"].endswith("Z"), "tagged UTC so the browser reads it right"


def test_a_forecast_flags_a_cycle_that_will_not_fit():
    start, end = _cycle()
    # 40 GB on day 5 is 8 GB a day: 240 GB by the reset, against a 100 GB quota.
    pace = forecast(40 * GB, 100 * GB, start, end, start + timedelta(days=5))
    assert pace is not None
    assert pace["over"] is True
    assert pace["ratio"] == pytest.approx(2.4, abs=0.01)
    assert pace["days_left"] == pytest.approx(7.5, abs=0.1)


def test_a_cycle_that_has_not_moved_promises_nothing():
    start, end = _cycle()
    pace = forecast(0, 100 * GB, start, end, start + timedelta(days=5))
    assert pace is not None
    assert pace["days_left"] is None, "no pace, no exhaustion date"
    assert pace["over"] is False


async def test_host_samples_are_deltas_until_the_machine_reboots(db):
    first = await record_sample(db, 1000, 500, iface="eth0", boot_id="a")
    assert (first["down"], first["up"]) == (0, 0), "the first reading only sets the baseline: those bytes predate us"

    second = await record_sample(db, 1500, 700, iface="eth0", boot_id="a")
    assert (second["down"], second["up"]) == (500, 200)

    restarted = await record_sample(db, 100, 50, iface="eth0", boot_id="a")
    assert (restarted["down"], restarted["up"]) == (100, 50), "a counter that went backwards restarted"

    rebooted = await record_sample(db, 400, 300, iface="eth0", boot_id="b")
    assert (rebooted["down"], rebooted["up"]) == (400, 300), "a new boot id is a new baseline"

    usage = await host_usage(db)
    assert usage["samples"] == 4
    assert (usage["down"], usage["up"]) == (1000, 550)
    assert usage["iface"] == "eth0"


async def _seed(db):
    async with db.write() as session:
        session.add(Account(phone="+10000000004", username="nick"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
        session.add(Route(account_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        hour = traffic.hour_of(now())
        session.add(TrafficBucket(account_id=1, route_id=1, bucket=hour, down_bytes=2 * GB, up_bytes=GB))
        session.add(TrafficBucket(account_id=1, route_id=0, bucket=hour, down_bytes=100 * 1024 * 1024))


async def _overview(db, settings, days=30):
    return await routes_traffic.traffic_overview(
        days=days,
        bucket="auto",
        db=db,
        settings=settings,
        runtimes=SimpleNamespace(meter=None),
        _user=None,
    )


async def test_the_overview_names_accounts_and_rules(db, settings):
    await _seed(db)
    body = await _overview(db, settings)

    assert body["totals"]["cycle"]["total"] == 3 * GB + 100 * 1024 * 1024
    assert body["accounts"][0]["name"] == "nick"
    assert body["accounts"][0]["total"] == 3 * GB + 100 * 1024 * 1024
    names = {row["id"]: row["name"] for row in body["routes"]}
    assert names[1] == "目标频道"
    assert names[0] == "未归属（缩略图 / 预览 / 测速）"
    assert body["quota"]["basis"] == "project", "no host sampler yet"
    assert body["host"]["available"] is False
    assert len(body["series"]) == 31, "30 days of buckets, today included"
    assert body["series"][-1]["total"] == 3 * GB + 100 * 1024 * 1024


async def test_the_quota_prefers_the_host_counters(db, settings):
    await _seed(db)
    await record_sample(db, 0, 0, iface="eth0", boot_id="a")
    await record_sample(db, 4 * GB, 6 * GB, iface="eth0", boot_id="a")
    await save_traffic(db, {**(await load_traffic(db)), "quota_bytes": 10 * GB, "quota_direction": "up"})

    body = await _overview(db, settings)
    assert body["quota"]["basis"] == "host"
    assert body["quota"]["used"] == 6 * GB, "the plan bills what leaves the box"
    assert body["quota"]["ratio"] == 0.6
    assert body["other"] == 10 * GB - (3 * GB + 100 * 1024 * 1024)


async def test_the_overview_carries_a_forecast_only_when_it_can_be_trusted(db, settings):
    await _seed(db)
    body = await _overview(db, settings)
    assert body["quota"]["forecast"] is None, "no quota configured yet"

    await save_traffic(db, {**(await load_traffic(db)), "quota_bytes": 100 * GB, "quota_direction": "total"})
    body = await _overview(db, settings)
    pace = body["quota"]["forecast"]
    assert pace is not None
    assert set(pace) == {
        "per_day",
        "projected",
        "remaining",
        "days_elapsed",
        "days_total",
        "days_left",
        "exhausts_at",
        "over",
        "ratio",
    }
    assert pace["projected"] >= body["quota"]["used"], "a positive pace never projects below what is already used"


async def test_calibrating_without_host_samples_is_a_conflict(db, settings):
    with pytest.raises(HTTPException) as caught:
        await routes_traffic.calibrate_host(
            routes_traffic.CalibratePayload(host_total_gb=8.0), db=db, settings=settings, _user=None
        )
    assert caught.value.status_code == 409


async def test_calibration_shifts_the_cycle_without_rewriting_history(db, settings):
    await _seed(db)
    await record_sample(db, 0, 0, iface="eth0", boot_id="a")
    await record_sample(db, 4 * GB, 6 * GB, iface="eth0", boot_id="a")
    await save_traffic(db, {**(await load_traffic(db)), "quota_bytes": 10 * GB, "quota_direction": "up"})

    result = await routes_traffic.calibrate_host(
        routes_traffic.CalibratePayload(host_total_gb=8.0), db=db, settings=settings, _user=None
    )
    assert result["measured"] == 10 * GB
    assert result["offset"] == -2 * GB

    body = await _overview(db, settings)
    assert body["quota"]["used"] == 4 * GB
    assert body["quota"]["offset"] == -2 * GB
    assert body["host"]["cycle"]["measured"] == 10 * GB, "the raw measurement is still shown"
    assert body["other"] == 10 * GB - (3 * GB + 100 * 1024 * 1024), (
        "a calibration offset is not traffic from another program"
    )
    assert (await host_usage(db))["down"] == 4 * GB, "calibration never rewrites samples"


async def test_an_unknown_direction_is_rejected(db, settings):
    with pytest.raises(HTTPException) as caught:
        await routes_traffic.update_traffic_settings(
            routes_traffic.TrafficSettingsPayload(quota_gb=1.0, quota_direction="sideways", reset_day=1),
            db=db,
            settings=settings,
            _user=None,
        )
    assert caught.value.status_code == 400


async def test_a_new_reset_day_drops_a_stale_calibration(db, settings):
    await record_sample(db, 0, 0, iface="eth0", boot_id="a")
    await record_sample(db, GB, GB, iface="eth0", boot_id="a")
    await save_traffic(
        db,
        {
            **(await load_traffic(db)),
            "quota_bytes": 10 * GB,
            "reset_day": 1,
            "offset_bytes": 5 * GB,
            "offset_cycle": cycle_window(1, now(), SHANGHAI)[0].isoformat(),
        },
    )
    saved = await routes_traffic.update_traffic_settings(
        routes_traffic.TrafficSettingsPayload(quota_gb=10.0, quota_direction="up", reset_day=15),
        db=db,
        settings=settings,
        _user=None,
    )
    assert saved["offset_bytes"] == 0, "an offset belongs to one cycle only"


def _request(authorization: str = ""):
    return SimpleNamespace(headers={"authorization": authorization}, query_params={})


async def test_the_host_endpoint_is_invisible_without_a_token(db, settings):
    with pytest.raises(HTTPException) as caught:
        await routes_traffic.push_host_sample(
            routes_traffic.HostSamplePayload(rx=1, tx=1), _request(), db=db, settings=settings
        )
    assert caught.value.status_code == 404, "an unset token keeps the endpoint dark, like /metrics"


async def test_the_host_endpoint_refuses_a_bad_token(db, settings):
    guarded = settings.model_copy(update={"metrics_token": "s3cret"})
    with pytest.raises(HTTPException) as caught:
        await routes_traffic.push_host_sample(
            routes_traffic.HostSamplePayload(rx=1, tx=1), _request("Bearer nope"), db=db, settings=guarded
        )
    assert caught.value.status_code == 403


async def test_the_host_endpoint_records_a_reading(db, settings):
    guarded = settings.model_copy(update={"metrics_token": "s3cret"})
    await routes_traffic.push_host_sample(
        routes_traffic.HostSamplePayload(rx=900, tx=400, iface="ens3", boot_id="a"),
        _request("Bearer s3cret"),
        db=db,
        settings=guarded,
    )
    body = await routes_traffic.push_host_sample(
        routes_traffic.HostSamplePayload(rx=1900, tx=900, iface="ens3", boot_id="a"),
        _request("Bearer s3cret"),
        db=db,
        settings=guarded,
    )
    assert body["ok"] is True
    assert (body["down"], body["up"]) == (1000, 500)
    usage = await host_usage(db)
    assert usage["iface"] == "ens3"
    assert (usage["down"], usage["up"]) == (1000, 500)


async def test_the_overview_reports_the_data_volume(db, settings):
    await _seed(db)
    body = await _overview(db, settings)

    space = body["disk"]
    assert space["volume"]["total"] > 0
    assert space["project"]["bytes"] > 0, "the seeded database file lives on this volume"
    assert [item["key"] for item in space["project"]["categories"]] == ["database", "backups", "thumbs", "media", "rss", "logs", "other"]
    assert space["host"]["available"] is False, "no sampler has pushed a disk reading yet"


async def test_a_host_sample_can_carry_the_disk_and_docker(db, settings):
    guarded = settings.model_copy(update={"metrics_token": "s3cret"})
    disk_payload = routes_traffic.HostDiskPayload(
        path="/",
        total=68 * GB,
        used=20 * GB,
        free=48 * GB,
        docker=routes_traffic.HostDockerPayload(
            images=8 * GB,
            images_reclaimable=6 * GB,
            containers=GB,
            volumes=100 * 1024 * 1024,
            cache=GB,
        ),
    )
    await routes_traffic.push_host_sample(
        routes_traffic.HostSamplePayload(rx=1000, tx=500, iface="ens3", boot_id="a", disk=disk_payload),
        _request("Bearer s3cret"),
        db=db,
        settings=guarded,
    )
    # A sampler that only knows about counters must not erase the disk picture.
    await routes_traffic.push_host_sample(
        routes_traffic.HostSamplePayload(rx=2000, tx=900, iface="ens3", boot_id="a"),
        _request("Bearer s3cret"),
        db=db,
        settings=guarded,
    )

    body = await _overview(db, guarded)
    host = body["disk"]["host"]
    assert host["available"] is True
    assert (host["total"], host["used"], host["free"]) == (68 * GB, 20 * GB, 48 * GB)
    assert host["docker"]["images_reclaimable"] == 6 * GB
    assert host["stale"] is False


async def test_the_rule_list_carries_its_cycle_traffic(db, settings):
    await _seed(db)
    routes = await routes_routes_list(db, settings)
    assert routes[0]["stats"]["traffic"] == {
        "down": 2 * GB,
        "up": GB,
        "total": 3 * GB,
    }, "the rule card shows what this rule cost, not what the account cost"


async def routes_routes_list(db, settings):
    from app.api import routes_routes

    return await routes_routes.list_routes(account_id=1, db=db, settings=settings, _user=None)

async def test_shutting_down_writes_the_buckets_still_in_memory(db, settings):
    # Every redeploy used to drop up to one flush interval of bytes: the rows were
    # written as each file settled, the buckets were not, so the project total drifted
    # below what the delivery rows said (0.94 GB over one day of deploys).
    from app.obs.events import EventBus
    from app.telegram.runtime import RuntimeManager

    manager = RuntimeManager(settings=settings, db=db, box=None, bus=EventBus())
    token = traffic.CURRENT_ROUTE.set(9)
    try:
        manager.meter.add(3, down=2048, up=64)
    finally:
        traffic.CURRENT_ROUTE.reset(token)
    assert manager.meter.pending() == 1

    await manager.stop_all()

    assert manager.meter.pending() == 0
    rows = await _rows(db)
    assert [(row.account_id, row.route_id, row.down_bytes, row.up_bytes) for row in rows] == [
        (3, 9, 2048, 64)
    ]
