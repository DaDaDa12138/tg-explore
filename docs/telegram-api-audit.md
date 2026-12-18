# Telegram API audit (tg-copy)

- Date: 2026-12-18
- App version: 0.1.37 (iteration 055 cleanup gate R2, per-version parts and recovery consistency)
- Library: Telethon 1.45.0 (`uv.lock`; installed in `.venv`)
- Telegram API layer observed in official docs: 225; installed Telethon 1.45.0 reports TL layer 229 (verified locally with telethon.tl.alltlobjects.LAYER)
- Scope: library upload, part send/adoption, manifest download, verification and the errors that can change durable state. This is an audit of the paths touched in this iteration, not a claim that every Telegram method used by the product is verified.

- v0.1.37: versioned part maps keep candidate parts out of the current reader; cleanup requires the manifest generation ledger receipt and captured policy, and treats missing paths as `external_missing`. No new Telegram API guarantee is claimed: `messages.sendMedia` ack, `getMessages` identity and `getFile` range semantics remain mock/source verified, with real production evidence limited to the observed samples.
- v0.1.36: import validation now checks the observed message channel, document id/DC, account and size against the manifest before indexing; duplicate remote messages are rejected. Restore dry-run is a read-only SQLite/manifest CLI.

## Official references checked

- Uploading and downloading files: https://core.telegram.org/api/files (layer 225; schema and error list)
- `messages.sendMedia`: https://core.telegram.org/method/messages.sendMedia
- `upload.saveBigFilePart`: https://core.telegram.org/method/upload.saveBigFilePart
- Error handling: https://core.telegram.org/api/errors
- Machine-readable error database: https://core.telegram.org/api/errors.json
- File references: https://core.telegram.org/api/file-references
- Telethon documentation: https://docs.telethon.dev/
- Telethon 1.45.0 local signatures checked with `inspect.signature` for `send_file`, `upload_file`, `iter_download`.
- `updateMessageID` constructor (layer 225, read 2026-12-18): https://core.telegram.org/constructor/updateMessageID and https://core.telegram.org/constructor/updateMessageID.md — fields `id:int`, `random_id:long`; it is sent when a message with a client `random_id` gets an identifier.
- Telethon chats vs channels (read 2026-12-18): https://docs.telethon.dev/en/stable/concepts/chats-vs-channels.html — `message.chat_id` for a channel is marked (`-100…`), `utils.resolve_id` returns the raw id plus `PeerChannel`.
- `messages.sendMedia` (layer 225, read 2026-12-18): https://core.telegram.org/method/messages.sendMedia and `.md` — `random_id:long`, `peer:InputPeer`, `message:string` caption, result `Updates`.
- rclone VFS documentation (read 2026-12-17): https://rclone.org/commands/rclone_mount/
- TDLib/tdesktop source snapshots (metadata only, not vendored): https://github.com/tdlib/td `ba53e6ae`, https://github.com/telegramdesktop/tdesktop `a963d094`.

## Interface matrix

Status vocabulary: **doc checked** = official page read; **source checked** = local wrapper and its caller read; **mock verified** = deterministic test or fixture exercises the behavior; **real sample observed** = production/test-channel traffic actually observed. Missing real-channel evidence is recorded as PARTIAL, not inferred.

