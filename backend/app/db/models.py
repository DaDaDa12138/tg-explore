"""SQLAlchemy models.

Everything is stored in UTC. SQLite has no native timezone type, so datetimes are
kept naive-but-UTC and converted at the API boundary.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.utils import now


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, nullable=False)


# --- account status values -------------------------------------------------
STATUS_OFFLINE = "offline"
STATUS_ONLINE = "online"
STATUS_NEED_LOGIN = "need_login"
STATUS_FLOOD = "flood"
STATUS_BANNED = "banned"

# --- delivery status values ------------------------------------------------
D_PENDING = "pending"
D_SENDING = "sending"
D_SENT = "sent"
D_FAILED = "failed"
D_SKIPPED = "skipped"

# --- backfill job status values -------------------------------------------
JOB_RUNNING = "running"
JOB_FINISHED = "finished"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"

# --- route modes -----------------------------------------------------------
MODE_FORWARD = "forward"
MODE_COPY = "copy"
MODE_REUPLOAD = "reupload"

# --- upload ceilings -------------------------------------------------------
# Telegram caps a regular account at 2 GB per file and a Premium one at 4 GB.
# The limit is per account, so every sender is built with the ceiling of the
# account it belongs to instead of a single global constant.
REGULAR_UPLOAD_BYTES = 2000 * 1024 * 1024
PREMIUM_UPLOAD_BYTES = 4000 * 1024 * 1024


class AdminUser(Base, TimestampMixin):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Two-factor login: the secret is encrypted with the app key, the recovery
    # codes are stored as hashes and burned on use.
    totp_secret_enc: Mapped[str | None] = mapped_column(Text)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"), nullable=False)
    totp_recovery: Mapped[list[str] | None] = mapped_column(JSON)
    # Bumped whenever every issued session cookie must stop working (logout, 2FA
    # change). The cookie carries the version it was signed with; a mismatch is a
    # revoked session. The server_default is what lets ALTER TABLE add the column
    # to an existing database.
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)


class Account(Base, TimestampMixin):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    tg_user_id: Mapped[int | None] = mapped_column(BigInteger)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    last_name: Mapped[str | None] = mapped_column(String(128))
    # Fernet-encrypted StringSession. Equivalent to the account password: never log it.
    session_enc: Mapped[str | None] = mapped_column(Text)
    dc_id: Mapped[int | None] = mapped_column(Integer)
    # Refreshed from get_me() at start-up and every ten minutes: a Premium
    # subscription doubles the per-file upload ceiling and lifts several limits.
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    premium_until: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default=STATUS_OFFLINE, nullable=False)
    # Operator switch: a paused account keeps its session and its rules but no worker
    # claims a delivery and no catch-up request is sent. Used when the account is
    # needed elsewhere (or its quota is being spent by hand) without deleting anything.
    paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    flood_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)

    folders: Mapped[list["Folder"]] = relationship(back_populates="account", cascade="all, delete-orphan")
    sources: Mapped[list["Source"]] = relationship(back_populates="account", cascade="all, delete-orphan")
    destinations: Mapped[list["Destination"]] = relationship(back_populates="account", cascade="all, delete-orphan")

    @property
    def display_name(self) -> str:
        parts = [p for p in (self.first_name, self.last_name) if p]
        return " ".join(parts) or (self.username or self.phone)

    @property
    def max_upload_bytes(self) -> int:
        """Per-file ceiling of this account (2 GB, or 4 GB with Premium)."""
        return PREMIUM_UPLOAD_BYTES if self.is_premium else REGULAR_UPLOAD_BYTES


class Folder(Base, TimestampMixin):
    """A Telegram dialog folder ("chat folder") of an account."""

    __tablename__ = "folders"
    __table_args__ = (UniqueConstraint("account_id", "folder_id", name="uq_folders_account_folder"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    folder_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # "filter" for a normal folder, "chatlist" for a shared/chatlist folder.
    kind: Mapped[str] = mapped_column(String(16), default="filter", nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    emoticon: Mapped[str | None] = mapped_column(String(16))
    peer_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    exclude_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)

    account: Mapped[Account] = relationship(back_populates="folders")
    sources: Mapped[list["Source"]] = relationship(secondary="folder_sources", back_populates="folders", lazy="selectin")


class FolderSource(Base):
    """Many-to-many: a channel can live in several folders."""

    __tablename__ = "folder_sources"
    __table_args__ = (UniqueConstraint("folder_id", "source_id", name="uq_folder_sources"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)


class Source(Base, TimestampMixin):
    """A channel/group we read from."""

    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("account_id", "channel_id", name="uq_sources_account_channel"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    access_hash: Mapped[int | None] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16), default="broadcast", nullable=False)
    is_member: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    can_read: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    noforwards: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Highest source message id that has been safely enqueued for delivery.
    last_msg_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # False until the cursor has been positioned once. A channel that was never
    # scanned must not replay its whole history into the destination.
    baselined: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    # Newest message id the channel is known to hold, taken for free from the
    # dialog list. `head_msg_id - last_msg_id` is the backlog: without it a source
    # that has fallen behind looks exactly like one that is simply quiet.
    head_msg_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    # Telegram's own age-gate flag on the channel, taken for free from the dialog
    # list. It is only a hint: an account that already enabled sensitive content
    # still has it set on channels it reads perfectly well (125 of account 2's 148),
    # so nothing may be gated on it — see `unreadable`.
    restricted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    # Proved by asking the channel for its newest message and getting nothing back:
    # no history request can ever succeed, whatever the flags say. 24 of account 2's
    # 477 sources are like this (age gate, region block, or no longer a member); they
    # used to look like a permanent backlog of up to 56273 messages.
    unreadable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    # Telegram's own sentence about why the channel is withheld from this account,
    # copied off the entity when the probe proved it unreadable. It is the only place
    # that tells an age gate apart from "this channel was banned for breaking the
    # rules", and it saves the operator from guessing.
    block_reason: Mapped[str | None] = mapped_column(String(255))
    # Last poll that reached the server, whether or not it found anything.
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    account: Mapped[Account] = relationship(back_populates="sources")
    folders: Mapped[list[Folder]] = relationship(secondary="folder_sources", back_populates="sources", lazy="selectin")

    @property
    def peer_id(self) -> int:
        """Telethon-style marked id for logs/debugging."""
        return int(f"-100{self.channel_id}")


class Destination(Base, TimestampMixin):
    """A channel the user can post to."""

    __tablename__ = "destinations"
    __table_args__ = (UniqueConstraint("account_id", "channel_id", name="uq_destinations_account_channel"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    access_hash: Mapped[int | None] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    can_post: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    slowmode_seconds: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Removed from the UI by the user: the periodic sync must not bring it back.
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    # Last time the channel was read back and compared with the delivery ledger.
    last_audit_at: Mapped[datetime | None] = mapped_column(DateTime)
    audit_json: Mapped[dict | None] = mapped_column(JSON)

    account: Mapped[Account] = relationship(back_populates="destinations")


class Route(Base, TimestampMixin):
    """Mapping of a folder (all its channels) or a single source to a destination.

    A route with `source_id` set overrides the folder-wide route for that channel.
    """

    __tablename__ = "routes"
    __table_args__ = (Index("ix_routes_lookup", "account_id", "destination_id", "enabled"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    folder_id: Mapped[int | None] = mapped_column(ForeignKey("folders.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    destination_id: Mapped[int] = mapped_column(ForeignKey("destinations.id", ondelete="CASCADE"), index=True)
    mode: Mapped[str] = mapped_column(String(16), default=MODE_FORWARD, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # {"keywords": [...], "blocked_keywords": [...], "min_length": 0}
    filter_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # {"prefix": "", "suffix": "", "silent": false, "drop_caption_links": false}
    transform_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Fall back to reupload when forwarding is rejected (noforwards channels).
    auto_reupload: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Append "source: <channel>" to copied / re-uploaded posts (forwards carry it natively).
    attribution: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    # Skip messages whose media fingerprint was already posted to this destination.
    dedupe: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    # Some channels keep the real payload in the comment thread of each post (a teaser
    # album in the channel, the full gallery in the linked group). With this on, one
    # post and its comments are fetched, de-duplicated and sent as a single ordered
    # unit — the next post cannot start before this one is fully delivered.
    include_comments: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime)
    paused_reason: Mapped[str | None] = mapped_column(Text)

    destination: Mapped[Destination] = relationship(lazy="joined")
    folder: Mapped[Folder | None] = relationship(lazy="joined")
    source: Mapped[Source | None] = relationship(lazy="joined")


class Delivery(Base, TimestampMixin):
    """One (route, source message) pair — the durable work queue."""

    __tablename__ = "deliveries"
    __table_args__ = (
        UniqueConstraint("route_id", "src_channel_id", "src_msg_id", name="uq_deliveries_msg"),
        Index("ix_deliveries_queue", "dst_channel_id", "status", "next_attempt_at", "id"),
        Index("ix_deliveries_route", "route_id", "status"),
        # The dashboard asks "how many went out in the last 24 hours" every five
        # seconds and the metrics scrape asks the same of failed rows; without these
        # both walk the whole table, which only grows with the retention window.
        Index("ix_deliveries_sent", "status", "sent_at"),
        Index("ix_deliveries_updated", "status", "updated_at"),
        # The 24-hour window is an OR over the two stamps, so SQLite needs an index
        # whose leading column is each one before it will union them ("MULTI-INDEX OR").
        Index("ix_deliveries_sent_at", "sent_at"),
        Index("ix_deliveries_updated_at", "updated_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    route_id: Mapped[int] = mapped_column(ForeignKey("routes.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id", ondelete="SET NULL"))
    src_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    src_msg_id: Mapped[int] = mapped_column(Integer, nullable=False)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    strategy: Mapped[str] = mapped_column(String(16), default=MODE_FORWARD, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=D_PENDING, nullable=False)
    # live | catchup | backfill — kept for stats and debugging.
    origin: Mapped[str] = mapped_column(String(16), default="live", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    dst_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    dst_msg_ids: Mapped[list[int] | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    # The first 200 characters of the post, so the delivery list can be searched by
    # what the post said instead of only by which channel it came from. Telegram keeps
    # the message; the row has to carry a copy or a search would need the network.
    preview: Mapped[str | None] = mapped_column(String(200))
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    # When a worker actually picked this row up. received_at -> started_at is queue
    # wait (an album can hold the destination for minutes), started_at -> sent_at is
    # the transfer itself; the two numbers mean very different things.
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    # started_at is overwritten on every retry, so a row that failed three times
    # looks like it waited ten seconds. This stamp is written once: received_at ->
    # first_claim_at is the real queue wait, and it is what the operator complains
    # about when a post shows up late.
    first_claim_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Wall-clock milliseconds spent inside _process, summed over attempts. Waiting
    # for a retry is not counted, so bytes / busy_ms is what this row actually
    # achieved rather than what the wall clock says (which includes backoff).
    busy_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Set for "post + comment thread" deliveries: {"root": id, "album": [ids], "done": n}.
    # "done" counts the albums already sent, so a retry resumes instead of re-posting.
    thread_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # photo | video | document | audio | album | text, copied from the root message
    # when the delivery is queued. The delivery list draws a media icon without
    # having to ask Telegram again (the source message may be long gone).
    media_kind: Mapped[str | None] = mapped_column(String(16))
    # Payload bytes this delivery moved (download + upload). Filled from the traffic
    # meter when the row is finished: a forward moves nothing, a reupload moves the
    # whole file twice (once down, once up), and a thread accumulates across batches.
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))


class Dedupe(Base):
    """Cross-channel content fingerprints, to avoid posting the same file twice."""

    __tablename__ = "dedupe"
    __table_args__ = (UniqueConstraint("account_id", "fingerprint", name="uq_dedupe_fingerprint"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(160), nullable=False)
    src_channel_id: Mapped[int | None] = mapped_column(BigInteger)
    src_msg_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class TrafficBucket(Base):
    """Bytes one account (and one rule) moved during one hour.

    Hourly granularity keeps the table small enough to answer any window with a
    single range scan while still showing a useful curve. There is deliberately no
    foreign key: deleting an account or a rule must not erase traffic that has
    already been paid for, so the rows outlive their owner and the console labels
    unknown ids as deleted. route_id 0 means the bytes cannot be attributed to a
    rule (diagnostic probes, thumbnail fetches).
    """

    __tablename__ = "traffic_buckets"
    __table_args__ = (
        UniqueConstraint("account_id", "route_id", "bucket", name="uq_traffic_bucket"),
        Index("ix_traffic_window", "bucket"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)
    route_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bucket: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))


class HostSample(Base):
    """One reading of the host's network counters, pushed by a cron on the host.

    A container cannot read the host's interface counters (procfs and sysfs both
    resolve /proc/net and /sys/class/net inside the reader's network namespace), so
    the numbers have to come from outside. Deltas are computed on arrival and kept
    on the row, which makes "how much since the cycle started" a plain SUM and makes
    a rebooted counter (or a changed boot_id) harmless.
    """

    __tablename__ = "host_samples"
    __table_args__ = (Index("ix_host_samples_time", "taken_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    taken_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    boot_id: Mapped[str | None] = mapped_column(String(64))
    iface: Mapped[str | None] = mapped_column(String(128))
    # Cumulative counters as the host reported them.
    rx_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    tx_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    # Difference to the previous sample (rx = download, tx = upload).
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    # Disk picture pushed by the same sampler: the filesystem that holds the data
    # volume plus `docker system df`. One JSON blob because it is only ever read as a
    # whole, and the shape may grow (another mount point, another docker number)
    # without a migration.
    # none_as_null keeps "the sampler did not report disk" a real NULL instead of
    # the four characters "null", which would otherwise look like a payload.
    disk_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class AppSetting(Base):
    """Small key/value store for runtime-editable settings (proxy, UI prefs, ...)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now, nullable=False)


