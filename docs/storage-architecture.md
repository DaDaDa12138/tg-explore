# Storage architecture review (tg-copy)

- Date: 2026-12-23
- App version: 0.1.51 (iteration 066 identity evidence classification, read diagnostics conservation and preview resource closure)
- Scope: compare Telegram-backed file storage designs and record the evolution decision for tg-copy. No production migration, new account, purchase, or upload destination was introduced.

- v0.1.37 (iteration 055) turns the version table into the read/write boundary: `library_parts` is keyed by `(file_id, version_uuid, idx)`, a candidate gets its own UUID and parts, and `_publish_file_version` switches the `LibraryFile` current pointer in one transaction while the previous current stays readable. Cleanup now verifies the manifest generation ledger (sent state, receipt message/document, UUID, payload digest, size, source hash), captured upload policy/ephemeral source, and all checks for the exact version/layout/account/peer; a newer failed/interrupted/rate_limit/queued/running check blocks an older success. Automatic deletion uses a durable `deleting` receipt, a same-directory quarantine rename, post-rename identity/writer/integrity verification, and only then unlink; a missing path is recorded as `external_missing`, never as an application-confirmed `deleted`. Migration 0015 adds per-version parts, source ctime, version job id, and append-only manifest events.
- v0.1.37 also extends the read-only restore plan to versions/parts/ledger/tombstones, adds duplicate remote-message and channel/document/DC/account validation on import, and binds check commit to the inspected version, layout and source snapshot. It is still a dry-run planner: there is no apply command, no automatic remote GC, and no cross-process/FS/Telegram transaction claim. Sample verification is not a full-content proof; legacy unknown rows remain retained.
- v0.1.36 adds a read-only restore dry-run CLI (`scripts/ops/restore_plan.py`), rejects duplicate remote messages in manifests, validates import part channel/document/DC/account identity, and keeps the staging version provenance aligned after hashing. No schema change.
- v0.1.35 (iteration 054) makes source cleanup a separate, fail-closed decision. Upload DONE, a verified part and a sent manifest are necessary but never sufficient: deletion requires the exact immutable version UUID, trusted digest provenance, a matching successful verification receipt under the library policy, the fixed manifest generation/digest/source hash, the source inode/device/size/mtime snapshot and the completion claim. Legacy rows without this evidence stay retained; they are not backfilled as verified.
- v0.1.35 also separates logical files from immutable versions (`library_file_versions`, current/staging/failed/superseded), records digest provenance (`original_local_bound`, `trusted_authenticated_backup`, `import_claim_unverified`, `legacy_unknown`, `absent`), and stores each manifest publish intent in `library_manifest_generations` (append-only; payload/UUID/random_id/source hash immutable). Migration 0014 is additive.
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

## Iteration 054: cleanup gate, immutable versions and recovery (v0.1.35)

### Cleanup is a separate decision

- `LibraryFile.status == DONE` and `manifest_state == sent` only mean the remote bytes were sent and the manifest was published. They do not authorize deletion of the local source.
- Every deletion path (`_cleanup_source`, `_delete_watch_source`, `_delete_job_sources`, `_remove_source`) calls `LibraryWorker._cleanup_gate` before unlinking. The gate is fail-closed and checks:
  - the file's immutable `version_uuid` and a trusted `hash_provenance` (`original_local_bound` or `trusted_authenticated_backup`);
  - the job is not failed/cancelled/paused, the manifest is `sent` with message id, payload, digest, size, UUID, generation and source hash;
  - `_manifest_source_hash` still equals the job's stored source hash for the exact file/part generations;
  - a successful `LibraryFileCheck` with `layout_version == 2`, the same version UUID, file version, layout hash, account/channel, `identity_state == confirmed`, a mode at least as strong as the library's verify policy, and a trusted hash source;
  - for full checks, `content_sha256 == row.sha256`; for local-source checks, the check's source size/mtime/inode/device match the row;
  - the current path is inside the declared library/watch root, the source inode/device/size/mtime still match, and watch completion is proven by the claim/integrity rules.
- A rejected gate records `cleanup_state=retained` with the reason and keeps the source. A passed gate writes a durable `LibrarySourceCleanup` intent (`deleting`) before unlink and a `deleted`/`failed` receipt after. A source that disappears before unlink is recorded as `already_missing`, not treated as a successful deletion of a changed file.
- Legacy rows with missing version, provenance, check, manifest generation or source identity are retained. There is no bulk backfill and no reinterpretation of old `verified_at`.

### Versions and provenance

- `library_files` remains the logical file/current pointer. `library_file_versions` stores immutable candidates: `staging`, `current`, `failed`, `superseded`. A new upload creates/updates a staging version; publishing happens only after all parts are stored.
- **Correction (055):** the 054 implementation stored candidate metadata but still overwrote `library_files`/`library_parts` during upload and only switched the version row state at publish. The 055 migration moves parts to `(file_id, version_uuid, idx)` and makes `_publish_file_version` switch the current pointer in one transaction, so a failed candidate now really leaves the old current readable. The 054 statement below that “a failed candidate never replaces the readable current version” is therefore true only after 055.
- Digest provenance is persisted with the file and version. Only `original_local_bound` and `trusted_authenticated_backup` can support source-free full verification or cleanup. `import_claim_unverified` (a SHA supplied by an imported manifest) is not trusted evidence; `legacy_unknown` and `absent` remain unknown.
- Upload hashing and range upload are still separate file opens. The worker re-checks `source_matches` (size/mtime/inode/device) and re-hashes the source after all parts are sent; a change fails the candidate. A stable-fd upload path remains future work.
- `LibraryFileCheck` rows carry `layout_version`, `version_uuid`, `content_sha256` and `hash_provenance`; a successful automatic check and the inspected snapshot are committed in one transaction, while a failed check is evidence only and never changes upload DONE or source cleanup state.

### Manifest generations

- Each publish intent is appended to `library_manifest_generations` keyed by `(job_id, generation)`. Payload, SHA-256, UUID, random id, size, created time and source hash are immutable once written.
- A retry reuses the exact payload and random id; `unknown`, `pending` and `sending` states are reconciled by searching the target channel and matching channel/document/caption/size/generation/digest before any resend. A full search page or multiple matches keeps the intent unknown rather than minting a new random id.
- A changed source creates a new generation; the old generation remains recorded for audit/recovery. Source cleanup requires the current sent generation and its exact source hash.

