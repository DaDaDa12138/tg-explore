"""Periodic cleanup of bookkeeping tables.

`dedupe` grows by one row per delivered message and nothing ever removed old
entries, and `backfill_jobs` keeps a row per manual backfill forever. Neither is
user data, so both are pruned on a schedule.
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, select, update

from app.db.models import (
    D_FAILED,
    D_SENT,
    D_SKIPPED,
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_FINISHED,
    JOB_RUNNING,
    BackfillJob,
    Dedupe,
    Delivery,
    HostSample,
    Route,
    TrafficBucket,
)
from app.db.session import Database
from app.utils import human_bytes, now

log = logging.getLogger(__name__)


async def reset_running_jobs(db: Database) -> int:
    """A job cannot survive a restart, so anything still "running" is a leftover."""
    async with db.write() as session:
        result = await session.execute(
            update(BackfillJob)
            .where(BackfillJob.status == JOB_RUNNING)
            .values(status=JOB_FAILED, error="interrupted by a restart", finished_at=now())
        )
    count = result.rowcount or 0
    if count:
        log.info("marked %s interrupted backfill job(s) as failed", count)
    return count


def sweep_temp(media_dir: Path, hours: float, depth: int = 1) -> int:
    """Delete temp files nothing has touched for a while.

    A failed delivery keeps its bytes so the retry can resume, which means the
    directory only grows while something is still retrying. The file of a row that
    was skipped, or of a rule that no longer exists, would sit there for good.

    Each account writes into media/<account_id>/, so the root is walked one level
    deep by default; pass depth=0 to sweep only the directory given.
    """
    cutoff = time.time() - max(1.0, float(hours or 0.0)) * 3600.0
    removed = 0
    freed = 0
    try:
        entries = list(media_dir.iterdir())
    except OSError:
        return 0
    for path in entries:
        if path.is_dir():
            # Each account keeps its own subtree: media/<account_id>/. Sweeping the
            # root alone would never look inside it.
            if depth > 0:
                removed += sweep_temp(path, hours, depth - 1)
            continue
        try:
            stat = path.stat()
            if stat.st_mtime > cutoff:
                continue
            path.unlink()
        except OSError:
            continue
        removed += 1
        freed += stat.st_size
    if removed:
        log.info("maintenance: swept %s stale temp file(s), %s freed", removed, human_bytes(freed))
    return removed


async def prune_once(
    db: Database,
    dedupe_days: int,
    job_days: int = 30,
    delivery_days: int = 0,
    traffic_days: int = 0,
) -> dict[str, int]:
    """Drop stale bookkeeping rows.

    - dedupe fingerprints older than the dedupe window;
    - finished backfill jobs older than job_days;
    - deliveries whose route was deleted (older builds did not always cascade),
      so the dashboard totals stay honest;
    - deliveries older than delivery_days when retention is enabled;
    - hourly traffic buckets and host samples older than traffic_days.
    """
    dedupe_cutoff = now() - timedelta(days=max(1, dedupe_days))
    job_cutoff = now() - timedelta(days=max(1, job_days))
    async with db.write() as session:
        dedupe_result = await session.execute(delete(Dedupe).where(Dedupe.created_at < dedupe_cutoff))
        job_result = await session.execute(
            delete(BackfillJob).where(
                BackfillJob.status.in_((JOB_FINISHED, JOB_FAILED, JOB_CANCELLED)),
                BackfillJob.finished_at.is_not(None),
                BackfillJob.finished_at < job_cutoff,
            )
        )
        orphan_result = await session.execute(delete(Delivery).where(~Delivery.route_id.in_(select(Route.id))))
        old_result = None
        if delivery_days > 0:
            delivery_cutoff = now() - timedelta(days=delivery_days)
            old_result = await session.execute(
                delete(Delivery).where(
                    Delivery.status.in_((D_SENT, D_SKIPPED, D_FAILED)),
                    Delivery.received_at < delivery_cutoff,
                )
            )
        traffic_result = None
        sample_result = None
        if traffic_days > 0:
            traffic_cutoff = now() - timedelta(days=traffic_days)
            traffic_result = await session.execute(
                delete(TrafficBucket).where(TrafficBucket.bucket < traffic_cutoff)
            )
            sample_result = await session.execute(
                delete(HostSample).where(HostSample.taken_at < traffic_cutoff)
            )
    removed = {
        "dedupe": dedupe_result.rowcount or 0,
        "jobs": job_result.rowcount or 0,
        "orphans": orphan_result.rowcount or 0,
        "deliveries": (old_result.rowcount or 0) if old_result is not None else 0,
        "traffic": (traffic_result.rowcount or 0) if traffic_result is not None else 0,
        "host_samples": (sample_result.rowcount or 0) if sample_result is not None else 0,
    }
    if any(removed.values()):
        log.info(
            "maintenance: pruned %s dedupe rows, %s backfill jobs, %s orphaned, "
            "%s old deliveries, %s traffic buckets and %s host samples",
            removed["dedupe"],
            removed["jobs"],
            removed["orphans"],
            removed["deliveries"],
            removed["traffic"],
            removed["host_samples"],
        )
    return removed