class BackfillJob(Base, TimestampMixin):
    __tablename__ = "backfill_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    route_id: Mapped[int] = mapped_column(ForeignKey("routes.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    done: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)


class RssFeed(Base, TimestampMixin):
    """One RSS view over a set of channels the account follows.

    A feed is not a forwarding rule: it publishes whatever the chosen channels post,
    whether or not anything is copied anywhere. Which channels it covers lives in
    `rss_feed_sources`; `route_id` is only kept so feeds created before that change
    keep their address and their subscribers.
    """

    __tablename__ = "rss_feeds"

    id: Mapped[int] = mapped_column(primary_key=True)
    route_id: Mapped[int | None] = mapped_column(
        ForeignKey("routes.id", ondelete="CASCADE"), unique=True, index=True
    )
    # Denormalised so the feed can be served (and its media attributed to an account)
    # without joining anything on every poll.
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    title: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(String(1024))
    language: Mapped[str] = mapped_column(String(16), default="zh-CN", nullable=False, server_default=text("'zh-CN'"))
    max_items: Mapped[int] = mapped_column(Integer, default=50, nullable=False, server_default=text("50"))
    include_media: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    # Media above this size is not embedded at all: a reader would pull it through this
    # server, and a 2 GB video is not something a feed should hand out.
    media_max_bytes: Mapped[int] = mapped_column(
        BigInteger, default=50 * 1024 * 1024, nullable=False, server_default=text("52428800")
    )
    last_fetched_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetch_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    # When the feed was last filled from history. Null means a subscriber would still
    # land on an empty (or nearly empty) document, so the first read seeds it.
    seeded_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Feeds are not bound to a rule, so the spam filter that a rule applies is not in
    # the path any more; the feed keeps its own switch, on by default.
    block_ads: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))


