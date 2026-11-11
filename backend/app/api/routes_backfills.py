"""Manual backfill jobs: progress, history and cancellation.

A backfill scans up to a few hundred messages per source, which can take minutes on
a slow connection. Doing that inside the HTTP request (the old behaviour) meant a
spinner with no feedback and no way to stop it, so jobs are rows now.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from app.api.deps import current_user, get_db
from app.api.schemas import BackfillCancelOut, BackfillListOut
from app.db.models import JOB_CANCELLED, JOB_RUNNING, BackfillJob, Route
from app.db.session import Database
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/backfills", tags=["backfills"])


def _serialise(job: BackfillJob) -> dict:
    # Plain dict, validated by response_model on the route: tests call the handler
    # directly and would otherwise have to know about Pydantic objects.
    return {
        "id": job.id,
        "route_id": job.route_id,
        "status": job.status,
        "total": job.total or 0,
        "done": job.done or 0,
        "skipped": job.skipped or 0,
        "error": job.error,
        "created_at": utc_iso(job.created_at),
        "finished_at": utc_iso(job.finished_at),
    }


@router.get("", response_model=BackfillListOut)
async def list_backfills(
    route_id: int | None = None,
    account_id: int | None = None,
    limit: int = 50,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    stmt = select(BackfillJob).order_by(BackfillJob.id.desc()).limit(max(1, min(limit, 200)))
    if route_id is not None:
        stmt = stmt.where(BackfillJob.route_id == route_id)
    if account_id is not None:
        # Jobs are owned by a rule, and rules belong to an account: without this a
        # second account would see (and could cancel) the first account's history.
        stmt = stmt.where(BackfillJob.route_id.in_(select(Route.id).where(Route.account_id == account_id)))
    async with db.read() as session:
        rows = (await session.scalars(stmt)).all()
    return {"items": [_serialise(job) for job in rows]}


@router.post("/{job_id}/cancel", response_model=BackfillCancelOut)
async def cancel_backfill(
    job_id: int,
    account_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        job = await session.get(BackfillJob, job_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
        if account_id is not None:
            owner = await session.scalar(select(Route.account_id).where(Route.id == job.route_id))
            if owner != account_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
        if job.status != JOB_RUNNING:
            return {"ok": False, "status": job.status}
        job.status = JOB_CANCELLED
        job.error = "已取消"
        job.finished_at = now()
    return {"ok": True, "status": JOB_CANCELLED}