### Read identity and recovery

- For legacy parts without a stored document id, a read observes the current message/document identity once, validates the remote account and part map, and locks that identity for the whole read; the message cache is keyed by the observed identity. Empty identities are never used as a cache key.
- `importer.plan_restore` is a read-only dry-run planner: it reports added/conflicts/deleted_markers/unknown/missing/unchanged for a manifest against existing rows without writing the database. Tombstones are markers for recovery only; no remote deletion is automatic.

### Migration 0014

`0014_cleanup_gate_versions` adds the provenance/version/cleanup columns to `library_files`, the evidence columns to `library_file_checks`, and creates `library_source_cleanups`, `library_manifest_generations` and `library_file_versions`. It is additive; downgrade drops only these new objects.


### Iteration 054 synthetic read benchmark (per-process runs)

Command (one process per chunk size, sequential; seed 53; 8 MiB synthetic payload):

```bash
for size in 65536 524288 1048576 4194304; do
  PYTHONPATH=backend .venv/bin/python scripts/dev/bench_read_path.py \
    --scratch .tmp/bench-054 --chunk-sizes $size \
    --out .tmp/bench-054/read-bench-$size.json > /dev/null
done
```

| Chunk | Cold RPC | Random 25 reads RPC / wire | TTFB p50 / p95 (mock ms) | Cache files | Peak RSS KiB | CPU s |
|---|---:|---:|---:|---:|---:|---:|
| 64 KiB | 128 | 107 / 6.69 MiB | 0.288 / 1.503 | 248 | 128,960 | 0.7287 |
| 512 KiB | 16 | 15 / 7.50 MiB | 0.311 / 0.835 | 44 | 130,016 | 0.5475 |
| 1 MiB | 16 | 16 / 8 MiB | 0.700 / 3.616 | 29 | 130,004 | 0.5265 |
| 4 MiB | 16 | 16 / 8 MiB | 1.081 / 4.561 | 16 | 137,836 | 0.5613 |

All tiers had hot-cache 0 RPC, one upstream load for 8 concurrent readers, zero cache bytes on low disk, and zero metadata requests. Raw JSON and environment/command metadata are packaged in the iteration 054 source review ZIP. These are mock read-path numbers, not a production latency claim; production defaults were not changed in this iteration.


- v0.1.38 (iteration 055 hotfix): Linux rename updates the moved inode ctime, so cleanup now compares only inode/device/size/mtime after quarantine rename; watch ticks now check for an active library job before mutating file rows, so a concurrent tick cannot clear `job_id` of a running upload and strand its verified candidates. Both paths have regression tests.

## Iteration 055: cleanup gate R2, immutable version parts and recovery consistency (v0.1.37)

### Cleanup gate R2

- `LibraryWorker._cleanup_gate` now requires the exact current immutable version and its `LibraryFileVersion` row published by the same job, trusted provenance, a successful check for that version/layout/account/peer, and all checks for the same version/layout/account/peer: queued/running or a later failed/mismatch/interrupted/rate_limit result blocks an older success. A failure for a different version does not poison the old version.
- The gate binds the captured `cleanup_policy` and `source_snapshot` from the upload job, not only the current watch/library policy. The manifest must have a sent `LibraryManifestGeneration` ledger row with matching UUID, payload, digest, size, source hash, generation, random id, message id, document id, document size, document DC and canonical channel peer. Job options alone are not sufficient.
- Automatic deletion writes a durable `deleting` receipt, renames the file to a unique same-directory quarantine name, re-checks the moved object's inode/device/size/mtime, writer/integrity state, then unlinks. A replacement inode or a failed check restores or preserves the object; a path that was already missing is `external_missing`, not an application-confirmed `deleted`. Cleanup receipts are idempotent per file/version/check/manifest generation.
- Source cleanup is selected only for non-terminal states; `cleaned`, `deleted`, `external_missing` and `quarantine_conflict` are terminal. A historical `source_deleted_at` without a current receipt is surfaced as `historical_deleted_marker`, not confirmed deletion.

### Versioned parts and read boundary

- Migration `0015_version_parts` adds `library_parts.version_uuid`, changes the unique key to `(file_id, version_uuid, idx)`, adds source ctime/version job fields, and creates append-only `library_manifest_events`; `library_manifest_generations` gains document peer/DC/size receipt columns.
- A candidate upload has its own UUID and part rows. The current `LibraryFile` row and its parts remain unchanged until the candidate passes verification and its manifest has been sent. `_process_file` verifies the candidate first and marks it `verified`; `_write_manifest` selects verified candidates, and only after send/reconcile does `_publish_job_candidates` call `_publish_file_version` to atomically mark the old current `superseded`, the candidate `current`, and copy the candidate pointer fields to `LibraryFile`. A failed candidate is marked `failed` and does not change the current row; a failed or unknown manifest leaves the candidate verified-but-unpublished and the source retained.
- Readers (`stream.load_parts`, API `_current_parts`, verification and cleanup gate) load parts for the current `version_uuid` with a legacy fallback only when no versioned rows exist. `_queue_watch_items` and `_upsert_files` never overwrite a DONE current row on a changed source; they enqueue a new candidate.
- WebDAV GET/Range/PROPFIND and the Web UI version block read the same current snapshot; an old current remains readable while a candidate is staging or failed. This is tested with a real FastAPI/WebDAV client and synthetic bytes.

### Manifest transaction and recovery

- Manifest payloads contain only immutable file/version/part identity fields (no mutable `part.status`); `_manifest_source_hash` hashes that canonical projection. `LibraryManifestEvent` appends state transitions. Success and reconciliation write the observed peer/document/DC/size receipt into both the ledger and job options; the cleanup gate requires those fields.
- Restore dry-run (`scripts/ops/restore_plan.py`) reads versions, parts and tombstones read-only, compares part maps as well as size/SHA, and reports conflicts/unknown for missing or mismatched maps. It remains a planner: no apply, no remote deletion and no cross-process/Telegram transaction is claimed.
- Import rejects duplicate remote messages and validates channel, document, DC, account and caption against the observed message.

### Known limits