class RssFeedSource(Base, TimestampMixin):
    """Which channels a feed publishes.

    One row per channel, so a feed can cover a single channel or a whole folder. The
    ingest path looks a message's channel up here, which is what makes RSS independent
    of forwarding rules.
    """

    __tablename__ = "rss_feed_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("rss_feeds.id", ondelete="CASCADE"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)

    __table_args__ = (UniqueConstraint("feed_id", "source_id", name="uq_rss_feed_sources"),)


class RssItem(Base, TimestampMixin):
    """One post as it appeared in the feed.

    The HTML body is rendered when the post is queued (that is the only moment the
    Telethon entities exist); media blocks are appended when the feed is requested,
    because their URLs depend on the public base URL.
    """

    __tablename__ = "rss_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("rss_feeds.id", ondelete="CASCADE"), index=True)
    src_channel_id: Mapped[int] = mapped_column(BigInteger)
    src_msg_id: Mapped[int] = mapped_column(Integer)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    channel_title: Mapped[str] = mapped_column(String(255), default="", nullable=False, server_default=text("''"))
    title: Mapped[str] = mapped_column(String(255), default="", nullable=False, server_default=text("''"))
    text: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    html: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default="")
    media_json: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    link: Mapped[str] = mapped_column(String(512), default="", nullable=False, server_default="")
    published_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    # When the source message was last edited. Null for the overwhelming majority:
    # edits are only noticed when the same post is recorded twice (a catch-up read),
    # because the pipeline does not subscribe to edit events.
    edited_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("feed_id", "src_channel_id", "src_msg_id", name="uq_rss_items_msg"),
        Index("ix_rss_items_feed_pub", "feed_id", "published_at"),
    )


