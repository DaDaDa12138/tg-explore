# Storage architecture review (tg-copy)

- Date: 2026-12-18
- App version: 0.1.34 (iteration 053 remote identity + verification root hotfix)
- Scope: compare Telegram-backed file storage designs and record the evolution decision for tg-copy. No production migration, new account, purchase, or upload destination was introduced.

- v0.1.34 is a verification hotfix: manual verification of watch-sourced files now uses the configured library root as `job.root` (not the external watch inbox), and a job that fails before the file loop closes its queued check evidence. No schema change beyond 0013.
- v0.1.33 (iteration 053) adds per-part remote document identity, an authoritative child part map, source snapshots bound to inode/device/mtime, atomic check evidence, fixed manifest publish intents, and strict cache namespaces. Migration 0013 is additive; legacy rows remain `legacy_unknown` and are not backfilled.

## Current tg-copy shape

- v0.1.32 fixes `fetch_range` alignment: Telegram `upload.getFile` requires 4 KiB-aligned offsets; the reader now aligns down, reads the enclosing span and returns only the requested slice. This is required for file-level sample verification (middle/tail) and arbitrary WebDAV ranges.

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
5. **Read path (051 evidence)**: `fetch_range` now returns the exact requested bytes; `stream`/`cache` use versioned identity keys; references have a TTL and document identity. A synthetic 8 MiB fixture (`scripts/dev/bench_read_path.py`, no network) measured: 64 KiB chunks cold 128 RPC, 512 KiB/1 MiB/4 MiB cold 16 RPC; hot reads 0 RPC; cold 4 KiB tail seek 3/3/6/16 RPC for those chunk sizes. These are local mock numbers, not production TTFB or bandwidth.
6. **Optional future work**: client-side encryption, S3/independent backup, or per-library channels are candidates only after key backup, recovery, permission and cost analysis. No automatic migration or purchase.

## 051 architecture evidence

- **Retain SQLite + Telethon + WebDAV/rclone.** The read-path defects were correctness and identity issues, not evidence of a SQLite throughput limit.
- **Versioned cache before policy tuning.** Chunk identity includes the file version, channel/document and part layout; message cache includes account/channel/document identity. This prevents a new file version from reading an old chunk even when a library has no full SHA.
- **Reference lifetime is explicit.** `file_reference` values are treated as expiring handles (300 s TTL in-process, identity checked on reuse/refresh), consistent with the official rule that they must be refreshed from the source message. TDLib/tdesktop both keep reference-bearing remote locations and invalidate/refresh them rather than treating them as permanent ids.
- **rclone VFS comparison.** rclone full cache tracks sparse downloaded ranges and has size/age/min-free budgets; its fingerprint is size+mtime+hash and `--vfs-fast-fingerprint` is explicitly less accurate. tg-copy keeps its own per-chunk versioned cache and guard reserve, and does not adopt rclone cache modes or fingerprint policy. The 4 MiB baseline reduced RPC count versus 64 KiB but did not prove a production throughput win; no production parameter was changed.
- **Bounded upload tasks.** The uploader uses a sliding window instead of one task per 512 KiB part; this bounds memory for 3.9 GiB files.

## 052 architecture evidence