- Full cross-version crash/fault matrix (crash between quarantine rename and unlink, two workers, network loss at every manifest transition) is covered by targeted tests and receipts, not by a formal exhaustive model check.
- The production evidence is limited to natural upload jobs observed after deployment; no real “candidate failed while old current plays” sample has been forced in production.
- The 055 synthetic benchmark is not run in this iteration; 054 numbers remain the only measured mock baseline and are not a production latency claim.


## Iteration 056: archive exceptions workbench and quarantine intents (v0.1.39 / v0.1.40 hotfix)

- Read-only exception projection (`backend/app/library/exceptions.py`) lists per-version failures, verified candidates that are not current, cleanup/source-retention issues and historical unknowns. `GET /api/library/libraries/{id}/exceptions` supports server-side kind/scope/job/q filtering, sorting and pagination; `GET .../exceptions/export` returns sanitized CSV/JSON; `GET .../exceptions/{file_id}` returns current/candidate/version/job/manifest/check/cleanup/quarantine evidence and a read-only review plan. Absolute host paths are redacted to `<path>`.
- Migration 0016 adds `library_quarantine_intents`. Cleanup persists an intent (file/version/job/check/manifest generation, source identity, original and quarantine paths, attempt id) before the quarantine rename. Post-rename lstat/identity/writer/integrity/unlink failures restore only when the original path is free; otherwise the object stays at the recorded quarantine path and the file becomes `quarantine_conflict`/`unknown`, never `deleted`/`external_missing`. Startup reconciliation of unfinished intents restores only a verified identity into an unoccupied path, records an `unknown` cleanup receipt, and never claims deletion.
- The workbench performs no upload, no Telegram call, no source deletion and no candidate creation. Historical objects without a persisted intent are not retroactively classified as deleted or quarantined.


## Iteration 057: file-grouped archive exceptions, candidate comparison and persisted reviews (v0.1.41)

- Migration `0017_archive_reviews` adds `library_archive_reviews` (unique per file + issue key), append-only `library_archive_review_events`, and quarantine retry columns (`retry_count`, `next_retry_at`, `last_error`). Reviews record a human conclusion and note keyed by a backend-computed evidence fingerprint; they never publish, retry, delete, or verify remote readability.
- `GET /api/library/libraries/{id}/exceptions` defaults to `group=files` (one logical file per row, candidates nested and never merged) while `group=versions` keeps the 056 flat response. Filters cover kind, open/active/reviewed/history scopes, review status, candidate state, manifest evidence, task and free-text. The detail endpoint scopes every job, manifest ledger, check and cleanup record to the exact file/version; comparing trusted hashes reports only local digest identity, never live remote proof.
- `POST .../exceptions/{file_id}/reviews` requires the current evidence fingerprint and optional revision. Evidence drift returns 409 `EVIDENCE_CHANGED`; concurrent review updates return 409 `REVIEW_CHANGED`. Reopening keeps prior notes and appends an event. Human “reviewed” does not silence active jobs, `quarantine_conflict`, `cleanup_unknown`, or `cleanup_retry_waiting`.
- The default file view filters and counts historical deleted markers in SQL and materializes only non-history rows; flat version view/export share the same scope. Detail queries one file, its versions, and only that file's jobs/parts/checks/receipts/intents. These bounds are measured on the real production fixture after deployment and recorded in the iteration report.
- Cleanup hardening: unresolved intents (`pending`, `quarantined`, `quarantine_conflict`, `unknown`) block the cleanup gate and watch-source re-arm for the same version or source identity. A same-attempt retry waits for bounded exponential backoff instead of creating unbounded failed intents. `_restore_quarantine` reports partial recovery when unlink of the quarantine path fails, leaving both paths recorded as a conflict. Recovery prioritizes pending/quarantined intents and sweeps persistent conflicts/unknown entries with a cursor, so they cannot starve new work.
- CSV export sanitizes spreadsheet formula prefixes in all whitelisted text fields; JSON keeps the same whitelist without CSV quoting. Exports above the explicit limit are refused rather than silently truncated. No Telegram reads or media byte reads occur in the workbench.
- Known limits: comparison is index/digest based; evidence drift is detected by fingerprint at write/read time, not by a live Telegram inspection. Production review writes were not performed; persistence is exercised through the real backend fixture E2E and API tests.

## Iteration 058: exact-version remote metadata probes (v0.1.43)

- Migration `0018_remote_probes` adds `library_remote_probes`: an append-only record of a user-requested metadata-only Telegram probe for one exact library/file/version/target role. A partial unique index allows at most one queued/running probe per account; the worker allows one running probe globally and never overlaps an active upload/verification job.
- `POST /api/library/libraries/{id}/entries/{file_id}/remote-probes` validates the exact immutable version and its exact `library_parts` rows (no legacy empty-UUID fallback), requires complete channel/document/account identity and a valid `check_layout`, then queues at most 32 parts with a 60-second budget, short cooldown and bounded queue. `GET .../remote-probes/latest?version_uuid=` and `GET .../remote-probes/{probe_id}` return persisted evidence without contacting Telegram.
- The probe reads only message metadata via `get_messages(InputPeerChannel(...), ids=...)`; it never downloads, streams or hashes media bytes. Before execution and before completion it reloads the target and compares a fingerprint over library, file, version, exact parts, target role and account; a changed target completes as `target_changed`. Results distinguish metadata match, remote missing, identity/size mismatch, permission/rate-limit/offline/timeout/network and unknown. They never assert content integrity or playability and never mutate current index, official checks, manifests, cleanup, or reviews.
- The file detail adds a compact “远端元数据” card for the exact current version; the archive-exception comparison mounts separate cards for the current and candidate versions. Review drafts keep their baseline fingerprint/revision: when evidence or another reviewer changes in the background the draft is preserved, submission is blocked, and re-confirmation is explicit.
- Cleanup receipt reconciliation now requires non-zero matching library/file/version plus sufficient job/check or source identity. A receipt with an `attempt_id` only settles the matching attempt; a legacy receipt without one settles only when it is the unique identity match. Ambiguous receipts leave conflicts unknown; the repair path never promotes an unverified deleted intent.

### Known limits

- Production remote probes are not executed without explicit operator authorization for external Telegram reads; production checks are limited to read-only UI/API entry and untouched persisted state. The full queue/result flow is exercised against the real backend fixture with only the Telegram metadata boundary stubbed.
- A matching metadata probe is evidence for the inspected parts only; it does not prove media bytes, hash, playability, or recoverability.
- Local resource gate was below 1 GiB during part of this iteration; full CI is the authoritative validation, with targeted fixture tests recorded where resources allowed.