class RssMedia(Base, TimestampMixin):
    """One stored object of one feed item, addressed by its sha1.

    No foreign keys on purpose: an item leaves the feed after its retention window,
    but the picture it carried must keep resolving for a reader that saved the URL
    months ago. `variant` is either `thumb` (small, kept forever) or `orig` (the
    bytes the channel published, expired by `expires_at`).
    """

    __tablename__ = "rss_media"

    id: Mapped[int] = mapped_column(primary_key=True)
    feed_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    item_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    src_channel_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    src_msg_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    idx: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    variant: Mapped[str] = mapped_column(String(8), default="thumb", nullable=False, server_default=text("'thumb'"))
    sha1: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    ext: Mapped[str] = mapped_column(String(8), default="jpg", nullable=False, server_default=text("'jpg'"))
    mime: Mapped[str] = mapped_column(
        String(128), default="image/jpeg", nullable=False, server_default=text("'image/jpeg'")
    )
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    # Set for originals only: the moment the bytes are dropped and /media starts
    # redirecting to the small copy. Null means "kept until the size budget says no".
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("feed_id", "item_id", "idx", "variant", name="uq_rss_media_slot"),
    )


# --- media library -------------------------------------------------------
# A library is one logical folder tree stored as Telegram documents in one
# channel. The channel holds opaque byte parts, not the tree: the SQLite rows
# below are the authoritative index that turns the parts back into files.
LIB_FILE_PENDING = "pending"
LIB_FILE_HASHING = "hashing"
LIB_FILE_UPLOADING = "uploading"
LIB_FILE_VERIFYING = "verifying"
LIB_FILE_DONE = "done"
LIB_FILE_FAILED = "failed"
LIB_FILE_SKIPPED = "skipped"

LIB_PART_PENDING = "pending"
LIB_PART_UPLOADING = "uploading"
LIB_PART_SENT = "sent"
LIB_PART_VERIFIED = "verified"
LIB_PART_FAILED = "failed"
# Durable send intent state for one part. The random_id is persisted before
# the network call, so a retry after a timeout reuses the same logical send.
LIB_PART_SEND_PREPARED = "prepared"
LIB_PART_SEND_SENDING = "sending"
LIB_PART_SEND_UNKNOWN = "unknown"
LIB_PART_SEND_SENT = "sent"

LIB_JOB_QUEUED = "queued"
LIB_JOB_SCANNING = "scanning"
LIB_JOB_RUNNING = "running"
LIB_JOB_PAUSED = "paused"
LIB_JOB_CANCELLED = "cancelled"
LIB_JOB_DONE = "done"
LIB_JOB_FAILED = "failed"
# Per-file verification evidence is separate from the upload lifecycle.
LIB_CHECK_QUEUED = "queued"
LIB_CHECK_RUNNING = "running"
LIB_CHECK_OK = "ok"
LIB_CHECK_FAILED = "failed"


