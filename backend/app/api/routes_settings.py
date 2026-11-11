"""Runtime settings: proxy configuration, connectivity test, read-only tuning."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from telethon.sessions import StringSession
from telethon.tl import functions

from app.api.deps import current_user, get_app_config, get_box, get_db, get_login, get_runtimes
from app.api.schemas import ProxyTestOut, ProxyUpdateOut, SettingsSummaryOut
from app.config import Settings
from app.db.session import Database
from app.security.crypto import SecretBox
from app.settings_store import (
    PROXY_KEY,
    decrypt_proxy,
    get_proxy_public,
    get_proxy_record,
    save_proxy,
    save_setting,
    validate_proxy,
)
from app.telegram.client import build_client
from app.telegram.errors import classify
from app.telegram.login import LoginManager
from app.telegram.runtime import RuntimeManager

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/settings", tags=["settings"])

PROBE_TIMEOUT = 15.0


class ProxyPayload(BaseModel):
    mode: str = "none"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""
    secret: str = ""


class ProxyTestPayload(ProxyPayload):
    # When true the stored proxy is tested instead of the one in the body.
    use_saved: bool = False


def _settings_summary(settings: Settings) -> dict[str, Any]:
    return {
        "api": {
            "api_id": settings.telegram_api_id,
            "public_api": settings.uses_public_api,
        },
        "transfer": {
            "upload_streams": settings.upload_streams,
            "download_streams": settings.download_streams,
            "download_gate": settings.download_gate,
            "premium_upload_streams": settings.premium_upload_streams,
            "premium_download_streams": settings.premium_download_streams,
            "premium_download_gate": settings.premium_download_gate,
            "stream_transfers": settings.stream_transfers,
            "catchup_interval": settings.catchup_interval,
            "folder_sync_interval": settings.folder_sync_interval,
            "destination_sync_interval": settings.destination_sync_interval,
            "per_dest_rate": settings.per_dest_rate,
            "per_account_rate": round(settings.per_account_rate * 60, 2),
            "max_attempts": settings.max_attempts,
            "worker_concurrency": settings.worker_concurrency,
            "dedupe_window_days": settings.dedupe_window_days,
        },
        "env_proxy": bool(settings.telegram_proxy),
    }


async def _probe(settings: Settings, proxy: dict[str, Any] | None) -> dict[str, Any]:
    """Connect through the given proxy and ask Telegram for the nearest DC."""
    client = build_client(
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        session=StringSession(),
        device_model=settings.telegram_device_model,
        system_version=settings.telegram_system_version,
        catch_up=False,
        proxy=proxy,
    )
    started = time.perf_counter()
    try:
        await asyncio.wait_for(client.connect(), timeout=PROBE_TIMEOUT)
        result = await asyncio.wait_for(client(functions.help.GetNearestDcRequest()), timeout=PROBE_TIMEOUT)
    except Exception as exc:  # every failure is reported to the UI
        error = classify(exc)
        message = error.message
        if error.code in ("NETWORK", "UNKNOWN", "RPC_ERROR"):
            message = f"无法通过该代理连接 Telegram：{message}"
        return {"ok": False, "code": error.code, "error": message, "latency_ms": None, "dc": None}
    finally:
        try:
            await client.disconnect()
        except Exception:  # best effort
            pass
    return {
        "ok": True,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "dc": result.this_dc,
        "nearest_dc": result.nearest_dc,
        "country": result.country,
        "error": None,
    }


async def _candidate(
    payload: ProxyPayload, db: Database, box: SecretBox
) -> dict[str, Any] | None:
    """Merge the submitted form with stored secrets so a blank field keeps working."""
    if getattr(payload, "use_saved", False) or payload.mode == "none":
        return decrypt_proxy(await get_proxy_record(db), box)
    stored = await get_proxy_record(db)
    candidate: dict[str, Any] = {
        "mode": payload.mode,
        "host": payload.host.strip(),
        "port": payload.port,
        "username": payload.username.strip(),
    }
    if payload.password:
        candidate["password"] = payload.password
    if payload.secret:
        candidate["secret"] = payload.secret
    same_endpoint = (
        stored.get("mode") == payload.mode
        and (stored.get("host") or "").strip() == candidate["host"]
        and int(stored.get("port") or 0) == int(payload.port or 0)
    )
    if same_endpoint:
        if not candidate.get("password") and stored.get("password_enc"):
            try:
                candidate["password"] = box.decrypt(stored["password_enc"])
            except ValueError:
                pass
        if not candidate.get("secret") and stored.get("secret_enc"):
            try:
                candidate["secret"] = box.decrypt(stored["secret_enc"])
            except ValueError:
                pass
    return candidate


@router.get("", response_model=SettingsSummaryOut)
async def read_settings(
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    return {"proxy": await get_proxy_public(db), **_settings_summary(settings)}


@router.post("/proxy/test", response_model=ProxyTestOut)
async def test_proxy(
    payload: ProxyTestPayload,
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    candidate = await _candidate(payload, db, box)
    problems = validate_proxy(payload.model_dump()) if not payload.use_saved else []
    if problems:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "；".join(problems))
    return await _probe(settings, candidate)


@router.put("/proxy", response_model=ProxyUpdateOut)
async def update_proxy(
    payload: ProxyPayload,
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    settings: Settings = Depends(get_app_config),
    runtimes: RuntimeManager = Depends(get_runtimes),
    login: LoginManager = Depends(get_login),
    _user=Depends(current_user),
):
    problems = validate_proxy(payload.model_dump())
    if problems:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "；".join(problems))

    candidate = await _candidate(payload, db, box)
    if candidate is not None:
        probe = await _probe(settings, candidate)
        if not probe["ok"]:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, probe["error"] or "代理不可用")

    previous = await get_proxy_record(db)
    public = await save_proxy(db, box, payload.model_dump())
    login.proxy = candidate
    try:
        await runtimes.apply_proxy(candidate)
    except Exception as exc:  # roll back to the last working config
        log.exception("applying the new proxy failed, rolling back")
        await save_setting(db, PROXY_KEY, previous)
        restored = decrypt_proxy(previous, box)
        login.proxy = restored
        await runtimes.apply_proxy(restored)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"应用代理失败，已恢复原配置：{exc}") from exc
    log.info("proxy updated (mode=%s)", payload.mode)
    return {"proxy": public, "restarted": len(runtimes.runtimes)}