## Iteration 059: remote probe queue and result workbench (v0.1.44)

- Migration `0019_remote_probe_queue` extends `library_remote_probes` with `batch_id`, `expires_at`, `cancelled_by_name`, and `cancel_reason`, replaces the per-account active uniqueness with one running probe per account plus one active probe per exact target, and adds `library_remote_probe_batches` for idempotent batch requests. Existing queued rows receive a 30-minute expiry; downgrade refuses to drop the new indexes while an account still has multiple active probes.
- `POST .../remote-probes/preview` is a pure database check over exact file/version/role targets: it validates layout, account/channel identity, capacity, existing active probes and cooldown, returns per-target eligibility, binding tokens and reasons, and never contacts Telegram. `POST .../remote-probes/batches` requires a request key and the preview bindings, re-validates the whole batch in one transaction, rejects any invalid target without leaving a partial batch, and replays the same request idempotently. Batches are limited to 5 targets and 64 parts; each account may have 5 active queued/running probes, globally 16, with one running probe overall.
- `GET .../remote-probes` returns a persisted summary, filters, pagination and wait reasons without writing or contacting Telegram. `POST .../batches/{batch_id}/cancel` and `POST .../remote-probes/{probe_id}/cancel` only cancel queued, unexpired probes; running probes are not interrupted. Queued rows expire after 30 minutes and are never sent to Telegram after expiry. `POST .../remote-probes/lookup` returns the latest persisted probe for up to 100 exact targets; `GET .../latest` accepts an optional target role.
- The worker persists `checked_parts` after each successful part in a small transaction, respects shared FloodWait windows and paused accounts, waits for running/immediate upload or verification jobs, and never overlaps an active probe. Before execution and completion it revalidates the exact target fingerprint. A restart marks running probes interrupted and keeps queued probes subject to expiry.
- Applicability is computed from the current database binding: only a completed `metadata_match` whose exact target fingerprint still matches is shown as `as_of`/“当时一致”. A changed current pointer, candidate state, parts/layout or missing identity keeps the historical result but marks it stale, invalid or unknown and never green.
- The archive-exception workbench now lets operators select exact current/candidate versions across filters with a tray (max 5 targets, max 64 parts), preview and confirm a batch, open the queue dialog from the header or the `xqueue=1` deep link, filter/search records, cancel queued probes or an unstarted batch, and open the exact version. File detail and the existing per-version cards link to the same queue. Result wording remains limited to remote metadata and never claims playability, completeness or deletability.

### Known limits

- Production remote probes remain unauthorized in this iteration: production verification is read-only (health, schema, empty persisted state, entry points and deep link) and does not send Telegram requests or create review/probe rows. The full queue/result flow is exercised against the real backend fixture with only the Telegram metadata boundary substituted.
- Queue listing currently computes applicability and wait reasons per row in Python; it is bounded by page/filter needs but not yet optimized for very large histories.
- Local memory stayed below the project resource gate, so full CI remains the authoritative test run.

## Iteration 060: restore preview workbench (v0.1.45)

- Adds a read-only restore preview workbench under “媒体库 → 访问 → 索引恢复”. It lists exact manifest generations from `library_manifest_generations` plus pointer-only historical jobs that have no ledger row for the same job/generation. The list never selects manifest payloads or hashes them; it shows receipt metadata and marks checksum state as unverified until an exact generation is previewed or downloaded.
- `POST /api/library/libraries/{id}/restore-preview` verifies the stored raw UTF-8 manifest bytes against recorded size/SHA-256, format, library/job/uuid/generation, created time, and library account/channel scope, then parses them with the existing `importer.parse_manifest`. A pointer source is rejected with `ledger_available` when an immutable ledger row exists for the same job/generation; changed bindings return 409. Limits are 8 MiB, 10,000 manifest files, and 50,000 parts per manifest.
- Classification reuses `importer.plan_restore` and keeps one primary category per path: unchanged, added, conflicts, deleted_markers, unknown, missing. Duplicate paths are always conflicts; entries the importer rejects are listed separately as invalid. Conservative interpretation downgrades entries without SHA/version evidence to unknown, and conflicts that differ only in optional part identity fields to unknown. The comparison loads only current local rows for paths present in the selected manifest; it never scans the whole library, reads media bytes, contacts Telegram, or writes jobs/probes/reviews/manifests/cleanup records.
- `GET .../restore-manifests` provides cursor pagination, source/state/job filters, and a summary without payload access. `GET .../restore-manifests/download` returns the exact stored bytes; `GET .../restore-preview/report` returns the preview JSON. Both use attachment disposition, `Cache-Control: private, no-store`, and `nosniff`. The workbench can filter/search categories and reasons, inspect invalid entries and parser errors, and open via the `?xrestore=1` deep link.
- The existing “从频道重建索引” import path is unchanged but is now a secondary action behind an explicit confirmation dialog. It states that the action visits Telegram and writes the index, is not a restore preview, and sends no request when cancelled. The preview workbench never calls the import endpoint.
- No database migration is included; schema remains at revision 0019.

### Known limits

- Restore preview is an index/manifest comparison, not an apply command: it does not restore files, modify current versions, delete markers, or prove that media bytes are playable. `hash_provenance` remains recorded evidence unless bytes are separately verified.
- The receipt state `sent` means a local send receipt was recorded; it is not proof that a remote message still exists. Manifest hashes are compared as recorded values and are not a live Telegram verification.
- Production preview is read-only: real non-empty generation preview and raw-byte download are verified against the production database without creating jobs, probes, reviews, manifests, or cleanup intents. No real Telegram probe/import is executed.


## Iteration 066: identity evidence classification, read diagnostics conservation and preview resource closure (v0.1.51)