class Library(Base, TimestampMixin):
    """One folder tree backed by one Telegram channel."""

    __tablename__ = "libraries"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # The destination row is a convenience link for the existing UI; the channel
    # fields are what the uploader actually uses and survive a destination delete.
    destination_id: Mapped[int | None] = mapped_column(
        ForeignKey("destinations.id", ondelete="SET NULL"), index=True
    )
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel_access_hash: Mapped[int | None] = mapped_column(BigInteger)
    channel_title: Mapped[str] = mapped_column(String(255), default="", nullable=False, server_default=text("''"))
    # 0 means "choose a safe value from the account's upload ceiling".
    part_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    verify_mode: Mapped[str] = mapped_column(String(16), default="sample", nullable=False, server_default=text("'sample'"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    # SHA-256 of the WebDAV token. The token itself is shown once and never stored.
    dav_token_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    dav_token_hint: Mapped[str] = mapped_column(String(16), default="", nullable=False, server_default=text("''"))
    dav_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    last_upload_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Fixed host folder for this library. Empty means "first configured import
    # root"; a write through WebDAV is rejected until a root is resolvable.
    root: Mapped[str] = mapped_column(String(1024), default="", nullable=False, server_default=text("''"))
    # Writes are opt-in per library even when LIBRARY_WRITE_ENABLED is on.
    writable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))
    # Drop-box folder inside `root`. Files placed here are queued automatically
    # and deleted after their Telegram copy verifies. Empty disables the inbox.
    watch_dir: Mapped[str] = mapped_column(String(1024), default="", nullable=False, server_default=text("''"))
    watch_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, server_default=text("0"))


class LibraryWatchSource(Base, TimestampMixin):
    """An external drop folder consumed by one library.

    Unlike the legacy single ``Library.watch_dir`` this may live outside the
    library's WebDAV root, which is what lets qBittorrent and scraper output
    directories feed a library without exposing them through WebDAV.
    """

    __tablename__ = "library_watch_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    path: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    target_prefix: Mapped[str] = mapped_column(String(1024), default="", nullable=False, server_default=text("''"))
    include_mode: Mapped[str] = mapped_column(String(16), default="media", nullable=False, server_default=text("'media'"))
    recursive: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    delete_after_upload: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    completion_mode: Mapped[str] = mapped_column(
        String(16), default="settle", nullable=False, server_default=text("'settle'")
    )
    settle_seconds: Mapped[int] = mapped_column(Integer, default=30, nullable=False, server_default=text("30"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, server_default=text("1"))
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))


class LibraryJob(Base, TimestampMixin):
    """One scan/upload/verify/cleanup run.

    `paths_json` holds user-selected files or directories relative to `root`;
    an empty list means "the whole root". The worker claims queued rows, so the
    job survives a restart even though its task does not.
    """

    __tablename__ = "library_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), default="upload", nullable=False, server_default=text("'upload'"))
    root: Mapped[str] = mapped_column(String(1024), default="", nullable=False, server_default=text("''"))
    paths_json: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    options_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    status: Mapped[str] = mapped_column(String(16), default=LIB_JOB_QUEUED, nullable=False, server_default=text("'queued'"))
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    done: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    bytes_total: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    manifest_message_id: Mapped[int | None] = mapped_column(Integer)
    # none -> pending -> sent / failed. A job is not "done" while an upload job's
    # manifest has not reached Telegram: the channel parts alone are not an index.
    manifest_state: Mapped[str] = mapped_column(
        String(16), default="none", nullable=False, server_default=text("'none'")
    )
    manifest_attempts: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default=text("0")
    )
    # A manifest is an immutable publication intent.  The bytes, digest and
    # identifiers are persisted before the first network call and reused by
    # every retry/restart; a changed source set needs a new generation.
    manifest_payload: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    manifest_sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    manifest_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    manifest_created_at: Mapped[datetime | None] = mapped_column(DateTime)
    manifest_random_id: Mapped[int | None] = mapped_column(BigInteger)
    manifest_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    manifest_source_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    manifest_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    manifest_caption: Mapped[str] = mapped_column(String(512), default="", nullable=False, server_default=text("''"))