- **Keep SQLite + Telethon + WebDAV/rclone.** The new failures were identity, evidence and budget correctness problems, not a measured database bottleneck. No PostgreSQL/Redis/microservice, new account or upload destination was introduced.
- **Cache is a bounded, namespaced read accelerator.** Chunk keys include library, account, channel/access hash, file version, message/document identity, part offset/length and chunk size. The cache tracks valid chunks separately from temporary files, enforces a hard/soft byte budget with an indexed eviction pass, accounts for incoming writes and treats `statvfs` errors as low disk (bypass). It never deletes temp or non-cache files. A shared multi-process budget is not implemented; that remains PARTIAL rather than a claimed guarantee.
- **Evidence is append-only history, not upload state.** `LibraryFileCheck` (migration 0012) binds each explicit check to file id, version, layout digest, account/channel, mode and job. A newer failed check does not erase a historical full success; a size check does not become full verification. Layout and version are re-checked before commit.
- **Source resolution is explicit.** Watch-source rows use their source root; ordinary rows use the library root; escapes, tombstones, deleted sources and non-regular files are unavailable. Metadata checks do not require a local file; sample/full checks do.
- **TDLib/tdesktop/rclone comparison.** TDLib keeps remote file locations with DC/access-hash/reference and refreshes expiring references; Telegram Desktop keeps the same reference-bearing model. rclone's VFS cache tracks sparse downloaded ranges and has size/age/min-free budgets, but its fingerprint is size+mtime+hash and its cache modes are not a drop-in for tg-copy's per-chunk evidence. tg-copy retains its own namespaced cache and source-of-truth index; no rclone cache mode or production chunk size was adopted.

### Synthetic read-path baseline (iteration 052)

`scripts/dev/bench_read_path.py` uses an 8 MiB synthetic file, a fake `iter_download`, and the real `ChunkCache`/`fetch_range`. It does not use Telegram or production data. Results from the local run (JSON saved as `.tmp/read-bench-052.json` during development):

| Chunk | Cold RPC / wire | Hot RPC | 3 cold 4 KiB seeks RPC / wire | 4,099-byte unaligned seek | 2-part cross read | 8 concurrent same-chunk readers |
|---|---:|---:|---:|---:|---:|---:|
| 64 KiB | 128 / 8 MiB | 0 | 3 / 192 KiB | 1 RPC / 64 KiB, 16.0× | 2 RPC / 128 KiB | 1 upstream load |
| 512 KiB | 16 / 8 MiB | 0 | 3 / 1.5 MiB | 1 RPC / 512 KiB, 127.9× | 2 RPC / 1 MiB | 1 upstream load |
| 1 MiB | 16 / 8 MiB | 0 | 6 / 3 MiB | 2 RPC / 1 MiB, 255.8× | 4 RPC / 2 MiB | 1 upstream load |
| 4 MiB | 16 / 8 MiB | 0 | 16 / 8 MiB | 8 RPC / 4 MiB, 1023.3× | 16 RPC / 8 MiB | 1 upstream load |

Additional checks: a different file version forced a new namespace load (1/1/2/8 RPC for the four chunk sizes); a waiter cancelled while the owner loaded did not cancel the owner; low free space returned bytes with zero cache files written. These are local synthetic measurements, not production latency or bandwidth; no production default was changed.


## 053 architecture evidence

- **Remote object identity is per part, not per file.** `LibraryPart` stores nullable `document_id`, `document_dc_id`, `document_size` and `remote_account_id` (migration 0013). A send acknowledgement or trusted claim persists the observed identity atomically with the message id; an existing identity that differs from a fresh observation is `unknown`, never overwritten. `stream.load_parts` prefers the child table and validates the strict JSON projection. Historical rows without identity remain `legacy_unknown`; a first observation is evidence, not a historical confirmation. No bulk backfill was performed.
- **Source snapshots are filesystem-bound.** `verification.SourceSnapshot` records path, size, mtime, inode and device; `SourceHandle` opens with `O_NOFOLLOW`, checks `fstat` against the snapshot, reads with `pread` and rechecks the path and descriptor after hashing. Replacing a source at the same path with equal size is detected as `local source changed during verification`, not reported as remote loss.
- **Check evidence is committed in one transaction.** `_commit_check_success` re-reads the file, library and parts, verifies version/account/channel/layout, and only then writes `LibraryFileCheck` success fields (`identity_state`, `observed_document_ids`, `hash_source`, source snapshot). A stale layout/version becomes `FAILED/integrity`; upload state (`status`, `attempts`, `next_attempt_at`) is not changed by a failed check.
- **Trusted hash enables remote-only full checks.** `size` needs only metadata. `sample` and `full` require a local source, except `full` may use a 64-hex trusted `LibraryFile.sha256` to compare the whole remote stream (`trusted_hash_vs_remote`). Without either, full is not offered (409). Metadata-only success never claims content verification.
- **Manifest publication is an immutable intent.** `LibraryJob` stores the exact canonical manifest bytes, SHA-256, size, `created_at`, UUID, caption, `random_id`, generation and source hash before sending. A retry reuses the same bytes and `random_id`; content changes create a new generation. `FloodError` is surfaced as `RetryLater` with the server wait; timeout/lost/duplicate responses become `unknown` and are not blindly resent with a new id. Host roots are omitted from payloads.
- **Cache namespaces are strict.** Chunk paths must match the five-segment namespace (library/prefix/digest-or-nohash/32-hex/chunk) and `.bin` regular files; symlinks, outside paths and temp files are not evicted. The in-memory index is updated on LRU touch and eviction; low-disk bypass remains conservative. A shared multi-process budget is still not implemented, so multi-process enforcement remains PARTIAL.
- **Reads lock the part map snapshot.** A stream read loads the authoritative child part map once and uses per-part document/channel/account identity for cache keys and message checks; a split file no longer applies the first part's document id to every part.