- **Identity inventory is one strict classification pass.** `GET /api/library/libraries/{library_id}/identity-inventory` now classifies each non-deleted file by its current version only: `complete`, `insufficient`, `conflict`, `legacy` or `not_applicable`, with one of 22 stable reason codes (for example `layout_invalid`, `part_count_mismatch`, `document_size_mismatch`, `duplicate_message`, `send_identity_missing`, `legacy_material`, `zero_byte_file`). Strong evidence requires the expected complete contiguous layout, byte offsets and lengths, canonical channel/message/document id/document size/account binding, valid part status and a sent delivery state; field presence alone is not enough. A signed 64-bit `send_random_id` is valid even when negative (the earlier `> 0` test dropped real identities). Missing parts, count mismatch, gaps/overlaps, illegal or duplicate indices/messages, document-size mismatch, failed or tombstoned candidates, old empty-UUID rows and current+old version coexistence become explicit conflict/insufficient/legacy reasons instead of borrowing another version. Summary, reason counts and filtered items come from the same bounded query; category partitions sum to the total, and `category`/`reason` filters, pagination, `generated_at`, `rules_version` and `stale` are returned. Nothing contacts Telegram and no message/document/channel/account/version identifiers are returned.
- **Inventory UI drills down to the existing file detail.** The library Access tab card shows the five categories with counts, the statistics timestamp and a manual refresh (30 s client cache, no polling); selecting a category or reason opens a bounded paginated list whose rows link to the existing `/api/library/entries/{fileId}` detail view. Category/reason/page live in URL parameters (`invcat`, `invreason`, `invpage`) so deep links, back navigation and library/account scope switches keep working. Empty, not-generated, stale and failed states are distinct and never render a fabricated zero.
- **Read diagnostics conserve across bucket expiry.** `begin`/`finish` are attributed to their own buckets; when the start bucket expires after the finish, the completed counters stay while the window totals remain conserved. The API exposes `started_in_window`, `settled_in_window`, `settled_from_outside_window`, `coverage_reason`, per-window evicted/untracked counts and process-history totals, so partial observation is never presented as zero traffic. The UI formats overflow percentiles and copy consistently, and the synthetic overflow fixture is internally consistent.
- **Account health is state-first and account-scoped.** `GET /api/accounts` selects recent rows per delivery state instead of taking the latest 20 overall, so normal skipped rows can no longer crowd out failed/retrying/flood events; recent abnormal events use a real time window, and `/deliveries?delivery=ID` carries the account scope with 403/404 preserved for mismatched or unknown ids.
- **Preview admission follows the real worker and the real response.** A preview reservation lease is released only when its owned worker thread has finished and every lease-bound payload (POST report, raw manifest download, report download) has been sent or dropped. Cancelling an awaiter, a queued task or a disconnected socket no longer releases the CPU/bytes reservation early. Raw manifest downloads, report downloads and the POST report share the same admission, total deadline and CPU offload; 503 `preview_busy` responses carry `Retry-After`. The default admission budget is 320 MiB (two 160 MiB estimate caps). Byte-preserving raw manifests and reports are unchanged.
- **Benchmark evidence is self-describing.** `scripts/dev/bench_manifest_contract.py` records commit, app version, CPU model, environment and method, measures real HTTP-over-TCP routes for preview/report/raw, runs 1 MiB and 8 MiB at concurrency 1 and 2 for both engines, and covers cancellation drain and overload rejection. CI publishes `bench-manifest-066.json`.
- **Database and scope.** No schema change; Alembic remains at revision 0019. Production verification is read-only: no Telegram probe, import, identity write or media payload request.

### Known limits (iteration 066)

- The classification is a local-evidence judgement. `complete` means the stored metadata is internally consistent; it is not a live remote verification and never authorizes skipping the identity lock, deletion or re-send checks.
- Inventory results are cached in-process for 30 seconds per library/account/database; `refresh=true` bypasses the cache, and a failed refresh keeps the previous result marked `stale`.
- Preview reservations are process-local, like the diagnostics they accompany; a crashed process loses its reservation state, and an already-running worker thread still finishes even after its request is cancelled.
- Benchmark numbers are synthetic CI measurements, not production load. Production deployment and its read-only smoke are recorded separately in the iteration report.

## Iteration 065: Telegram health diagnostics, resource safety and legacy identity inventory (v0.1.50)

- **Account health is explanatory, not a new control surface.** `GET /api/accounts` now includes a process-local health summary derived from persisted deliveries, sources, the runtime flood window and the database flood fallback. Online/paused/session-blocked state is kept separate from delivery health. It reports pending/retrying/failed/exhausted counts, a reliable next-retry timestamp, the current cooldown only when the runtime or a future database `flood_until` is present, recent observed FloodWait seconds, catch-up source failures classified into stable labels, and at most 20 recent abnormal events with successes collapsed. Raw exception text, channel names, phone numbers, remote message/document ids and tokens are not returned. `GET /api/deliveries/{delivery_id}` adds an account-scoped detail route for `/deliveries?delivery=ID`; mismatched accounts get 403 and unknown ids get 404. There is no “retry all”, “ignore flood” or “reconnect all” button, and no automatic FloodWait shortening or extra concurrency.
- **Read diagnostics cover partial observation explicitly.** Scopes are keyed by `(library_id, account_id)`. At capacity, the least-recently-used inactive scope is evicted; active scopes are pinned, and only when every slot is active does a new request run untracked. The response exposes `coverage`, `tracked`, `evicted_scopes` and `untracked_requests`, so missing counters are never presented as confirmed zero traffic. Fixed latency histograms have an explicit overflow bucket for samples above 60 seconds; the method becomes `fixed-histogram-overflow` and percentile overflow flags/counts are returned. Begin and finish are attributed to their own buckets, including when the start bucket has aged out. `observed_since` is never earlier than process start, the oldest retained bucket or the scope creation time. The UI defaults to four abnormal-first recent rows, expands to 20, keeps desktop key columns visible without page-level horizontal scrolling and documents chunk-hit versus request-hit and ASGI-accepted versus client-received bytes.
- **WebDAV has one finish/release path per read.** Preflight, identity lock, stream-slot admission, buffered/streaming body, terminal send, shutdown and unexpected database exceptions all finish the observation exactly once and release slots. A failed or cancelled read is never reported complete; ASGI-accepted bytes are not client-received bytes. Buffered reads hold a bounded buffer slot for the entire payload send (the stream slot is released before the network send), preventing slow clients from pinning an unbounded number of full buffers. Concrete `version_uuid` reads with no child rows fail closed instead of borrowing pre-version empty-UUID rows or the `parts_json` projection; legitimate legacy empty-UUID rows still use the strict legacy path.
- **Preview CPU permits follow real threads.** `restore_preview` uses owned bounded `ThreadPoolExecutor` queues. A permit is released only when the real worker function returns; cancelling an HTTP/AnyIO awaiter cancels queued work and stops waiting, but a running thread keeps its slot. Queue length, active and waiter counts are bounded. Admission is acquired before `load_material`, reserves bytes conservatively, and the whole preview request has one total deadline that returns structured 503 `preview_busy` with `Retry-After`; no AsyncSession/ORM object crosses a thread boundary, and `Material` plus its receipt are immutable snapshots. The independent Python audit and the Rust core/wheel/GIL-release path are retained; no new Rust range planner is introduced.
- **Legacy identity inventory is read-only.** `GET /api/library/libraries/{library_id}/identity-inventory` aggregates current-version evidence server-side with a bounded page size. It classifies identity as confirmed/legacy_unknown/unknown/not_applicable and document id/size/material evidence without exposing remote identifiers or contacting Telegram. Missing current-version parts are reported as unknown, never as confirmed zero; no database writes are performed.
- **Database and scope.** No schema change; Alembic remains at revision 0019. Production verification remains read-only: no active Telegram probe, import, rebuild, legacy write, cache clear or media payload request.

