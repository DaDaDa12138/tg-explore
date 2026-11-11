"""Error classification: every branch decides how the queue reacts."""
from app.telegram.errors import classify
from telethon import errors


def test_premium_flood_is_a_short_wait_not_a_failure():
    # Telegram answers FLOOD_PREMIUM_WAIT when a non-premium account opens too many
    # GetFile requests; it subclasses FloodError, not FloodWaitError.
    error = errors.FloodPremiumWaitError(request=None, capture=3)
    result = classify(error)

    assert result.code == "FLOOD_WAIT"
    assert result.retryable is True
    assert result.flood_seconds == 3
    assert result.fatal is False


def test_slow_mode_is_not_mistaken_for_a_plain_flood():
    result = classify(errors.SlowModeWaitError(request=None, capture=11))

    assert result.code == "SLOW_MODE"
    assert result.flood_seconds == 11


def test_forwards_restricted_is_retryable_so_the_sender_can_fall_back():
    result = classify(errors.ChatForwardsRestrictedError(request=None))

    assert result.code == "CHAT_FORWARDS_RESTRICTED"
    assert result.fatal is False


def test_a_revoked_session_is_fatal():
    result = classify(errors.AuthKeyUnregisteredError(request=None))

    assert result.code == "SESSION_REVOKED"
    assert result.fatal is True


def test_a_bare_timeout_still_says_what_it_was():
    # asyncio raises TimeoutError with no message at all, and 2026-11-02 16:05 logged
    # "catch-up failed for 2.5次元日常 🍉: 网络错误: " -- nothing after the colon.
    result = classify(TimeoutError())

    assert result.code == "NETWORK"
    assert result.message.endswith("TimeoutError")


def test_a_duplicated_session_says_another_host_is_using_it():
    # Copying the data directory to a second host leaves both processes sharing one
    # auth key; Telegram then kills the key and only a fresh login recovers.
    result = classify(errors.AuthKeyDuplicatedError(request=None))

    assert result.code == "SESSION_DUPLICATED"
    assert result.fatal is True
    assert "另一台主机" in result.message