### Synthetic read-path baseline (iteration 053)

`scripts/dev/bench_read_path.py` now adds deterministic random reads (seed 53: 24 reads at 4 KiB/512 KiB/1 MiB offsets plus EOF), local first-byte TTFB percentiles, and reports cache files/documents/RSS/CPU. It still uses an 8 MiB synthetic file and a fake transport; no Telegram, WebDAV or production traffic is involved. Local run JSON was saved as `.tmp/read-bench-053.json` during development.

| Chunk | Cold RPC / wire | Hot RPC | Random 25 reads RPC / wire | TTFB p50 / p95 | 8 concurrent | Cache files / dirs | RSS | CPU |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 64 KiB | 128 / 8 MiB | 0 | 107 / 6.69 MiB | 0.226 / 0.342 ms | 1 upstream | 248 / 12 | 250,880 KiB | 0.730 s |
| 512 KiB | 16 / 8 MiB | 0 | 15 / 7.50 MiB | 0.311 / 0.835 ms | 1 upstream | 44 / 12 | 250,880 KiB | 0.800 s |
| 1 MiB | 16 / 8 MiB | 0 | 16 / 8 MiB | 0.700 / 3.616 ms | 1 upstream | 29 / 12 | 250,880 KiB | 0.900 s |
| 4 MiB | 16 / 8 MiB | 0 | 16 / 8 MiB | 1.081 / 4.561 ms | 1 upstream | 16 / 12 | 250,880 KiB | 1.029 s |

All runs kept 4,099-byte unaligned seek, 2-part cross-read, version isolation, waiter-cancel-owner survival and low-disk zero-cache checks; 64 KiB still has the highest cold RPC count, while larger chunks trade fewer RPCs for larger wire reads. These are local synthetic numbers, not production latency or bandwidth, and no production default was changed.

## Evolution phases (053–056)

1. **053 (this iteration):** remote identity, source snapshot, atomic evidence and fixed manifest intent. No storage backend change.
2. **054 (planned):** staging/current atomic switch for new file versions, with explicit recovery and read-only old versions; no automatic remote deletion.
3. **055 (planned):** read-path performance work only after real bounded measurements; keep cache budget and reference lifetime explicit.
4. **056 (planned):** evaluate a storage backend or backup design only if a measured bottleneck justifies it; keep SQLite + Telethon + WebDAV/rclone as the current production architecture.

## Open questions / next round

- Measure real read amplification, effective MiB/s, cache hit rate and cold/hot TTFB with a bounded test channel only if authorized; the synthetic fixture above is the current baseline.
- Compare TDLib/gotd/GramJS on maintenance, resource use and migration cost only if Telethon becomes a measured bottleneck.
- Decide whether a generic send outbox is needed beyond `LibraryPart`; do not generalize before a second sender needs it.
- Keep the P0 historical source-cleanup state and Guard/Reaper thresholds untouched.