### Known limits (iteration 065)

- Account health is process-local for the live flood window and resets on restart; persisted delivery/source evidence survives restart, but a cooldown inferred only from old history is not presented as a live countdown.
- Read diagnostics remain process-local and bounded; evicted or untracked scopes make coverage partial and cannot be reconstructed from the remaining counters.
- The preview total deadline bounds request waiting and admission; an already-running owned worker thread is allowed to finish and keeps its concurrency slot until it exits.
- The legacy identity inventory is a classification of stored evidence, not a remote verification. It intentionally does not contact Telegram or backfill missing identities.
- No database migration is required; production deployment and read-only smoke are recorded separately in the iteration report.

## Iteration 064: trusted read diagnostics, single-snapshot ReadPlan and non-blocking validation (v0.1.49)

- **Diagnostics follow the ASGI send boundary.** `ReadObservation` distinguishes request start, preflight/identity lock, response headers, the first non-empty body frame accepted by ASGI, body completion, reader-produced bytes and ASGI-accepted bytes. Buffered and streaming responses share one state machine; a body generator finishing is not completion, and a failed terminal send is not counted as accepted. `finish()` only falls back to an explicit `sent_bytes` when no ASGI-accepted bytes were recorded, so real accepted bytes cannot be overwritten. The first-byte metric is now server-first-body; the internal reader first chunk remains separately named `reader_first_chunk_ms`. WebDAV metadata requests, Telegram metadata RPCs, Telegram media payload, cache hit/miss/coalesced/bypass, and cache hits with/without a legacy identity RPC are separate counters. Recent observations remain bounded and never store paths, document ids, tokens, cookies or response bodies.
- **The 24-hour window really rolls.** `ReadDiagnostics` keeps 288 five-minute buckets and removes buckets older than the current window even when the scope is active. Active observations are protected from LRU/TTL eviction; if every scope is active, a new scope is served with detached counters rather than evicting an active one, and this policy is visible in the technical details. A request that began before the window is still represented when it finishes. Clock rollback clears the rolling buckets and recent ring. The API/UI wording is “当前进程近 24 小时”; diagnostics remain process-local and reset on restart or worker change.
- **One immutable read plan per WebDAV read.** `LibraryStreamer.build_read_plan` validates bounds, the global part map, account/channel scope and segments locally, then freezes a `ReadPlan` containing library/account/channel, file id/size/mtime/version UUID, range, part-map fingerprint, segments, touched parts and legacy-identity state. `lock_read_plan` resolves only touched legacy document identities and returns a new frozen plan; `WebDAVApp` performs the lock before response headers and returns 5xx/503 with zero media payload on failure. `iter_range` consumes the same plan, so a preflight `load_parts` snapshot is not reloaded for the body. Strict legacy parsing accepts only exact built-in ints, enforces signed i64 and field minima, canonicalises channel ids before duplicate-message checks, rejects user/group marked channels, and fails closed on unknown/known or same-channel duplicates. Existing cache namespaces, coalescing, cancellation, short-read and low-disk behavior are preserved; a cache hit still reports whether a legacy identity RPC was required.
- **Native validation releases the GIL; preview CPU work is bounded.** The PyO3 binding copies raw bytes and expected fields into Rust-owned values, then calls `py.detach(|| validate_core(...))`; Python is not touched inside the detached region, and panics remain structured fail-closed errors. `manifest_native.native_info()` exposes `gil_released`. `preview_manifest` is split into async DB material/load, a bounded CPU verification worker, async existing-row loading and a bounded CPU report worker. `anyio.to_thread.run_sync` with a `CapacityLimiter` is used; admission timeout returns a structured 503 `preview_busy`, cancellation discards the result, and no AsyncSession/ORM object is passed to a worker. The independent Python audit remains mandatory for rust/shadow modes. `verification.cpu_worker` records the worker mode, concurrency, admission timeout and audit flag.
- **Benchmarks are sample-count aware.** The manifest benchmark uses nearest-rank percentiles (`ceil(p*n)-1`) and asserts `p50 <= p95 <= max`; p95 is not reported below 20 samples. 10 KiB/1 MiB runs use at least 20 samples, 8 MiB uses at least 10 (p95 requires 20), and route/concurrency runs use at least 20 batches. It records warmup, sample counts, method, CPU, RSS baseline/peak/delta, event-loop heartbeat, a `/healthz` probe and a synthetic WebDAV cache-hit Range that exercises the real `WebDAVApp._get` path. Python reference, native binding, native+audit, shadow, preview core and full route are measured separately; fake Telegram latencies are not presented as real playback performance.
- **No Rust range planner.** Profiling in this iteration did not establish the pure Range planner as a CPU/allocation hotspot worth moving, so the Python planner remains authoritative. No Telethon sender, SQLite, FastAPI or React rewrite was performed.
- **Database and scope.** No schema change; Alembic remains at revision 0019. Production verification is read-only: no Telegram probe, import, full media read, legacy identity write, cache clear or database rewrite is performed. The production deployment and read-only smoke are recorded separately in the iteration report.

### Known limits (iteration 064)

