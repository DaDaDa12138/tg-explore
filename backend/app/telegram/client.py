"""Thin wrapper around Telethon's TelegramClient."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telethon import TelegramClient
from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate, MTProtoSender
from telethon.sessions import StringSession
from telethon.tl import functions
from telethon.tl.alltlobjects import LAYER
from telethon.tl.functions.messages import (
    GetDiscussionMessageRequest,
    GetHistoryRequest,
    GetRepliesRequest,
)
from telethon.tl.functions.updates import GetChannelDifferenceRequest, GetDifferenceRequest

from app import __version__

log = logging.getLogger(__name__)

# How long one request may wait for an answer before it is abandoned. Every GetFile on
# the live install answers in under three seconds and a flood arrives as an error, not
# as silence, so a minute is far past anything healthy.
REQUEST_DEADLINE = 60.0

# Update differences and history pages are read-only and can legitimately take longer
# than a send. They get a wider deadline and, crucially, never trigger a session
# rebuild: rebuilding on a slow GetChannelDifference re-arms the channel-difference
# loop, which then floods and logs the same warning again (Telethon issue #4142).
READ_DEADLINE = 300.0

READ_REQUESTS = (
    GetChannelDifferenceRequest,
    GetDifferenceRequest,
    GetHistoryRequest,
    GetRepliesRequest,
    GetDiscussionMessageRequest,
)

# Telethon's own default. Passing it per call keeps FloodWait inside the update loop
# instead of surfacing it, which is what makes the loop retry the same pts for ever.
DIFF_FLOOD_THRESHOLD = 60

# Rebuild at most one session per window: a wedged connection times out every request
# that is in flight at once, and they all notice at the same moment.
REBUILD_COOLDOWN = 60.0


class PacedClient(TelegramClient):
    """A client whose requests have a deadline, and whose silent sessions get rebuilt.

    Telethon's `timeout` bounds the socket work, not the wait for an answer. On
    2026-11-01 at 21:21 a DC4 file stopped dead at 90%: the server had just asked for a
    resend (Telethon's "Server resent the older message ..., ignoring" was the last
    thing it wrote), then stopped answering on all three connections while TCP stayed
    established and the peer kept acknowledging writes. `is_connected()` still said
    True, so the account watchdog saw nothing to do, and sixteen downloaders plus
    sixteen uploaders waited on futures that could never resolve: twenty minutes of
    silence with a 1.1 GB file at 90%, not one line in the log to say why.

    A deadline turns that into a `TimeoutError`, which the chunk and part retries
    already know how to handle, and asks Telethon to rebuild the session -- the only
    thing that clears a wedged one, because a live socket never reports an error.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.request_deadline = REQUEST_DEADLINE
        # None, not 0.0: on a freshly booted host time.monotonic() can be
        # smaller than the cooldown, which would suppress the very first
        # rebuild and leave the wedged session in place.
        self._rebuilt_at: float | None = None

    async def _call(self, sender, request, ordered: bool = False, flood_sleep_threshold=None):
        read = isinstance(request, READ_REQUESTS)
        if read:
            # The update loop owns these. A FloodWait here must be slept, not thrown:
            # Telethon answers it by ending the difference without advancing pts, and
            # the next gap asks for the same pts again -- the 08:05 warning storm.
            threshold = DIFF_FLOOD_THRESHOLD if isinstance(
                request, (GetChannelDifferenceRequest, GetDifferenceRequest)
            ) else flood_sleep_threshold
            try:
                return await asyncio.wait_for(
                    super()._call(sender, request, ordered, threshold),
                    timeout=max(self.request_deadline, READ_DEADLINE),
                )
            except TimeoutError:
                # Read-only: retrying is free and a rebuild would only make the update
                # loop ask for the same difference again.
                raise TimeoutError(
                    f"no answer from Telegram in {max(self.request_deadline, READ_DEADLINE):.0f}s"
                ) from None
        try:
            return await asyncio.wait_for(
                super()._call(sender, request, ordered, flood_sleep_threshold),
                timeout=self.request_deadline,
            )
        except TimeoutError:
            self._rebuild(sender, request)
            # asyncio raises a bare TimeoutError, whose str() is empty, and every layer
            # above logs the message: 2026-11-02 16:05 the catch-up line read
            # "网络错误: " with nothing after the colon, which says nothing at all.
            raise TimeoutError(f"no answer from Telegram in {self.request_deadline:.0f}s") from None

    async def _create_exported_sender(self, dc_id: int):
        """Create a media-DC sender and close it when authorization fails.

        Telethon 1.x connects the borrowed sender before exporting auth.  If
        ExportAuthorizationRequest raises (Telegram's transient
        RpcCallFailError is common), the half-built sender is never stored and
        its send/recv loops are destroyed while still pending.  That was the
        F038-09 warning.  Keep Telethon's normal path, but always disconnect on
        any failure so the borrowed connection has one owner and one cleanup.
        """
        dc = await self._get_dc(dc_id)
        sender = MTProtoSender(None, loggers=self._log)
        try:
            await sender.connect(
                self._connection(
                    dc.ip_address,
                    dc.port,
                    dc.id,
                    loggers=self._log,
                    proxy=self._proxy,
                    local_addr=self._local_addr,
                )
            )
            self._log[__name__].info("Exporting auth for new borrowed sender in %s", dc)
            auth = await self(functions.auth.ExportAuthorizationRequest(dc_id))
            self._init_request.query = functions.auth.ImportAuthorizationRequest(
                id=auth.id, bytes=auth.bytes
            )
            request = functions.InvokeWithLayerRequest(LAYER, self._init_request)
            await sender.send(request)
            return sender
        except BaseException:
            try:
                await sender.disconnect()
            except Exception:
                log.debug("borrowed sender disconnect after failed export failed", exc_info=True)
            raise

    def _rebuild(self, sender, request: Any) -> None:
        """Ask for a new session, once, however many requests timed out together."""
        now = time.monotonic()
        if self._rebuilt_at is not None and now - self._rebuilt_at < REBUILD_COOLDOWN:
            return
        self._rebuilt_at = now
        name = "a batch of requests" if isinstance(request, list) else type(request).__name__
        log.warning(
            "%s went unanswered for %.0fs; rebuilding the Telegram session",
            name,
            self.request_deadline,
        )
        # Telethon's own recovery path: it closes the socket, resets the message state
        # and re-sends whatever was still pending, so the ranges that timed out arrive
        # on the new session instead of being lost. It also refuses to start a second
        # rebuild while one is running.
        start = getattr(sender, "_start_reconnect", None)
        if start is not None:
            start(TimeoutError("no answer from Telegram"))