class LibraryFile(Base, TimestampMixin):
    """One local file and its logical position in the library tree."""

    __tablename__ = "library_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    job_id: Mapped[int | None] = mapped_column(ForeignKey("library_jobs.id", ondelete="SET NULL"), index=True)
    rel_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    ext: Mapped[str] = mapped_column(String(16), default="", nullable=False, server_default=text("''"))
    media_kind: Mapped[str] = mapped_column(String(16), default="other", nullable=False, server_default=text("'other'"))
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    mtime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    # Provenance of the logical file digest.  Only a digest computed from the
    # exact uploaded source generation is trusted for unattended cleanup.
    hash_provenance: Mapped[str] = mapped_column(
        String(32), default="legacy_unknown", nullable=False, server_default=text("'legacy_unknown'")
    )
    # Immutable logical generation.  New uploads/imports get a fresh UUID; old
    # rows stay empty and are never treated as a verified generation.
    version_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(String(16), default=LIB_FILE_PENDING, nullable=False, server_default=text("'pending'"))
    error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    part_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    message_ids: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    # [{idx, offset, length, message_id, status}] -- enough to stream without
    # scanning the child table on every read.
    parts_json: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    tg_file_id: Mapped[int | None] = mapped_column(BigInteger)
    tg_access_hash: Mapped[int | None] = mapped_column(BigInteger)
    tg_dc_id: Mapped[int | None] = mapped_column(Integer)
    mime: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime)
    # How the last successful verification was performed: size/sample/full.
    # Older rows leave this empty and the UI reports it as unknown.
    verify_mode: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, server_default=text("''")
    )
    # Old parts are never silently forgotten when a newer file version replaces
    # the index: their message ids stay here as read-only recovery evidence.
    superseded_parts_json: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Set when the file came from a LibraryWatchSource. rel_path is the logical
    # library path; source_path is the absolute external file to upload/delete.
    watch_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_watch_sources.id", ondelete="SET NULL"), index=True
    )
    source_path: Mapped[str] = mapped_column(String(2048), default="", nullable=False, server_default=text("''"))
    source_deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Device/inode captured with the source snapshot so a same-size,
    # same-mtime replacement is still detectable.
    source_ino: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_dev: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ctime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    cleanup_error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    # Cleanup is a separate state machine from upload/verify.  ``retained`` is
    # the fail-closed default; a row only becomes ``eligible`` after a receipt
    # bound to its exact version/layout/manifest/source snapshot is committed.
    cleanup_state: Mapped[str] = mapped_column(
        String(16), default="retained", nullable=False, server_default=text("'retained'")
    )
    cleanup_reason: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, server_default=text("''")
    )
    cleanup_receipt: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    cleanup_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Set before the first remote delete. A row with deleted_at is logically
    # gone: reads and PROPFIND ignore it while the cleanup worker finishes the
    # Telegram side, so a partial remote delete can never expose a broken file.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)

    __table_args__ = (
        UniqueConstraint("library_id", "rel_path", name="uq_library_files_path"),
        Index("ix_library_files_status", "library_id", "status"),
        Index("ix_library_files_sha", "library_id", "sha256"),
    )


class LibraryPart(Base, TimestampMixin):
    """One Telegram document that stores a byte range of a library file."""

    __tablename__ = "library_parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    # Immutable generation this part belongs to.  Legacy rows are backfilled
    # with the file's current version_uuid; empty means a pre-version row.
    version_uuid: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, server_default=text("''")
    )
    offset: Mapped[int] = mapped_column(BigInteger, nullable=False)
    length: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int | None] = mapped_column(Integer)
    # Telegram message ids are only unique inside one peer. Keep the channel
    # with every part so a later library rename/move can never make cleanup
    # delete the same numeric id from a different channel.
    channel_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    status: Mapped[str] = mapped_column(String(16), default=LIB_PART_PENDING, nullable=False, server_default=text("'pending'"))
    sha256_local: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    sha256_remote: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    # Durable idempotency intent. A random_id is never minted at the network
    # boundary: it is written with the part layout first and reused on retries.
    send_random_id: Mapped[int | None] = mapped_column(BigInteger)
    send_state: Mapped[str] = mapped_column(
        String(16), default="", nullable=False, server_default=text("''")
    )
    send_fingerprint: Mapped[str] = mapped_column(
        String(64), default="", nullable=False, server_default=text("''")
    )
    # Immutable remote-object identity observed from a trusted send
    # acknowledgement or an exact claim.  NULL means legacy/unknown: readers
    # may observe the current document but may not claim it is the original.
    remote_account_id: Mapped[int | None] = mapped_column(Integer)
    document_id: Mapped[int | None] = mapped_column(BigInteger)
    document_dc_id: Mapped[int | None] = mapped_column(Integer)
    document_size: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        UniqueConstraint("file_id", "version_uuid", "idx", name="uq_library_parts_version_idx"),
    )


class LibraryFileCheck(Base, TimestampMixin):
    """One attempted remote verification of a file generation.

    This table is evidence, not file lifecycle.  A failed check never changes
    the upload status, attempt counter, watch cleanup or manifest state, and
    a less complete later check never erases an earlier stronger success.
    """

    __tablename__ = "library_file_checks"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_jobs.id", ondelete="SET NULL"), index=True
    )
    account_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    channel_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    file_version: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    layout_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    mode: Mapped[str] = mapped_column(String(16), default="size", nullable=False, server_default=text("'size'"))
    result: Mapped[str] = mapped_column(String(16), default=LIB_CHECK_QUEUED, nullable=False, server_default=text("'queued'"))
    error_category: Mapped[str] = mapped_column(String(32), default="", nullable=False, server_default=text("''"))
    error_message: Mapped[str] = mapped_column(String(255), default="", nullable=False, server_default=text("''"))
    bytes_checked: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    identity_state: Mapped[str] = mapped_column(String(24), default="", nullable=False, server_default=text("''"))
    observed_document_ids: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    hash_source: Mapped[str] = mapped_column(String(32), default="", nullable=False, server_default=text("''"))
    content_sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    hash_provenance: Mapped[str] = mapped_column(
        String(32), default="legacy_unknown", nullable=False, server_default=text("'legacy_unknown'")
    )
    layout_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    version_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    source_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_mtime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ino: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_dev: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ctime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        Index("ix_library_file_checks_file_id_id", "file_id", "id"),
        Index(
            "ix_library_file_checks_evidence",
            "file_id",
            "file_version",
            "layout_hash",
            "mode",
            "result",
        ),
        Index(
            "uq_library_file_checks_active",
            "file_id",
            unique=True,
            sqlite_where=text("result IN ('queued', 'running')"),
        ),
    )