- Diagnostics remain process-local and reset on restart; they are not shared across workers. A newly started worker shows an empty state rather than a fabricated healthy value.
- Server-first-body is an ASGI acceptance timestamp and excludes client RTT. It is not a client-visible playback latency.
- `ReadPlan` binds the database snapshot used at request start; if the database changes after planning, the request either continues with that immutable snapshot or fails closed, never mixing two snapshots.
- The Python planner remains in use. Native Rust covers only the manifest envelope contract; GIL release is measured for that validation path, not for a future range planner.
- 8 MiB benchmark numbers are synthetic CI/local measurements, not production load. Production deployment and its read-only smoke are recorded in the iteration report.

## Iteration 063: read diagnostics, local-first range planning and strict native contract (v0.1.48)

- **Read diagnostics are passive and bounded.** `backend/app/library/read_diagnostics.py` keeps process-local scopes keyed by `(library_id, account_id)` with at most 64 scopes, 20 recent observations per scope, a 24-hour TTL and fixed latency histogram buckets. It records only real WebDAV GET/Range observations: first-byte latency, bytes sent, upstream bytes, cache hit/miss/coalesced/bypass, metadata calls and a stable error category. It stores no paths, document ids, tokens or response bodies, creates no extra upstream I/O, and adds no SQLite/disk/scheduled work. `GET /api/library/libraries/{library_id}/read-diagnostics` authenticates the current user, derives the library account relation server-side, rejects a mismatched `account_id` with 403, and returns an explicit process-local/restart-clears/not-shared-across-workers description. The existing library access view shows a compact diagnostics card with refresh, empty/error states, copyable sanitized summary and expandable technical details; there is no new top-level menu and no one-click repair.
- **WebDAV reads plan locally before remote identity confirmation.** `LibraryStreamer.plan_read` validates request bounds, the global part map (duplicates, negative fields, overlapping offsets, duplicate remote identities), account/channel scope and the requested segments before any legacy part identity is resolved. `iter_range`/`read_exact`/`hash_range` resolve only the parts touched by the request, after the full touched set is locked; invalid ranges, gaps and overlapping boundaries fail before `messages.get`, `get_messages` or payload reads (0 metadata calls, 0 payload I/O). The existing global integrity checks, version namespace, cache coalescing/cancellation, short-read and low-disk behavior are retained. `WebDAVApp` records metadata-only requests (HEAD/PROPFIND/304/empty GET), rejected ranges and media observations without changing response semantics.
- **Native contract is independently expected and strictly audited.** `manifest_contract.CONTRACT_VERSION` is the single expected version; the native shim requires the declared module/result version to be an exact int equal to it, validates the exact success/error field sets, strict JSON types and bounds, and validates verification scope/evidence (including required and exact key sets). The Rust parser rejects integer tokens outside signed i64 before serde_json can coerce them to float. `restore_preview` validates native status/code/message/evidence, compares verification and data with a type-sensitive recursive strict JSON comparison, and audits every rust result against the Python reference; `engine=rust` still performs the independent Python audit, shadow compares all fields, and audit/evidence failures return 500/503 instead of clean. Shared golden vectors increase from 28 to 34 (including `-0`, `2^53+1`, finite exponents and `1e400`). CI runs the real wheel/Python differential and a synthetic-size benchmark covering Python reference, native binding, native+Python audit, shadow, preview core and the full read-only preview route.
- **No Rust range core this iteration.** The local-first planner benchmark on 128 parts/8 MiB measured valid-plan p50 about 84 µs (p95 about 142 µs), rejected-plan p50 about 0.5 µs, with zero metadata/payload requests. This is not a demonstrated CPU/allocation hotspot relative to reads and parsing, so the Python planner remains authoritative and the D condition is not met. Measurements are synthetic local numbers, not production load.
- **UI follow-ups.** Restore-preview technical details show the actual validation mode, native metadata, contract version and whether the independent Python audit ran; shadow mode metadata is read from `verification.shadow`. “原始 Manifest 大小” is the correct label, local agreement reasons use the neutral `info` tone with raw codes available, and the import confirmation still sends zero requests when cancelled. Read diagnostics and restore-preview mobile layouts remain within the 320/390 px viewport.
- **Database and scope.** No schema change; Alembic remains at revision 0019. No Telegram probe/import/media read was performed for this iteration's implementation verification; production verification is read-only.

### Known limits (iteration 063)

- Diagnostics are process-local: they reset on restart, are not shared across workers, and only reflect requests observed by the process serving the API. A newly started worker shows an empty state rather than a fabricated zero/normal result.
- Read diagnostics observe metadata-only and rejected requests without pretending they are media reads; no data means “not observed yet”, not “healthy”.
- The Python planner remains in use; the Rust core still covers only the manifest envelope contract. No remote byte verification is claimed by restore preview.
- The production deployment and its read-only smoke are separate from local/CI evidence and are recorded in the iteration report.

## Iteration 062: native manifest core and lossless restore preview (v0.1.47)

