"""Telegram error classification.

Everything the pipeline needs to make a decision lives here, so the queue and the
API can stay free of Telethon imports.
"""
from __future__ import annotations

from dataclasses import dataclass

from telethon import errors

# Codes that mean the stored session will never work again: the UI has to ask for
# a fresh login instead of retrying.
SESSION_DEAD_CODES = frozenset({"SESSION_REVOKED", "SESSION_DUPLICATED"})


@dataclass(slots=True)
class TgError:
    code: str
    message: str
    retryable: bool = False
    flood_seconds: int = 0
    fatal: bool = False  # session/permission is gone, stop trying


def classify(exc: BaseException) -> TgError:
    if isinstance(exc, errors.FloodWaitError):
        return TgError("FLOOD_WAIT", f"Telegram 限流，需等待 {exc.seconds}s", True, exc.seconds)
    if isinstance(exc, errors.SlowModeWaitError):
        return TgError("SLOW_MODE", f"目标频道慢速模式，需等待 {exc.seconds}s", True, exc.seconds)
    if isinstance(exc, errors.FloodError):
        # FLOOD_PREMIUM_WAIT: non-premium accounts are throttled (not banned) when
        # they ask for too many file chunks at once. Treat it as a short wait.
        return TgError("FLOOD_WAIT", f"Telegram 限流，需等待 {exc.seconds}s", True, exc.seconds)
    if isinstance(exc, errors.ChatForwardsRestrictedError):
        return TgError("CHAT_FORWARDS_RESTRICTED", "该频道禁止转发")
    if isinstance(exc, errors.MediaEmptyError):
        return TgError("MEDIA_EMPTY", "媒体已失效或不可访问")
    if isinstance(exc, errors.FileReferenceExpiredError):
        return TgError("FILE_REFERENCE_EXPIRED", "文件引用过期", True)
    if isinstance(exc, errors.ChatWriteForbiddenError):
        return TgError("CHAT_WRITE_FORBIDDEN", "没有该频道的发帖权限", fatal=True)
    if isinstance(exc, (errors.ChannelPrivateError, errors.ChannelInvalidError)):
        return TgError("CHANNEL_PRIVATE", "频道不可访问（已退出或被封）", fatal=True)
    if isinstance(exc, errors.ChatAdminRequiredError):
        return TgError("CHAT_ADMIN_REQUIRED", "需要管理员权限", fatal=True)
    if isinstance(exc, errors.AuthKeyDuplicatedError):
        # Almost always means the same session string is running on two hosts at
        # once (a copied data directory is the usual culprit). Telegram kills the
        # key for good, so this needs a fresh login.
        return TgError(
            "SESSION_DUPLICATED",
            "该账号的会话在另一台主机上同时使用，已被 Telegram 作废；"
            "请确认其它主机上的本项目已停止，然后重新登录",
            fatal=True,
        )
    if isinstance(exc, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
                        errors.UserDeactivatedError, errors.UserDeactivatedBanError)):
        return TgError("SESSION_REVOKED", "登录状态已失效，请重新登录", fatal=True)
    if isinstance(exc, errors.RPCError):
        return TgError("RPC_ERROR", f"{exc.__class__.__name__}: {exc}", True)
    if isinstance(exc, (TimeoutError, OSError, ConnectionError)):
        return TgError("NETWORK", f"网络错误: {str(exc) or type(exc).__name__}", True)
    return TgError("UNKNOWN", f"{exc.__class__.__name__}: {exc}", True)
