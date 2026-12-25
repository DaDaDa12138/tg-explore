"""Application configuration.

All runtime knobs come from environment variables (see .env.example) so the same
image can be redeployed on another host by copying the data volume and the .env.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# api_id values that circulate publicly on the internet (leaked third-party app
# credentials pasted into tutorials). They are shared by thousands of programs:
# the quota is unpredictable and Telegram can revoke them without notice. They
# are refused outright so a copied .env can never silently fall back to one.
PUBLIC_API_IDS: frozenset[int] = frozenset({2934000, 27335138, 6627460})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "TG Copy"
    # Directory that holds the SQLite database, the generated secret key and temp media.
    data_dir: Path = Path("data")
    # Optional explicit DB url; when unset a SQLite file inside data_dir is used.
    database_url: str | None = None
    # When unset a random key is generated once and stored in data_dir/secret.key.
    secret_key: str | None = None
    # Optional explicit path to the built SPA (frontend/dist); auto-detected otherwise.
    static_dir: Path | None = None

    # Required, with no built-in fallback: register your own application at
    # https://my.telegram.org/apps and put the pair in .env.
    telegram_api_id: int
    telegram_api_hash: str
    # Optional: a device model string shown in the user's "Active sessions" list.
    telegram_device_model: str = "TG Copy"
    telegram_system_version: str = "Linux"
    # Fallback proxy used when none is configured in the UI:
    # socks5://user:pass@host:1080, http://host:3128 or mtproxy://host:port:secret
    telegram_proxy: str | None = None

    host: str = "0.0.0.0"
    port: int = 8000
    # Set to true when served over HTTPS so the session cookie gets the Secure flag.
    cookie_secure: bool = False
    session_max_age: int = 7 * 24 * 3600
    admin_username: str = "admin"
    # Extra browser origins allowed to call the API with credentials, comma
    # separated (e.g. "https://admin.example.com"). Loopback is always allowed.
    # A LAN wildcard is not: the session cookie is SameSite=Lax, so a broad
    # regex only widens the surface without enabling anything that works.
    allowed_origins: str = ""

    # --- pipeline tuning -------------------------------------------------
    # How often every source channel is re-scanned for messages we may have missed.
    catchup_interval: float = 60.0
    catchup_batch: int = 500
    # How many sources one catch-up round may poll. Every poll is a history request,
    # so an account with 500 sources would otherwise ask Telegram 500 times a minute
    # and spend the rest of the hour in FloodWait. A round only takes what is due and
    # starts with whoever has waited longest, so a big account still visits every
    # channel, just not all at once. 0 means "every source, every round" (fine for a
    # dozen channels).
    catchup_sources_per_round: int = 60
    # How long a channel stays hot after it produced something worth copying. Hot
    # channels are polled every round, because a live event that got lost is the one
    # worth catching within a minute; a channel that has gone quiet is not, and a
    # history request per minute per quiet channel was 96% of this account's requests.
    catchup_hot_window: float = 3600.0
    # Cadence for a routed channel that has been quiet for longer than the hot window.
    # Measured live: 45 of 51 routed channels produce nothing most minutes.
    catchup_cold_interval: float = 900.0
    # How often a destination channel is read back to check it still holds what
    # the delivery ledger says was sent there. One GetMessages per destination.
    destination_audit_interval: float = 3600.0
    # History reads are paced on their own budget, not the transfer one. A round of
    # sixty sources at eight requests a second takes seven seconds, well inside the
    # minute the loop was going to idle through anyway, and it no longer competes
    # with GetFile for the account's pacer.
    catchup_rate: float = 8.0
    # A source proved unreadable is retried on this cadence instead of every round.
    catchup_unreadable_retry: float = 900.0
    # Channels that no enabled rule and no enabled feed reads are polled on this
    # cadence instead of every round. Account 2 watches 454 channels of which 440 are
    # routed nowhere: they took 92% of the history budget and pushed the channels that
    # are actually copied from a one-minute poll to eight. Idle channels still get
    # visited (their cursor stays near the head, so a rule added later starts close to
    # "now" instead of replaying hours of history); 0 means "poll them every round".
    catchup_idle_interval: float = 3600.0
    # Folder membership is re-read from Telegram this often, so channels added to a
    # folder later are picked up without a manual re-sync. Both scans page through the
    # whole dialog list, which makes them the second-largest request consumer after the
    # catch-up sweep: 900/300 cost about 3000 requests a day on a 454-source account.
    # Halving the frequency halves that; the price is noticing a new channel a few
    # minutes later, and nobody is waiting on a channel they just created.
    folder_sync_interval: float = 1800.0
    # Channels the account can post to are re-discovered this often.
    destination_sync_interval: float = 600.0
    # Albums arrive as N separate messages; wait this long for the group to complete.
    album_window: float = 1.2
    album_max_items: int = 10
    dedupe_window_days: int = 7
    # Casino mirrors and channel funnels are cheap to recognise (see
    # app/pipeline/spam.py). On by default: the alternative is forwarding adverts
    # into a channel the operator owns. A route can opt out with block_ads=false.
    ad_filter: bool = True
    # Deliveries are history, not state: keep half a year and let the CSV export
    # cover anything older. 0 disables the pruning.
    delivery_retention_days: int = 180
    # Cached delivery thumbnails live under data_dir/thumbs. They are a convenience,
    # not data: a month is enough for the operator to recognise a post.
    thumb_retention_days: int = 30
    # A failed delivery keeps its bytes under data/media so the retry resumes instead
    # of downloading the file again. Nobody comes back for the file of a row that was
    # skipped or deleted, so the maintenance loop sweeps anything this old.
    media_keep_hours: float = 24.0
    # A rotating copy of the SQLite database: the download button only works if the
    # operator remembers. Zero (or negative) interval turns the loop off; the copy is
    # written under data/backups and the newest `backup_keep` files stay on disk.
    backup_interval: float = 86400.0
    backup_keep: int = 14
    # Optional path to the host-owned storage lock (mounted read-only). When set,
    # an app backup takes the same lock as deploy/maintenance so producers never
    # rotate or create copies concurrently with a host operation.
    storage_lock_path: str | None = None
    # How often old dedupe fingerprints and finished backfill jobs are pruned.
    maintenance_interval: float = 21600.0
    # Sending rate per destination channel (messages per second) and per account.
    per_dest_rate: float = 0.5
    # Accepts either messages-per-second ("0.5") or the friendlier "20/60" form.
    per_account_rate: float = 20.0 / 60.0
    max_attempts: int = 8
    worker_concurrency: int = 3
    # Uploads above 10 MB are split into parts sent over this many streams.
    # Measured on a 120 MB file: 1 stream 0.6 MB/s, 4 -> 2.8, 8 -> 5.0, 12 -> 6.0.
    upload_streams: int = 8
    # Downloads above 8 MB are fetched over up to this many streams (one per 16 MB).
    download_streams: int = 8
    # Telegram throttles non-premium accounts that ask for too many file chunks at
    # once (FLOOD_PREMIUM_WAIT), so all streams of one account share this gate.
    # Measured on a 168 MB video: 4 and 6 both land between 3.4 and 4.5 MB/s, run to
    # run; 8 is never faster. Throughput is capped by Telegram, so keep the request
    # count low: fewer chunks in flight means fewer FLOOD_PREMIUM_WAIT penalties.
    download_gate: int = 4
    # A Premium account is not throttled the way a free one is. Measured on this
    # host against a 279 Mbps line: one stream moves ~1.4 MB/s, sixteen streams
    # 13-27 MB/s down and 21.7 MB/s up, so a Premium account that keeps the free
    # budget above leaves three quarters of the line idle. Free accounts keep the
    # conservative numbers (they answer with FLOOD_PREMIUM_WAIT, not speed).
    premium_upload_streams: int = 16
    premium_download_streams: int = 16
    # How many chunk requests one stream may keep in flight. A stream that asks for
    # the next 512 KB while the previous one is still travelling spends the round trip
    # on data instead of on waiting; the number of sockets is unchanged, only the
    # depth of the queue on each of them. Measured on this host against a 279 Mbps
    # line: depth 1 caps a stream at 512 KB per round trip (~0.9 MB/s at 570 ms).
    download_pipeline_depth: int = 2
    # With eleven files in flight a gate of 16 gives each file one stream and measured
    # 5.9 MB/s; a gate of 32 gives each two streams and held 15.7-17 MB/s down and
    # 15.5-16.4 MB/s up for minutes on end with only four penalties, the pacer settling
    # between 47 and 64 requests a second. The limit is chunks in flight, not bytes.
    premium_download_gate: int = 32
    # Files above 32 MB are downloaded and uploaded at the same time, no temp file.
    stream_transfers: bool = True
    # Hard ceiling for one delivery (download + upload of a big file included).
    send_timeout: float = 1800.0
    # A comment thread is a queue of albums, not one send, so it is not limited by
    # a wall clock at all: it is cancelled only after this many seconds with no
    # progress (no batch finished and no download/upload byte moved). 0 disables it.
    thread_stall_timeout: float = 1800.0
    # How many comment threads of the same rule may be in flight at once. One is
    # strict global order (a 3 GB thread blocked the whole rule for hours); more
    # keeps every thread internally ordered while the queue keeps moving.
    thread_concurrency: int = 3
    # Telegram meters every account separately, so a busy Premium account must not
    # spend a free account's budget. These two override the pair above for Premium
    # accounts only; the semaphores themselves are already per account.
    premium_worker_concurrency: int = 5
    premium_thread_concurrency: int = 3
    # A post's comment thread keeps growing after the post itself is published. On
    # this deployment the media comments of a post showed up 2 to 9 minutes later,
    # while the worker had already sent the post 2 to 3 minutes after it appeared --
    # so the gallery that lives in the discussion group was never delivered. A thread
    # route therefore does not touch a post before this many seconds have passed
    # since the post's own timestamp. 0 sends immediately (the old behaviour).
    thread_delay_seconds: float = 1200.0
    # One more look after the thread went out, for media published even later than
    # the delay above. Costs two requests per post. 0 disables the second look.
    thread_recheck_seconds: float = 900.0
    # Keep downloaded temp files only as long as needed; this is the hard cap.
    temp_media_ttl: int = 3600
    # Two processes writing the same SQLite file corrupts it, and two pollers send
    # every message twice. The instance lock refuses to start a second one; this
    # escape hatch exists for tests and for read-only inspections.
    allow_multi_instance: bool = False

    # --- media library ----------------------------------------------------
    # Host directories the upload page may browse. Colon-separated, resolved on
    # every request; a path outside this list is never shown or read, even if the
    # browser sends it. The container therefore needs an explicit bind mount.
    library_import_roots: str = "/srv/media"
    # Bytes per Telegram document part. 0 picks a value from the account's upload
    # ceiling (see `library.part_size`): Telegram limits parts, not bytes.
    library_part_bytes: int = 0
    # size: compare the Telegram document length with the local file.
    # sample: size plus the first/middle/last MiB re-downloaded and compared.
    # full: re-download every part and compare its SHA-256.
    library_verify_mode: str = "sample"
    # Empty means `<data_dir>/cache/library`. A sparse chunk cache in front of
    # Telegram: Jellyfin seeks, Telegram bills every byte.
    library_cache_dir: str = ""
    library_cache_bytes: int = 6 * 1024 * 1024 * 1024
    library_cache_chunk: int = 4 * 1024 * 1024
    # Stop writing cache chunks below this free-space watermark. The cache is
    # disposable; reading from Telegram is slower, but a full disk is fatal.
    library_cache_min_free_bytes: int = 8 * 1024 * 1024 * 1024
    # Keep the cache below the same free-space reserve as the host capacity
    # guard.  Set this equal to CAPACITY_RESERVE_BYTES when both share a
    # filesystem; zero preserves the standalone minimum above.
    library_cache_guard_reserve_bytes: int = 0
    # Active cache governance (iteration 069): off keeps the legacy budget,
    # report_only publishes what enforce would reclaim, enforce applies the
    # high/low watermark and TTL. The cache is disposable; a full disk is not.
    library_cache_mode: str = "off"
    library_cache_high_bytes: int = 2 * 1024 * 1024 * 1024
    # Zero derives 80% of the high watermark.
    library_cache_low_bytes: int = 0
    library_cache_ttl_seconds: int = 14 * 24 * 3600
    library_cache_status_path: str = ""
    # One file at a time by default: a library upload competes with the delivery
    # workers for the same account flood budget.
    library_upload_concurrency: int = 1
    # Simultaneous WebDAV readers per account. A slot is held for the whole
    # response body, so a couple of long-lived readers (Jellyfin scanning a
    # 4-8 GiB file while a mirror job pulls another) can starve every other
    # request: headers go out, the body never starts, clients time out. Keep
    # this comfortably above the expected number of concurrent long streams.
    library_stream_concurrency: int = 8
    # How long a GET may wait for a free stream slot before the server answers
    # 503 + Retry-After instead of sending headers and stalling the body.
    library_stream_slot_timeout: float = 10.0
    # A buffered response (<= 8 MiB) releases its stream slot before the slow
    # ASGI send. Cap how many complete buffers may be in flight at once so a
    # slow client cannot pin an unbounded number of payloads in memory.
    library_stream_buffer_concurrency: int = 4
    # Minimum seconds between two `send_file` calls on one account. The delivery
    # pipeline has its own pacer; this one keeps a large import from starving it.
    library_send_interval: float = 3.0
    # A send that never returns leaves the job "running" with no manifest and no
    # way to tell whether Telegram accepted it. The random_id makes a retry safe,
    # so the deadline can be finite.
    library_manifest_send_timeout: float = 120.0
    # A runaway `os.walk` on a bind-mounted NAS must not create a million rows.
    library_max_scan_files: int = 20000
    # Import an existing channel back into a fresh database. Limits protect the
    # worker from a hostile/corrupt manifest and from walking a huge channel.
    library_import_max_messages: int = 200_000
    library_import_coverage: bool = True
    library_import_coverage_messages: int = 5_000
    library_import_max_manifests: int = 5_000
    library_import_manifest_max_bytes: int = 8 * 1024 * 1024
    # Restore preview manifest validation engine. ``python`` is the reference
    # implementation; ``shadow`` additionally calls the native core and compares
    # results; ``rust`` requires the native core and never falls back silently.
    restore_manifest_engine: str = "python"
    # Restore previews verify/parse/classify in a bounded worker so a large
    # manifest cannot block the event loop. Admission waits at most this long
    # before returning a stable 503.
    restore_preview_cpu_concurrency: int = 2
    restore_preview_cpu_timeout: float = 30.0
    # Extra queued CPU work allowed beyond the worker threads. The pool itself
    # is owned by restore_preview and releases a slot only when the real
    # thread returns, not when an HTTP awaiter is cancelled.
    restore_preview_cpu_waiters: int = 8
    # Whole-request admission is taken before the manifest payload is loaded.
    # Waiters are bounded, bytes are reserved conservatively per active
    # request, and the queue wait has a total deadline.
    restore_preview_admission_concurrency: int = 2
    restore_preview_admission_waiters: int = 8
    # Two admission slots x the 160 MiB retained-memory estimate cap for a
    # maximum-size manifest. The old 32 MiB budget could not admit even one
    # 8 MiB manifest once the lease was topped up to the real estimate.
    restore_preview_admission_max_bytes: int = 320 * 1024 * 1024
    restore_preview_admission_reserve_bytes: int = 8 * 1024 * 1024
    restore_preview_admission_timeout: float = 10.0
    # One overall deadline covers admission, CPU queue waits and report
    # assembly. A running worker thread is never abandoned; the request may
    # stop waiting and return preview_busy while the owned slot drains.
    restore_preview_total_timeout: float = 60.0
    # Independent egress budget for a preview/report response body. It does
    # not extend the CPU/admission deadline and covers a slow client pinning
    # the lease after computation has already finished.
    restore_preview_egress_timeout: float = 30.0
    # 0 hashes every file before upload. A positive value skips the pre-hash for
    # files above it and relies on the post-upload size/sample verification.
    library_hash_max_bytes: int = 0
    library_dav_username: str = "dav"
    # Global kill switch for WebDAV writes. Even when this is on, a library must
    # also set `libraries.writable`; the default is read-only everywhere.
    library_write_enabled: bool = False
    # How often the auto-upload inbox watcher scans enabled libraries. A file is
    # queued only after two scans see the same size and mtime, so a copy that is
    # still in progress is not uploaded half-written.
    library_watch_interval: float = 20.0
    # Colon-separated host roots a LibraryWatchSource may point at. Empty means
    # "reuse LIBRARY_IMPORT_ROOTS", which keeps an existing /srv/media/Inbox
    # source working after the upgrade.
    library_watch_roots: str = ""
    # Default stability window for a new watch source; each source can override.
    library_watch_settle: float = 30.0
    # Refuse to upload a video whose container is already broken. A cross-device
    # copy exposes the final name from the first byte, so a copy stalled on a full
    # disk passes the settle window and lands a prefix on Telegram (2026-12-06).
    # "mp4" parses the ISO-BMFF box chain for .mp4/.m4v/.mov; "off" disables it.
    library_watch_integrity: str = "mp4"
    # "settle" keeps the size/mtime window. "marker" additionally requires the
    # producer to write <file>.tgcopy-done (or .tgcopy-done at a parent) after
    # it finished; a mismatch between claim and bytes keeps the file queued.
    library_watch_completion: str = "settle"
    # Fail closed for auto-delete: a settle-only source is uploaded but its
    # bytes are kept until the producer writes a matching completion claim.
    library_source_delete_requires_completion: bool = True
    # Maximum files queued from one source per scan.
    library_watch_batch: int = 50
    # Refuse to queue new files below this much free space on the source disk.
    library_watch_min_free_bytes: int = 12 * 1024 * 1024 * 1024
    # A drain source (finish/fail) is already on disk and uploading it frees
    # space. Keep draining even when the ingress watermark would stop new work.
    library_watch_drain_min_free_bytes: int = 1 * 1024 * 1024 * 1024
    # Colon-separated roots whose only job is to drain to Telegram. Their files
    # are allowed to upload below the ingress watermark, down to the drain floor.
    library_drain_roots: str = ""
    # Upper bound for files waiting in a watch source. Once exceeded, no new
    # files are queued; existing uploads continue and free space.
    library_watch_max_staged_bytes: int = 28 * 1024 * 1024 * 1024

    # --- observability ----------------------------------------------------
    # Token for GET /metrics. Empty means the endpoint does not exist at all (404),
    # so an unconfigured deployment exposes nothing; set it to scrape Prometheus.
    # The same token authenticates the host traffic sampler, which runs on the host
    # because a container cannot read the host's interface counters.
    metrics_token: str = ""

    # --- rss ---------------------------------------------------------------
    # Feeds are opt-in per rule: a rule with no feed row costs nothing, and the
    # switch here exists so a deployment can refuse the feature outright.
    rss_enabled: bool = True
    # Items kept per feed. A feed is a window, not an archive: readers re-poll, and
    # a subscriber's first load must not pull a year of history.
    rss_default_max_items: int = 50
    rss_max_items_limit: int = 1000
    # One attachment larger than this is not offered to readers at all: a 1.5 GB
    # video would be streamed from Telegram on every player open.
    rss_media_max_bytes: int = 50 * 1024 * 1024
    # How many subscriber reads may run at once for one account. They share the
    # account's download gate and pacer, so this only bounds queue depth.
    rss_media_concurrency: int = 2
    # A feed only records posts from the moment it exists, so a reader subscribing to
    # a rule that has been running for weeks would see nothing. Seeding fills the
    # window from what the rule already delivered plus the destination's history.
    rss_auto_seed: bool = True
    rss_seed_limit: int = 50
    # Items are no longer dropped when they slide out of the window: a reader that
    # saved a picture URL must keep getting a picture. Retention is by message date,
    # and `max_items` only decides how many items one feed document carries.
    rss_item_retention_days: int = 30
    # The small copy every reader gets. Kept for good: it is what makes a two-year-old
    # entry still show something.
    rss_thumb_side: int = 480
    rss_thumb_quality: int = 82
    # The original bytes, so a subscriber can actually download the real file. Bounded
    # twice: by age (15 days, the operator's call) and by total size. Warming happens
    # at ingest, because a channel can delete a message long before anyone asks for it.
    rss_keep_originals: bool = True
    rss_original_days: int = 15
    rss_original_max_bytes: int = 8 * 1024 * 1024 * 1024
    # One attachment bigger than this is not captured: a 40 MB photo is not worth the
    # download, and /media falls back to the small copy.
    rss_original_max_bytes_per_file: int = 4 * 1024 * 1024
    # Hard ceiling for the whole object store. Warming stops when it is reached; the
    # maintenance loop logs it rather than silently deleting thumbs.
    rss_media_store_max_bytes: int = 16 * 1024 * 1024 * 1024
    # How many items one feed request may ask for (?limit=). A reader that was offline
    # for a day needs more than 50, but not the whole archive in one document.
    rss_feed_limit_max: int = 500
    # Housekeeping: expired originals, over-budget originals, orphaned objects.
    rss_prune_interval: int = 900
    # Absolute prefix used in feed links. Behind Caddy the app sees 127.0.0.1:8000,
    # and uvicorn only trusts forwarded headers from loopback, so this has to be set
    # in a proxied deployment. Empty means "derive it from the request".
    public_base_url: str = ""

    # --- traffic accounting -----------------------------------------------
    # Hourly buckets per (account, rule). A year of them still answers "what did
    # March cost us"; older rows are pruned by the maintenance loop.
    traffic_retention_days: int = 400
    # Billing cycles are calendar days in the operator's zone, not UTC: a provider
    # that resets on the 1st means local midnight.
    traffic_timezone: str = "Asia/Shanghai"
    # How often accumulated counters are written to the database. A crash loses at
    # most this window; the host counters stay the authority for the bill.
    traffic_flush_seconds: float = 30.0

    @field_validator("restore_manifest_engine", mode="before")
    @classmethod
    def _parse_restore_manifest_engine(cls, value: object) -> object:
        engine = str(value or "python").strip().lower()
        if engine not in {"python", "shadow", "rust"}:
            raise ValueError("RESTORE_MANIFEST_ENGINE must be python, shadow or rust")
        return engine

    @field_validator("restore_preview_cpu_concurrency", mode="before")
    @classmethod
    def _parse_preview_concurrency(cls, value: object) -> object:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise ValueError("RESTORE_PREVIEW_CPU_CONCURRENCY must be a positive integer") from None
        if parsed < 1 or parsed > 16:
            raise ValueError("RESTORE_PREVIEW_CPU_CONCURRENCY must be between 1 and 16")
        return parsed

    @field_validator(
        "restore_preview_cpu_timeout",
        "restore_preview_total_timeout",
        "restore_preview_egress_timeout",
        mode="before",
    )
    @classmethod
    def _parse_preview_timeout(cls, value: object) -> object:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            raise ValueError("RESTORE_PREVIEW_CPU_TIMEOUT must be positive seconds") from None
        if parsed <= 0 or parsed > 300:
            raise ValueError("RESTORE_PREVIEW_CPU_TIMEOUT must be between 0 and 300 seconds")
        return parsed

    @field_validator("per_account_rate", "per_dest_rate", mode="before")
    @classmethod
    def _parse_rate(cls, value: object) -> object:
        """Allow "20/60" (messages per N seconds) in addition to a plain float."""
        if isinstance(value, str) and "/" in value:
            num, _, den = value.partition("/")
            try:
                return float(num) / float(den)
            except (TypeError, ValueError):
                raise ValueError(f"invalid rate {value!r}, expected a number or 'N/S'") from None
        return value

    @model_validator(mode="after")
    def _reject_public_api_credentials(self) -> "Settings":
        """Refuse to start with a leaked app id, or with an empty hash."""
        if self.telegram_api_id in PUBLIC_API_IDS:
            raise ValueError(
                f"TELEGRAM_API_ID={self.telegram_api_id} 是互联网上公开流传的 api_id，本项目不再使用。"
                "请到 https://my.telegram.org/apps 创建自己的应用，把 api_id / api_hash 填进 .env。"
            )
        if not self.telegram_api_hash.strip():
            raise ValueError("TELEGRAM_API_HASH 不能为空，请填写自己应用的 api_hash")
        return self

    @property
    def uses_public_api(self) -> bool:
        return self.telegram_api_id in PUBLIC_API_IDS

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'tgcopy.db').as_posix()}"

    @property
    def db_file(self) -> Path | None:
        """The SQLite file behind db_url, or None for a server database."""
        prefix = "sqlite+aiosqlite:///"
        if self.db_url.startswith(prefix):
            return Path(self.db_url[len(prefix) :])
        return None

    @property
    def instance_lock_path(self) -> Path:
        return self.data_dir / ".instance.lock"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def library_roots(self) -> list[Path]:
        """Resolved host roots the upload page may browse."""
        roots: list[Path] = []
        for raw in (self.library_import_roots or "").split(":"):
            value = raw.strip()
            if not value:
                continue
            try:
                root = Path(value).expanduser().resolve()
            except OSError:
                continue
            if root not in roots:
                roots.append(root)
        return roots

    @property
    def watch_roots(self) -> list[Path]:
        """Resolved host roots a watch source may use.

        Empty falls back to the import roots so the old inbox path survives the
        migration without a second configuration knob.
        """
        raw_value = self.library_watch_roots or self.library_import_roots
        roots: list[Path] = []
        for raw in (raw_value or "").split(":"):
            value = raw.strip()
            if not value:
                continue
            try:
                root = Path(value).expanduser().resolve()
            except OSError:
                continue
            if root not in roots:
                roots.append(root)
        return roots

    @property
    def watch_completion(self) -> str:
        """Normalized producer-completion mode for watched files."""
        value = str(self.library_watch_completion or "").strip().lower()
        return value if value in {"settle", "marker"} else "settle"

    @property
    def watch_integrity(self) -> str:
        """Normalized truncation-check mode for watched video files."""
        value = str(self.library_watch_integrity or "").strip().lower()
        return value if value in {"mp4", "off"} else "mp4"

    @property
    def drain_roots(self) -> list[Path]:
        """Resolved roots that are upload drains, not ingress queues."""
        roots: list[Path] = []
        for raw in (self.library_drain_roots or "").split(":"):
            value = raw.strip()
            if not value:
                continue
            try:
                root = Path(value).expanduser().resolve()
            except OSError:
                continue
            if root not in roots:
                roots.append(root)
        return roots

    @property
    def library_cache_path(self) -> Path:
        if self.library_cache_dir:
            return Path(self.library_cache_dir).expanduser().resolve()
        return self.data_dir / "cache" / "library"

    @property
    def library_cache_status_file(self) -> Path:
        if self.library_cache_status_path:
            return Path(self.library_cache_status_path).expanduser()
        # Dedicated app-owned telemetry directory.  data/runtime itself is
        # shared with host-side tools (the qBittorrent progress monitor chowns
        # it to root:amane 0750), which is why the cache status lives one level
        # below in a directory the installer/deploy creates for the app user.
        return self.data_dir / "runtime" / "telemetry" / "library-cache-status.json"

    @property
    def library_manifest_dir(self) -> Path:
        return self.data_dir / "library" / "manifests"

    @property
    def static_candidates(self) -> list[Path]:
        """Where the built SPA may live, in priority order.

        When the package is installed with pip (the Docker image) `__file__` points
        into site-packages, so the checkout-relative guess is useless there; the
        image keeps the bundle next to the working directory instead. `STATIC_DIR`
        always wins when the operator sets it explicitly.
        """
        candidates: list[Path] = []
        if self.static_dir:
            candidates.append(Path(self.static_dir))
        candidates.append(Path(__file__).resolve().parent.parent.parent / "frontend" / "dist")
        candidates.append(Path.cwd() / "frontend" / "dist")
        return candidates

    @property
    def static_dir_resolved(self) -> Path:
        for candidate in self.static_candidates:
            if (candidate / "index.html").is_file():
                return candidate
        return self.static_candidates[0]

    def transfer_profile(self, premium: bool) -> tuple[int, int, int]:
        """(upload streams, download streams, download gate) for one account."""
        if premium:
            return (
                max(1, self.premium_upload_streams),
                max(1, self.premium_download_streams),
                max(1, self.premium_download_gate),
            )
        return (max(1, self.upload_streams), max(1, self.download_streams), max(1, self.download_gate))

    def concurrency_profile(self, premium: bool) -> tuple[int, int]:
        """(simultaneous sends, comment threads) for one account.

        Both are per-account limits, so widening them for a Premium account leaves
        a free account's flood budget exactly as it was: Telegram counts the two
        accounts separately, and the semaphores never overlapped in the first place.
        """
        if premium:
            return (
                max(1, self.premium_worker_concurrency),
                max(1, self.premium_thread_concurrency),
            )
        return (max(1, self.worker_concurrency), max(1, self.thread_concurrency))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.library_cache_path.mkdir(parents=True, exist_ok=True)
        self.library_manifest_dir.mkdir(parents=True, exist_ok=True)

    def resolve_secret(self) -> str:
        """Return the master secret, generating and persisting one on first run."""
        if self.secret_key:
            return self.secret_key
        self.ensure_dirs()
        key_file = self.data_dir / "secret.key"
        if key_file.exists():
            value = key_file.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = os.urandom(48).hex()
        key_file.write_text(value, encoding="utf-8")
        try:
            key_file.chmod(0o600)
        except OSError:
            pass
        return value


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        missing = {err["loc"] for err in exc.errors() if err["type"] == "missing"}
        if missing & {("telegram_api_id",), ("telegram_api_hash",)}:
            raise RuntimeError(
                "未配置 Telegram 应用凭据：请把 TELEGRAM_API_ID / TELEGRAM_API_HASH 填进 .env。"
                "本项目没有内置默认值，去 https://my.telegram.org/apps 创建自己的应用后填写。"
            ) from None
        raise