- `rust/tgcopy-manifest-core` is a pure Rust implementation of the strict manifest envelope contract (bounded strict JSON, finite numbers, duplicate-key and lone-surrogate rejection, i64 bounds, UUID normalization, timezone-aware timestamps with overflow checks, scope evidence, raw files/parts limits and size-before-hash checks). `rust/tgcopy-manifest-py` is a thin PyO3 0.30.1 `abi3-py312` binding built by maturin 1.16.0 into the top-level `tgcopy_manifest_native` module; the Rust toolchain is pinned to 1.89.0. The Rust core owns no SQLite, Telegram or authorization code.
- `backend/app/library/manifest_native.py` is the transport shim. `RESTORE_MANIFEST_ENGINE` keeps `python` as the default and accepts `shadow` or `rust`; a missing wheel, missing `validate_envelope`, ABI/contract mismatch or native failure fails closed with a structured 503 and never falls back to Python. `shadow` keeps the Python reference authoritative and requires agreement on every security-relevant verification field, the parsed JSON data and an independent audit of the native evidence. `rust` audits the native result against the raw bytes, expected identity/scope and strict Python JSON before returning `engine=rust`; a disagreement is a 500 `manifest_engine_mismatch`.
- The Python reference and Rust core share `backend/tests/fixtures/manifest_contract/vectors.json` (28 golden vectors), exercised independently by `backend/tests/test_library_restore_contract_062.py` and `rust/tgcopy-manifest-core/tests/golden.rs`. Contract fixes include timestamp `OverflowError`/offset boundaries, non-finite numbers, lone surrogates, tombstone field validation, sanitized error messages (no path/unknown-key echo), explicit `hash_state` and 413 evidence without a fake empty-byte hash. `RestoreVerification` exposes `hash_state` and native metadata; `computed_size`/`computed_sha256` are optional for non-computed errors.
- Numeric and compatibility policy: all integer fields are strict signed 64-bit JSON integers (booleans, floats and numeric strings are rejected); identity/size/part lengths are positive, generation/part index/offset are non-negative, and channel/document metadata may be zero or absent when the producer does not know them. Non-finite numbers, duplicate keys, lone surrogates and nesting beyond 64 levels are rejected. Unknown top-level fields are rejected, while unknown nested fields inside file/part objects are ignored for forward compatibility; timestamps accept an ISO-8601 date-time with a required timezone offset, up to six fractional digits and UTC normalization. Historical manifests without `account_id`/`channel_id` remain valid and record `db_relation` scope evidence instead of claiming a manifest comparison.
- `frontend/src/api.ts` can return the exact response bytes through `apiRaw`; `frontend/src/lib/sha256.ts` computes a raw SHA-256. The workbench keeps the POST preview response bytes as the report snapshot, verifies request token, library/account/material identity, SHA-256 and UTF-8 text before download, and never calls the legacy GET report endpoint. The report therefore preserves 64-bit integers and all entries exactly. Results are sorted differences-first and paginated (25/50 per page) with search/filter/page-size reset, compact category buttons, a retry action on preview errors, and technical details showing the actual engine, hash state, response SHA-256, shadow agreement/mismatch fields, native metadata and scope evidence.
- CI adds a `rust` job (fmt, check, clippy, core tests, `cargo audit`, wheel build and import) and the `check` job installs the wheel before the existing `make ci`/E2E gates. The Dockerfile builds the wheel in a separate `manifest-wheel` stage and installs only the wheel into the runtime image; cargo/rustc/maturin/target are absent from runtime. No database migration is included.
- The real-fixture generation 3 has 30 entries (including `9007199254740993` and `9223372036854775807` in the raw manifest) to exercise pagination and exact-byte export; the existing 061 deep-link, race, read-only and import-cancel semantics are retained.

### Known limits (iteration 062)

- Native execution requires the built wheel; production remains in `python` mode until a verified native deployment and read-only smoke test show `engine=rust`. `shadow` and `rust` deliberately fail closed when the wheel is absent or incompatible.
- The Rust core validates the envelope only; `importer.parse_manifest` and `plan_restore` still own item classification, and no Telegram, media-byte or index write is performed by preview.
- The report snapshot is bound to the POST response, not to a later database state; re-run preview for fresh evidence.
- Production verification remains read-only; no real Telegram probe, import or media byte read is performed.

## Iteration 061: reliable restore preview and strict manifest contract (v0.1.46)

- The restore workbench now treats the library and account as part of the operation identity. `/library?lib=5&xrestore=1` opens the requested library only when it belongs to the current account; an invalid or inaccessible `lib` keeps the explicit request visible as an error and never silently falls back to the first library. Initial account hydration and account switches are separate: only an actual account change clears the old library/file state.
- Preview requests use `AbortController`, a request sequence and a complete material key (library, source, ledger id or job/generation, UUID, SHA-256, size). A late response, a response for another library/account, a closed dialog or a changed generation cannot replace the current result or clear its loading state. The result view replaces the long material list, offers “返回材料列表”, and shows the library, account, generation and generation time without requiring the user to scroll past every material.
- The report download is now the exact JSON snapshot of the preview response held in memory (including all items, not only the filtered page). The legacy `GET .../restore-preview/report` remains for API compatibility and explicitly re-runs the preview against the current database; the UI no longer uses it for the displayed report. Raw manifest download remains the exact stored bytes.
- `backend/app/library/manifest_contract.py` is the shared strict envelope gate: strict JSON (no duplicate keys, NaN/Infinity, bounded depth), strict positive integers (no bool/float/string coercion), UUID normalization for 32-hex and hyphenated forms, timezone-aware timestamps, explicit scope evidence, raw files/parts limits and size checks before hashing. `_load_existing` uses exact current-version parts and only falls back to the legacy empty-version parts when the file's current version itself is empty. Empty manifests and incomplete scope/count evidence cannot be reported as `clean`.
- Restore list/preview responses and structured errors have Pydantic schemas and OpenAPI contracts. `RESTORE_MANIFEST_ENGINE` accepts `python`, `shadow` or `rust`; the Python reference is active. Shadow/Rust call `app.library.manifest_native.validate_envelope` when a native wheel is present; a missing or failing native module fails closed with a structured 503 and never silently falls back. Shadow records only an agreement flag and engine name.
- The import confirmation locks the selected library/account at open time, rechecks the target before POST and closes if the scope changes. Cancelling still sends zero requests.

### Rust core decision (iteration 061)

- Stage A target remains a pure Rust envelope validator exposed through a PyO3/maturin wheel and called in-process by `_verify_manifest_bytes`; it must not own SQLite, Telegram or authorization.
- This iteration found `cargo`/`rustc` 1.100.1 and crates.io reachability, but no `maturin`/pyo3 cache, and local `MemAvailable` stayed below the project 1 GiB gate. No native wheel was built or verified, so no Rust crate is shipped or enabled in production. The Python contract and fail-closed engine switch are the rollback/forward-compatible boundary.
- Entry gate for a later iteration: locked crate + Cargo.lock, `cargo fmt --check`, `cargo clippy`, `cargo test --locked`, wheel build/import on the runtime Python/architecture, shared contract vectors, real route tests, CI coverage, multi-stage image without Rust toolchain in runtime, and a production-like read-only smoke test. Stop if any gate fails; keep Python mode.

### Known limits

- The in-memory report snapshot is bound to the preview response; it does not claim that the database or remote Telegram state is unchanged after the preview. Re-run preview to compare again.
- Scope evidence without manifest-level account/channel fields is explicitly recorded as `db_relation`; it proves the database binding, not a remote Telegram message.
- Rust validation is not active in this release. `shadow`/`rust` modes fail closed until a verified native wheel is installed.
- Production verification remains read-only; no real Telegram probe, import or media byte read is performed.