class LibraryCleanup(Base, TimestampMixin):
    """A durable intent to delete Telegram messages.

    The row is committed before the remote delete and closed only after the
    index rows are gone. A crash in between leaves a pending row that the
    worker retries, so SQLite never points at messages nobody deleted and
    Telegram never loses messages the index still needs.
    """

    __tablename__ = "library_cleanups"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    file_id: Mapped[int | None] = mapped_column(Integer, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    channel_access_hash: Mapped[int | None] = mapped_column(BigInteger)
    message_ids: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    state: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))


class LibrarySourceCleanup(Base, TimestampMixin):
    """Durable receipt for a local source cleanup decision.

    The intent is committed before unlinking.  A crash between the commit and
    unlink is retryable; a crash after unlink leaves a ``deleted`` receipt
    instead of silently forgetting that the source was consumed.
    """

    __tablename__ = "library_source_cleanups"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_jobs.id", ondelete="SET NULL"), index=True
    )
    version_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    layout_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    check_id: Mapped[int | None] = mapped_column(Integer)
    manifest_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    manifest_sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    source_path: Mapped[str] = mapped_column(String(2048), default="", nullable=False, server_default=text("''"))
    source_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_mtime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ino: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_dev: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ctime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    state: Mapped[str] = mapped_column(String(16), default="eligible", nullable=False, server_default=text("'eligible'"))
    reason: Mapped[str] = mapped_column(String(255), default="", nullable=False, server_default=text("''"))


class LibraryQuarantineIntent(Base, TimestampMixin):
    """Durable intent for moving a source into the private cleanup quarantine.

    The row is committed before the rename, so a crash, lstat failure or a
    failed restore leaves a locatable object instead of an unexplained
    disappearance.  ``attempt_id`` is also the quarantine filename token.
    """

    __tablename__ = "library_quarantine_intents"

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(64), nullable=False)
    library_id: Mapped[int | None] = mapped_column(
        ForeignKey("libraries.id", ondelete="SET NULL"), index=True
    )
    file_id: Mapped[int | None] = mapped_column(
        ForeignKey("library_files.id", ondelete="SET NULL"), index=True
    )
    version_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    check_id: Mapped[int | None] = mapped_column(Integer)
    manifest_generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    source_path: Mapped[str] = mapped_column(String(2048), default="", nullable=False, server_default=text("''"))
    quarantine_path: Mapped[str] = mapped_column(String(2048), default="", nullable=False, server_default=text("''"))
    source_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_mtime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ino: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_dev: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ctime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    state: Mapped[str] = mapped_column(String(24), default="pending", nullable=False, server_default=text("'pending'"))
    outcome: Mapped[str] = mapped_column(String(32), default="", nullable=False, server_default=text("''"))
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))

    __table_args__ = (
        UniqueConstraint("attempt_id", name="uq_quarantine_attempt"),
    )


class LibraryArchiveReview(Base, TimestampMixin):
    """Latest human review for one exact archive exception target.

    The evidence fingerprint captures the facts a reviewer looked at.  When
    those facts change the review becomes stale instead of silently claiming
    the new state was reviewed.  Events below retain every transition.
    """

    __tablename__ = "library_archive_reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    issue_key: Mapped[str] = mapped_column(String(160), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    version_uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False, server_default=text("1"))
    reviewer_id: Mapped[int | None] = mapped_column(Integer)
    reviewer_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("file_id", "issue_key", name="uq_archive_review_target"),
    )