| Path | Wrapper / caller | API and parameters | Error/retry/idempotency behavior | Evidence | Status |
|---|---|---|---|---|---|
| `upload.saveFilePart` / `upload.saveBigFilePart` | `backend/app/telegram/upload.py:upload_range`, `_upload_big_range`; called by `LibraryWorker._process_file` | Part size 512 KiB recommended; `part_size % 1024 = 0` and `524288 % part_size = 0`; `saveBigFilePart` above 10 MB; `file_total_parts`; temp storage lasts minutes to hours | `FILE_PARTS_INVALID`, `FILE_PART_TOO_BIG`, `FILE_PART_SIZE_CHANGED`, `FILE_PART_X_MISSING`, `MD5_CHECKSUM_INVALID`; retry is finite (`PART_RETRIES`), FloodWait is surfaced | docs; source; uploader tests for exact length/short read; no live RPC | doc/source/mock |
| `messages.sendMedia` | `backend/app/pipeline/deliver.py:send_library_document`; called by `jobs._process_file` and `_write_manifest` | `random_id` is a 64-bit idempotency key; `InputMediaUploadedDocument`; `InputFile`/`InputFileBig`; `message` is caption | A response may be lost after the server accepted the request; retry the same logical send with the same `random_id`; `RANDOM_ID_DUPLICATE` means the id was already used. `send_file()` drops `random_id`, so raw `SendMediaRequest` is used | docs; source; `test_deliver.py` handle-reuse test; `test_library.py` lost-send retry test | doc/source/mock |
| `messages.getMessages` with `search` | `jobs._claim_part` | Search is a hint, not an identity check; the wrapper now requires exact caption, document size, channel, and a unique match | Ambiguous matches are not adopted; old rows without intent are only adopted with a full SHA-256 token | source; tests for wrong caption/size/ambiguity | source/mock |
| `upload.getFile` / `iter_download` | `deliver.fetch_range`; `stream._load_block/read_exact`; `jobs._download_manifest_bounded` | `fetch_range` requests a 4 KiB-aligned power-of-two chunk (≤512 KiB), trims to the exact requested length and stops at document EOF; stream rejects over-read/short reads; manifest reads are hard-bounded | Empty/non-bytes replies are short reads; oversize manifests are rejected; no retry is hidden inside the range primitive. Full-file downloads keep the 512 KiB request size | official files page; source; exact-range tests 100/5000 bytes and over-reading fake transport | doc/source/mock |
| File references | `deliver.Sender._fresh/_refresh_reference`; `stream._iter_part`; `cache.MessageCache` | `file_reference` expires and is not a permanent object id. Cached references now carry a 300 s TTL plus `(chat_id,message_id,document.id,size,access_hash,dc_id)` identity; chunk/message cache keys include version, channel and document identity | Refresh is serialized per key, rechecks freshness, rejects a changed document, and returns no data instead of using a stale reference; FloodWait remains surfaced. No cross-account reuse | official file-references page; source; reference TTL/mismatch mock tests; no live expired-reference sample | doc/source/mock / real PARTIAL |
| Channel identity in messages | `backend/app/telegram/peers.py`; `cache.MessageCache`; `library/jobs._claim_part`/`_verify_file`; `library/verification.check_layout`; `routes_library`; `stream` | DB stores raw channel id; Telethon `message.chat_id` is marked (`-100…`); `PeerChannel.channel_id` is raw. `canonical_channel_id` accepts only `PeerChannel`/marked channel/positive raw; `PeerUser`/`PeerChat`/missing identity are rejected | A raw id is never compared with a marked `chat_id`; a channel-0 historical row stays unknown and is not adopted or used to delete. Cache namespace includes channel id and access hash | Telethon docs; real `types.Message` unit tests; no live channel sample | doc/source/mock |
| `messages.sendMedia` acknowledgement | `deliver.send_library_document`; `telegram/send_ack.message_from_send_response`; `jobs._process_file`/`_write_manifest` | The response is `Updates` (`updates`, `updatesCombined`, `updateShort*`, `updatesTooLong`). A sent message is confirmed only through a unique `UpdateMessageID(random_id,id)` whose id resolves to a message with the expected channel, document size and caption | Missing/ambiguous mapping, `UpdatesTooLong`, wrong channel/message/size/caption, or an empty short response leaves the part unknown with the same durable `random_id`; no new id is minted and no blind retry/delete happens | official constructor/method pages; source; `test_send_ack.py`; `test_deliver.py` | doc/source/mock / real PARTIAL |
| `channels.getMessages` / `messages.getMessages` | `cache.MessageCache.get`; `jobs._inspect_file`; `stream._load_block` | Message lookup by id on `InputPeerChannel(raw, access_hash)`; size/document/channel are checked after fetch. A freshly sent message can satisfy verification only when its id/size/peer match the durable part | Cached messages are keyed by library/account/channel/access hash/version/document/size; `force=True` is used for verification and content reads. A changed document/channel is a miss or an explicit failure, not a cache hit | source; stream/cache tests; mock only | doc/source/mock |
| FloodWait / SLOWMODE / RANDOM_ID_DUPLICATE | `runtime.note_flood`, `LibraryWorker._process_file` | `FLOOD_WAIT_X` and `SLOWMODE_WAIT_X` are server-authoritative waits; `RANDOM_ID_DUPLICATE` is a duplicate random id | FloodWait is re-raised as `RetryLater` after noting the deadline; duplicate random id marks the part unknown and reconciles before another send; no account rotation | official error database descriptions; source; mock tests | doc/source/mock |
| 303 redirects / DC migration | Telethon client | `FILE_MIGRATE_X`, `USER_MIGRATE_X`, etc. require repeating against the indicated DC | Telethon owns transport redirects; app does not implement a second account or DC bypass | official errors page; no app-level test | doc checked / upstream |
| `messages.deleteMessages` / cleanup | cleanup worker (outside this iteration's touched paths) | Remote deletion must follow durable cleanup intent; library source cleanup remains separate | No new remote delete path was added; historical cleanup receipts are read-only | source review from earlier iteration; not re-exercised here | source checked / PARTIAL |

## Findings and changes in iteration 052

- Post-release production sample found a real alignment bug in `deliver.fetch_range`: middle/tail sample offsets and unaligned WebDAV ranges were passed to `upload.getFile` without 4 KiB offset alignment; Telegram returned an empty chunk and the strict short-read guard failed the file. v0.1.32 aligns the read start down to 4 KiB, requests the enclosing span, and slices the requested bytes; wire offset/limit remain aligned. Regression tests cover unaligned middle samples.

1. **Raw vs marked channel IDs** — the library database intentionally stores the raw channel id because `InputPeerChannel` needs it, while Telethon `message.chat_id` is marked (`-1000000000456` for raw 456). The previous code compared those directly and could reject every real message as "another channel". `backend/app/telegram/peers.py` is now the single conversion/validation boundary; user/group/missing peers are rejected, and historical `channel_id=0` remains unknown.
2. **Verification is separate evidence** — `library_file_checks` (migration 0012) records each explicit check's file generation, layout digest, mode, result, safe error category, job and timestamps. The upload lifecycle (`status`, `attempts`, `next_attempt_at`) is no longer changed by a failed metadata/content check; a size check cannot overwrite or erase a previous sample/full success. Latest failure and last historical success are returned separately.
3. **Explicit check entry** — `POST /library/entries/{file_id}/verify` defaults to `size` (fresh metadata only), requires a trusted local source for `sample`/`full`, rejects duplicate active checks and legacy path-only jobs, and binds the request to `file_id`/version/layout. A tombstone, changed file, changed layout, or stale check cannot become current-version evidence.
4. **Send acknowledgement** — a `messages.sendMedia` response is accepted only with a unique `UpdateMessageID` mapping to the expected message id and matching channel/document size/caption. `UpdatesTooLong`, empty/mixed responses, or missing mapping produce `unknown`, preserving the durable `random_id`. Claim search now requires a nonzero channel proof and treats a full search page as truncated evidence, not as a unique hit.
5. **Cache budget and identity** — chunk cache enforces hard/soft limits with a bounded index, accounts for incoming bytes and conservative low-disk handling, and never deletes non-cache/temp files; disk namespace includes library/account/channel/access-hash/version/document/part layout. A split file no longer applies the first part's document id to every part. Multi-process shared-cache coordination is not claimed as complete.
6. **Legacy manifest and source** — manifests remain bounded; the host root is not written in new manifests. Source resolution is shared by the API and worker and refuses tombstones, deleted sources, escapes and non-regular files. A content check without a trusted local source fails as `local_source`, while `size` still works from metadata.

## Findings and changes in iteration 051

1. **Exact ranges** — `fetch_range` previously returned the first transport chunk unchanged; a 100-byte request could yield 4096 bytes. It now loops until the exact range is filled, trims over-read bytes and rejects empty/short replies. `stream` also clamps an over-reading sender and checks identity on every read.
2. **Versioned cache identity** — chunk paths and message-cache keys include library, account/channel identity, file version, part layout, message id and document identity. A file without a full hash gets a version-derived namespace rather than sharing the old hash-less key; `max_bytes=0` no longer writes to disk.
3. **Reference refresh** — references are keyed by channel/message and validated by document identity with a 300 s TTL; refresh is locked per key and refuses a changed document. A stale reference cannot silently serve bytes from a new file version.
4. **Claim ambiguity** — search failure, truncation or multiple matches mark the send unknown and wait for reconciliation; they are not treated as "not sent". Caption/message/text, document size and channel are checked; legacy rows require a full SHA token.
5. **Verification evidence** — metadata is fetched with `force=True`, local content checks refuse a missing/changed source, and the successful mode (`size`/`sample`/`full`) is persisted only if the file version is unchanged at commit. A failed check never refreshes `verified_at`.
6. **Bounded upload tasks** — the large-file uploader uses a sliding window (`2×` concurrency factor) instead of pre-creating one task per 512 KiB part.

## Findings and changes in iteration 050

1. **Short read in hashing** — `_hash_sync` used to stop at EOF and return a digest for a shorter range. It now validates offset, length, file bounds, and exact bytes read.
2. **Part-size capability** — `choose_part_bytes` no longer silently raises a too-small account limit to 8 MiB; an invalid capability is rejected before sending.
3. **Part adoption** — `_claim_part` no longer accepts the first document returned by search. It checks exact caption identity, remote document size, channel, and uniqueness. The token derived from `library.id/rel_path/size` is treated as a hint, never as content identity.
4. **Persistent send intent** — each part stores `send_random_id`, `send_state`, and `send_fingerprint` before the network call. Timeouts/lost responses become `unknown` and are reconciled; a retry reuses the same `random_id`; `RANDOM_ID_DUPLICATE` is handled explicitly.
5. **Sender handle reuse** — `send_library_document(random_id=...)` reuses an already uploaded `InputFile`/`InputFileBig` instead of uploading it a second time. This is required because the library path uploads a byte range first.
6. **Verification mode** — the last successful mode (`size`, `sample`, `full`) is persisted on the file. Sample hashes are file-level first/middle/last samples, not a full hash; the UI reports the mode and does not turn sample into full verification.
7. **Manifest privacy and bounds** — newly written manifests omit the host `root`; manifest downloads are bounded and length-checked. Historical manifests are read as-is and not rewritten.
8. **Superseded parts** — before replacing a part layout or a file version, old message ids are snapshotted as read-only evidence; they are not auto-deleted.

## Explicitly not verified this iteration

- No real Telegram test channel or live RPC was used; production remains read-only for this audit.
- `stream`/`cache`/reference refresh are now source-checked and mock-tested for exact ranges, versioned keys, TTL and changed-document rejection; a real expired-reference sample is still absent, so the file-reference row remains real-sample PARTIAL.
- Runtime account/session and FloodWait deadline sharing across all callers were not re-audited end-to-end in this iteration.
- No claim is made that every Telegram error or Bot API/MTProto/TDLib difference is covered.
- Telethon's default layer can move independently of the official page layer; the installed 1.45.0 schema must be checked before pinning a layer in future work.

## Explicitly not verified in iteration 052

- No real Telegram test channel, real `UpdateMessageID` response, expired `file_reference`, DC migration, or real `channel_id=0` history was exercised. Those rows remain mock/source evidence and are not marked PASS for real traffic.
- The cache benchmark is a local 8 MiB synthetic read path with a fake `iter_download`; it records RPC/wire/logical bytes and local CPU/RSS, not Telegram latency, bandwidth or TTFB. Multi-process cache budget coordination remains PARTIAL.
- The official layer 225 page is not a claim that the installed Telethon schema has been exhaustively diffed; only the listed constructors/methods and the local signatures used here were checked.


## Findings and changes in iteration 053

- **Remote identity is explicit and immutable.** A part can now carry `document_id`, `document_dc_id`, `document_size` and `remote_account_id` (migration 0013). Send acknowledgements and trusted claim matches must resolve the document identity before persistence; an observation that differs from the stored identity makes the part `unknown` instead of rewriting it. Historical rows without identity stay `legacy_unknown`.
- **The child part map is authoritative.** `stream.load_parts` reads the `LibraryPart` child rows first and validates the JSON projection; missing required keys, duplicate `(channel, message)` pairs, gaps/overlaps, mismatched counts/totals or mismatched document identity are rejected. A file-level `tg_file_id` is only a single-part legacy fallback.
- **Verification snapshots the local source.** `SourceSnapshot` captures size/mtime/inode/device; `SourceHandle` opens with `O_NOFOLLOW`, validates `fstat`, reads with `pread`, and rechecks both path and descriptor after hashing. Same-path replacement is a local-source change, not evidence that the remote object vanished.
- **Verification evidence is atomic with a layout/version CAS.** The success check is committed in a transaction that re-reads file, library and parts and compares version, account, channel and layout digest. Failures only add a check row (with safe error category); they do not change upload status/attempts/next-attempt time.
- **Remote-only full verification requires a trusted hash.** `size` uses fresh metadata; `sample` needs a local source; `full` needs a local source or a trusted 64-hex `LibraryFile.sha256`, in which case the entire remote stream is hashed with `force=True` and compared (`trusted_hash_vs_remote`). Metadata-only checks never claim content equality.
- **Manifest send is a fixed durable intent.** `LibraryJob` stores exact payload bytes, SHA-256, size, creation time, UUID, caption, random id, generation and source hash before sending. Retries reuse them; changed source creates a new generation. `FloodError` is respected as `RetryLater`; timeout, lost response and duplicate random id become `unknown` and are reconciled without minting a new id. Payloads omit host paths.
- **MessageCache verifies the response id.** A cached/fresh `messages.getMessages` result must have `message.id == requested id` in addition to channel/document/size checks; a mismatched response is rejected rather than cached.

## Explicitly not verified in iteration 053

- No real Telegram test channel or live RPC was used; the 053 additions are source/mock-verified only. Real `UpdateMessageID`, `file_reference` expiry, DC migration, `RANDOM_ID_DUPLICATE` reconciliation and `channel_id=0` history remain PARTIAL.
- No real WebDAV/rclone/Jellyfin read was used for the new remote-identity paths; the benchmark is local synthetic.
- Telethon 1.45.0 local signatures were reused from the earlier audit; no exhaustive schema diff against layer 225 was performed.

## Next round

- Complete runtime/account/session, delete/history and channel-peer audits; add mock tests for `SLOWMODE_WAIT`, `FILE_MIGRATE_X`, and FloodWait deadline sharing across workers.
- Record actual layer from the installed Telethon schema and compare against official layer 225.
- If an authorized test channel is provided, run a small upload/download/reconcile drill and label it real-sample evidence; do not use production channels for fault injection.

## Findings and changes in iteration 054

- **Cleanup is not implied by send success.** `messages.sendMedia` acknowledgement only proves the remote bytes were sent. Source deletion now requires an independent successful verification receipt, the immutable file version/layout, trusted digest provenance, the exact manifest generation/source hash and a matching local source snapshot. Upload DONE and manifest sent remain necessary but never sufficient.
- **Manifest generations are immutable.** Each publish intent is stored in `library_manifest_generations` keyed by `(job_id, generation)`; payload, digest, UUID, random id and source hash cannot be changed in place. `unknown`, `pending` and `sending` intents are reconciled against the target channel before any resend; a full search page or ambiguous match stays unknown rather than posting a new random id.
- **Legacy part reads observe identity once.** For parts without a stored document id, the reader fetches the message once, validates the document identity/account/part map and locks that observation for the whole range read. The chunk/message cache is keyed by the observed identity; an empty identity is never a cache key and a missing identity fails the read.
- **Upload hash and upload bytes are cross-checked.** Hashing and range upload still use separate opens; after all parts are sent, the worker re-checks the source stat identity and re-hashes the file, failing the candidate on a change. A stable-fd upload path remains future work, so this is not claimed as a single atomic file descriptor.
- **Import claims are not trusted hashes.** A SHA-256 supplied by an imported manifest is recorded as `import_claim_unverified`; source-free full verification and cleanup require `original_local_bound` or `trusted_authenticated_backup`.
- **FloodWait during verification is surfaced.** `_verify_job`/`_verify_file` record a rate-limit failure, note the account flood window and return `RetryLater`; `_refresh_reference` no longer swallows `FloodError` as an expired reference.

## Explicitly not verified in iteration 054

- No real Telegram test channel or live upload/download/reconciliation drill was performed for the 054 paths. Cleanup gate, manifest generations, read identity and verification errors are source/mock-verified; production natural evidence is reported separately and any missing live sample is PARTIAL.
- The source identity check is a post-upload re-stat/re-hash, not a stable-fd upload. A malicious writer that changes and restores identical bytes within the window is not claimed to be detected.
- Real FloodWait deadlines, `SLOWMODE_WAIT`, `FILE_MIGRATE_X` and multi-worker account pacing were not exercised end-to-end.
- The 0014 migration was exercised on temporary SQLite databases; no production migration was performed in this iteration's test pass.


## Iteration 055 findings

- Versioned part maps change the cleanup evidence set: the gate now requires the exact manifest generation ledger receipt (peer, document, DC, size) and rejects an unproven or changed generation. `sendMedia` acknowledgement, `getMessages` identity and `getFile` range semantics remain doc/source/mock verified; no new live Telegram guarantee is claimed.
- Message/document identity is observed once for a read and locked for the whole read; empty document ids never become cache keys. The real WebDAV range test exercises the current version after a failed candidate.
- Remaining PARTIAL: exhaustive real-channel fault injection for message edits, account re-binding and DC changes; full cross-version recovery matrix; production proof that a failed candidate leaves a previously playing version readable.