def proxy_kwargs(proxy: dict[str, Any] | None) -> dict[str, Any]:
    """Translate our proxy config into TelegramClient keyword arguments."""
    if not proxy:
        return {}
    mode = str(proxy.get("mode") or "none").lower()
    host = str(proxy.get("host") or "").strip()
    port = int(proxy.get("port") or 0)
    if mode == "none" or not host or not port:
        return {}
    if mode == "mtproxy":
        secret = str(proxy.get("secret") or "")
        if not secret:
            return {}
        return {"connection": ConnectionTcpMTProxyRandomizedIntermediate, "proxy": (host, port, secret)}
    if mode not in ("socks5", "http"):
        log.warning("unknown proxy mode %r, connecting directly", mode)
        return {}
    settings: dict[str, Any] = {"proxy_type": mode, "addr": host, "port": port, "rdns": True}
    if proxy.get("username"):
        settings["username"] = str(proxy["username"])
    if proxy.get("password"):
        settings["password"] = str(proxy["password"])
    return {"proxy": settings}


def build_client(
    *,
    api_id: int,
    api_hash: str,
    session: StringSession | None = None,
    device_model: str = "TG Copy",
    system_version: str = "Linux",
    # Telethon's catch-up walks every channel with getChannelDifference in a tight
    # loop and has no throttle; the runtime has its own paced catch-up loop.
    catch_up: bool = False,
    proxy: dict[str, Any] | None = None,
) -> PacedClient:
    return PacedClient(
        session or StringSession(),
        api_id,
        api_hash,
        device_model=device_model,
        system_version=system_version,
        app_version=__version__,
        # Never sleep inside Telethon: FloodWait must surface so the queue can
        # schedule a retry and keep the rest of the pipeline responsive.
        flood_sleep_threshold=0,
        connection_retries=5,
        retry_delay=2,
        auto_reconnect=True,
        request_retries=5,
        # The socket timeout; the deadline that covers the wait for an answer lives in
        # PacedClient, because Telethon does not bound that wait at all.
        timeout=30,
        catch_up=catch_up,
        **proxy_kwargs(proxy),
    )


def session_string(client: TelegramClient) -> str:
    return client.session.save()


def dc_id(client: TelegramClient) -> int | None:
    return getattr(client.session, "dc_id", None)
