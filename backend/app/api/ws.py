"""WebSocket stream of runtime events for the dashboard."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.db.models import AdminUser
from app.security.auth import SESSION_COOKIE

log = logging.getLogger(__name__)

router = APIRouter()

# A socket is long-lived, so the cookie is re-checked on this cadence: logout or a
# 2FA change has to close an open stream, not only fail the next HTTP request.
REVALIDATE_SECONDS = 60


async def _session_ok(websocket: WebSocket, user_id: int) -> bool:
    auth = websocket.app.state.auth
    token = websocket.cookies.get(SESSION_COOKIE)
    if auth.read_session(token) != user_id:
        return False
    async with websocket.app.state.db.read() as session:
        user = await session.get(AdminUser, user_id)
    return user is not None and auth.read_session_version(token) == (user.session_version or 0)


@router.websocket("/ws/events")
async def events_socket(websocket: WebSocket) -> None:
    auth = websocket.app.state.auth
    user_id = auth.read_session(websocket.cookies.get(SESSION_COOKIE))
    if user_id is None or not await _session_ok(websocket, user_id):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    bus = websocket.app.state.bus
    raw_since = websocket.query_params.get("since")
    since: int | None = None
    if raw_since is not None:
        try:
            since = max(0, int(raw_since))
        except ValueError:
            since = None

    async def pump() -> None:
        async for event in bus.stream(since=since):
            await websocket.send_json(event)

    # Two tasks: one pushes events, one waits for the client.  A handler that only
    # pushed would never notice a close frame, and uvicorn would keep the process
    # alive until Docker ran out of patience and killed it (exit 137).
    sender = asyncio.create_task(pump(), name="ws-events-sender")
    try:
        while True:
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=REVALIDATE_SECONDS)
            except asyncio.TimeoutError:
                if await _session_ok(websocket, user_id):
                    continue
                log.info("closing event stream: session %s was revoked", user_id)
                await websocket.close(code=4401)
                break
            if message["type"] == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        log.debug("websocket closed unexpectedly", exc_info=True)
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
