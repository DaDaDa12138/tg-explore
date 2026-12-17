# Storage architecture review (tg-copy)

- Date: 2026-12-17
- App version: 0.1.29 (iteration 050)
- Scope: compare Telegram-backed file storage designs and record the evolution decision for tg-copy. No production migration, new account, purchase, or upload destination was introduced.

## Current tg-copy shape

- SQLite is the authoritative index: libraries, files, parts, jobs, cleanup intents and manifests live in the application database.
- Telethon 1.45.0 is the MTProto client. A library file is split into application-level byte parts; each part is uploaded as a Telegram document and identified by message id + channel id.
- WebDAV/rclone/Jellyfin read through the local library layer; Telegram is the durable payload, not the metadata source of truth.
- The upload worker has one content slot; Guard and Reaper keep their existing admission/eviction policy. This iteration does not change those thresholds.

## Projects compared (metadata read on 2026-12-17)

| Project | Observed design | Repository facts | What is useful | What is not copied |
|---|---|---|---|---|
| Teldrive | Web UI + HTTP API + rclone integration; PostgreSQL required; Telegram as payload storage | https://github.com/tgdrive/teldrive, default `main`, commit `2e8a57a98a1f87dc9b8501a306a8410b45c3b365`, 2026-12-13; GitHub API reported no SPDX license | Clear separation of metadata DB, HTTP API and rclone adapter; operational docs and upgrade warnings | PostgreSQL requirement and external service footprint; current single-admin SQLite deployment does not need it |
| yoyotsao/teledrive | Browser talks GramJS MTProto directly for file bytes; Python handles auth and SQLite metadata | https://github.com/yoyotsao/teledrive, default `master`, commit `514df196e57b2b8129eda68be398ebdc1066340f`, 2026-10-04; GitHub API reported no SPDX license | Demonstrates that byte transfer can bypass the Python data path; useful long-term client comparison | Browser-held Telegram credentials and direct client MTProto complicate server-side WebDAV/rclone consistency |
| 99apps-id/teledrive | FastAPI backend + React/Vite; Telegram-backed storage, web file manager, durable deletion queue, encrypted credentials | https://github.com/99apps-id/teledrive, default `main`, commit `f46a7ba1fc0e015c3db3ba62fdb3b22b1e67771e`, 2026-07-23; GPL-3.0 | Durable deletion queue/reclaim and explicit operator model are good operational patterns | GPL code and a different feature surface; no code copied |

Official/project links checked: https://tgdrive.github.io/teldrive/ and the repository READMEs/API metadata above. These are external observations, not a security or license certification of the projects.

## Decision

**Keep SQLite + Telethon + WebDAV/rclone as the production architecture for this iteration.** Add recovery and idempotency inside the existing modules rather than introducing PostgreSQL, Redis, microservices, a second account, or a new upload destination.

Reasons:

1. The current failure modes are local correctness issues (short reads, ambiguous part adoption, lost responses, unbounded manifest reads, host path leakage), not SQLite throughput limits.
2. The existing WebDAV/rclone/Jellyfin surface depends on the local index and part reader; a storage backend rewrite would expand the risk surface without evidence that it solves a measured bottleneck.
3. Teldrive's PostgreSQL design is a useful reference for a future multi-writer service, but the current deployment is single-admin and resource-constrained; forcing a database migration now would violate the "no unproven migration" constraint.

## Evolution path (documented, not all implemented)

1. **Keep the current store** and make the library layer a narrow `StorageBackend` boundary in a future iteration. No such abstraction is claimed as completed in 0.1.29.
2. **Immutable file versions and part maps**: new versions complete before the active index switches; old message ids remain in `superseded_parts_json` as read-only evidence. Automatic remote deletion of superseded objects remains disabled.
3. **Durable send intent**: `LibraryPart.send_random_id/send_state/send_fingerprint` and migration `0011` are the first step. A future iteration can add a generic outbox if other senders need the same guarantee.
4. **Manifest and recovery**: manifests omit the host root and are read with hard bounds. A recovery drill must use a temporary database and synthetic manifest, never the production database.
5. **Read path**: audit Range 206/416, cross-part seek, short reads, disconnect behavior, single-flight cache fills, LRU disk budget and cold/hot TTFB before changing cache policy. This round records the checklist; it does not claim a cache benchmark.
6. **Optional future work**: client-side encryption, S3/independent backup, or per-library channels are candidates only after key backup, recovery, permission and cost analysis. No automatic migration or purchase.

## Open questions / next round

- Measure real read amplification, RPC count, effective MiB/s, cache hit rate and cold/hot TTFB with synthetic local fixtures before changing cache sizing.
- Compare TDLib/gotd/GramJS on maintenance, resource use and migration cost only if Telethon becomes a measured bottleneck.
- Decide whether a generic send outbox is needed beyond `LibraryPart`; do not generalize before a second sender needs it.
- Keep the P0 historical source-cleanup state and Guard/Reaper thresholds untouched.