class LibraryArchiveReviewEvent(Base):
    """Append-only record of human review registrations and reopens."""

    __tablename__ = "library_archive_review_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(
        ForeignKey("library_archive_reviews.id", ondelete="CASCADE"), index=True, nullable=False
    )
    library_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    file_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    issue_key: Mapped[str] = mapped_column(String(160), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    revision: Mapped[int] = mapped_column(Integer, default=1, nullable=False, server_default=text("1"))
    reviewer_id: Mapped[int | None] = mapped_column(Integer)
    reviewer_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class LibraryRemoteProbe(Base, TimestampMixin):
    """Persisted metadata-only Telegram check for one exact file version.

    This is separate from LibraryFileCheck: it never changes the current
    pointer, archive evidence, cleanup state, or publishing behaviour.
    """

    __tablename__ = "library_remote_probes"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version_uuid: Mapped[str] = mapped_column(String(64), nullable=False)
    target_role: Mapped[str] = mapped_column(String(16), default="current", nullable=False, server_default=text("'current'"))
    batch_id: Mapped[str] = mapped_column(String(80), default="", nullable=False, server_default=text("''"))
    account_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="queued", nullable=False, server_default=text("'queued'"))
    result_code: Mapped[str] = mapped_column(String(32), default="", nullable=False, server_default=text("''"))
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    total_parts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    checked_parts: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    failed_part: Mapped[int | None] = mapped_column(Integer)
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer)
    layout_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    target_fingerprint: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    created_by: Mapped[int | None] = mapped_column(Integer)
    created_by_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    cancelled_by_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))
    cancel_reason: Mapped[str] = mapped_column(String(256), default="", nullable=False, server_default=text("''"))

    __table_args__ = (
        Index("ix_library_remote_probes_exact_target", "library_id", "file_id", "version_uuid", "id"),
        Index("ix_library_remote_probes_account_state", "account_id", "state"),
        Index(
            "uq_library_remote_probe_running_account",
            "account_id",
            unique=True,
            sqlite_where=text("state = 'running'"),
        ),
        Index("ix_library_remote_probes_library_state", "library_id", "state", "id"),
        Index("ix_library_remote_probes_batch", "batch_id", "id"),
        Index(
            "uq_library_remote_probe_active_target",
            "library_id",
            "file_id",
            "version_uuid",
            "target_role",
            unique=True,
            sqlite_where=text("state IN ('queued','running')"),
        ),
    )


class LibraryRemoteProbeBatch(Base, TimestampMixin):
    """Idempotency record for one explicit batch confirmation.

    Rows describe what the operator confirmed (exact target keys and resulting
    probe ids); they are not a second source of truth for probe state.
    """

    __tablename__ = "library_remote_probe_batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    request_key: Mapped[str] = mapped_column(String(80), nullable=False)
    target_keys_json: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    probe_ids_json: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    created_by: Mapped[int | None] = mapped_column(Integer)
    created_by_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default=text("''"))

    __table_args__ = (
        Index(
            "uq_library_remote_probe_batch_key",
            "library_id",
            "request_key",
            unique=True,
        ),
    )


class LibraryManifestGeneration(Base, TimestampMixin):
    """Append-only manifest intent/receipt ledger.

    The job's manifest_* columns are the current pointer; rows here preserve
    earlier unknown generations so a changed source can never overwrite the
    bytes/random_id that may already have been delivered.
    """

    __tablename__ = "library_manifest_generations"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("library_jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    payload: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    manifest_created_at: Mapped[datetime | None] = mapped_column(DateTime)
    state: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, server_default=text("'pending'"))
    random_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(Integer)
    document_id: Mapped[int | None] = mapped_column(BigInteger)
    peer_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    document_dc_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    document_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))

    __table_args__ = (
        UniqueConstraint("job_id", "generation", name="uq_manifest_generation"),
    )


class LibraryManifestEvent(Base, TimestampMixin):
    """Append-only state event for a manifest generation.

    The generation row is the current pointer/receipt; events preserve the
    pending -> sending -> unknown/sent/failed transitions for recovery.
    """

    __tablename__ = "library_manifest_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("library_jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="", nullable=False, server_default=text("''"))
    uuid: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    random_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(Integer)
    document_id: Mapped[int | None] = mapped_column(BigInteger)
    peer_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    document_dc_id: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    document_size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    error: Mapped[str] = mapped_column(Text, default="", nullable=False, server_default=text("''"))


class LibraryFileVersion(Base, TimestampMixin):
    """Immutable per-generation evidence for a logical library file.

    The live ``library_files`` row remains the current pointer for compatibility;
    this table preserves staging/failed/current/superseded generations.
    """

    __tablename__ = "library_file_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(
        ForeignKey("library_files.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version_uuid: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    size: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    mtime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ino: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_dev: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    source_ctime_ns: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False, server_default=text("''"))
    hash_provenance: Mapped[str] = mapped_column(
        String(32), default="legacy_unknown", nullable=False, server_default=text("'legacy_unknown'")
    )
    parts_json: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    state: Mapped[str] = mapped_column(String(16), default="staging", nullable=False, server_default=text("'staging'"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("file_id", "version_uuid", name="uq_file_version"),
    )


class LibraryDir(Base, TimestampMixin):
    """An explicit, possibly empty directory in a library tree.

    Directories are normally derived from file paths; this table only exists so
    WebDAV MKCOL can create an empty folder that survives until the first file
    lands in it.
    """

    __tablename__ = "library_dirs"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(
        ForeignKey("libraries.id", ondelete="CASCADE"), index=True, nullable=False
    )
    rel_path: Mapped[str] = mapped_column(String(1024), nullable=False)

    __table_args__ = (
        UniqueConstraint("library_id", "rel_path", name="uq_library_dirs_path"),
    )


class LibraryTraffic(Base, TimestampMixin):
    """Per-library byte accounting, kept separate from the delivery ledger."""

    __tablename__ = "library_traffic"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    bucket: Mapped[str] = mapped_column(String(16), nullable=False)
    down_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))
    up_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))

    __table_args__ = (UniqueConstraint("library_id", "bucket", name="uq_library_traffic_bucket"),)

