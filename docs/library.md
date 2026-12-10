# 媒体库：服务器目录 → Telegram 频道 → WebDAV

媒体库把「服务器上的一个文件夹」变成「一个 Telegram 频道里的分片对象 + 本地 SQLite 索引」，
再通过 WebDAV 暴露给 OpenList（可读写）和 rclone/Jellyfin（只读）。Telegram 只存字节，目录树、文件大小、
分片映射和校验结果都在本地数据库里。

这条链路和 Teldrive 的核心分层一致——元数据索引、分片存储、区间缓存、协议层——但没有引入
第二套 Telegram 会话，也没有引入 PostgreSQL：上传使用的是本项目已经登录的账号，频道就是
目标频道，消费端只认 WebDAV。

```
本地/服务器目录
      │  scanner（只读）
      ▼
LibraryWorker ── 分片 ──► Telegram 频道（单段 MP4/MOV 可发视频消息，其余为 document）
      │                         │
      ├── library_files/parts  │  Sender.read_range
      ▼                         ▼
SQLite（索引）           ChunkCache（4 MiB 稀疏区间缓存）
      │                         │
      └────────────► /dav/ 与 /dav/{library_id}/...（WebDAV，默认只读，可按库写入）
                                │
                  ┌─────────────┴─────────────┐
                  ▼                           ▼
          rclone mount /mnt/tg-media     OpenList WebDAV Storage
                  │                           │
                  ▼                           ▼
              Jellyfin                     /Telegram
```

## 1. 关键概念

| 概念 | 含义 |
| --- | --- |
| `Library` | 一个账号 + 一个目标频道 + 一个校验策略。名称唯一。 |
| `LibraryFile` | 相对根目录的路径、大小、SHA-256、状态、分片列表。`UNIQUE(library_id, rel_path)`。 |
| `LibraryPart` | 一个 Telegram document 对应文件的一段字节：`idx`、`offset`、`length`、`message_id`。 |
| `LibraryJob` | 一次上传/重建索引/校验/清理任务；同一时间只跑一个。 |
| `library_traffic` | 按小时汇总媒体库上传与校验读取的字节；WebDAV 播放走账号级流量统计。 |

**频道是分片容器，不是目录。** 一个文件会被切成 N 个 document 顺序发到同一个频道；每个
document 的 caption 形如：

```
Movies/Interstellar.2014.2160p.mkv
part 3/5 · 1992294400 bytes
#tgcopy k=8f3c1a2b9d4e5f60 p=3/5 s=1992294400
```

`k` 是文件 SHA-256 的前 16 位，`p` 是分片序号，`s` 是该分片字节数。重启后如果某个分片处于
`uploading` 但没有记录 `message_id`，worker 会先用这行 caption 在频道里搜索认领，避免重复上传。

## 2. 分片大小与 Telegram 限制

Telegram 的实际上限按 **part 数** 控制，不是按字节数：

- `upload_max_fileparts_default = 4000`，`upload_max_fileparts_premium = 8000`；
- 单个 part 最大/推荐 512 KiB（`524288`）。

因此默认上限取：

- 非 Premium：`min(1900 MiB, max_upload_bytes - 64 MiB)` = 3800 parts；
- Premium：`min(3900 MiB, max_upload_bytes - 64 MiB)` = 7800 parts。

两个值都留了约 5% 的 part 余量。`LIBRARY_PART_BYTES` 可以覆盖，但代码仍会把它夹到上述
ceiling 和账号上限以内；小于 8 MiB 的配置会被 API 拒绝。错误码 `FILE_PARTS_INVALID`、
`FILE_PART_TOO_BIG`、`FILE_PART_SIZE_INVALID` 都表示越过了这条边界。

## 3. 目录与路径安全

`LIBRARY_IMPORT_ROOTS` 是冒号分隔的宿主目录列表，容器里挂到同一路径（只读部署用 `:ro`，写入用 `:rw`）。扫描规则：

- 不跟随符号链接；符号链接指向根目录之外会被 `resolve()` 拒绝；
- 跳过 `.` 开头的隐藏项和 `_tgcopy` 保留目录；
- 目录遍历只接受视频、音频、图片、字幕扩展名（见 `backend/app/library/scanner.py` 的 `MEDIA_EXT`）；
  显式选择的单个文件（WebDAV/OpenList PUT 或任务里直接指定路径）不按扩展名过滤，
  以 `media_kind=other` 入库，便于把文档、压缩包等也存进 Telegram；
- 跳过 0 字节文件；
- `..`、绝对路径、编码后的穿越、隐藏段都在 `clean_rel()` 被拒绝；
- 单次扫描最多 `LIBRARY_MAX_SCAN_FILES` 个文件。

## 4. 上传流程

1. 页面浏览根目录，多选文件或直接上传整个根目录，创建 `upload` 任务。
2. worker 扫描目录，按 500 行一个事务写入/更新 `library_files`。
3. 每个文件先算 SHA-256（4 MiB buffer，`asyncio.to_thread`，不阻塞事件循环）。
4. `choose_part_bytes()` 计算分片大小；`part_count = ceil(size / part_bytes)`。
5. 每个分片调用 `Sender.upload_library_range()`：
   - 小分片走 `client.upload_file(BytesIO)`；
   - 大分片走 `upload_range()` 的 `save_part` 并发路径，`os.pread` 从 `offset + i*512KiB`
     读取，不把整个文件读进内存；
   - 上传后 `send_library_document()` 发送。单段 MP4/M4V/MOV 用 `DocumentAttributeVideo`
     作为可播放视频发送（原始字节不变，不转码）；多段文件、图片和其他格式仍以
     `force_document=True` 发送，文件名保留原扩展名。视频元数据由纯 Python 的
     `hachoir` 从容器头读取；读取失败时自动退回 document，不影响校验。
     视频消息不生成缩略图（不引入 ffmpeg/转码），客户端可能先显示占位图，点击即可播放。
     已有 document 消息不会原地变成视频；该优化只影响之后上传的单段视频。
6. 分片之间按 `LIBRARY_SEND_INTERVAL` 让路给同账号的转发投递；上传并发由
   `LIBRARY_UPLOAD_CONCURRENCY` 控制（文件级），账号级仍受 `upload_streams` 限制。
7. 全部 part 发完后按 `verify_mode` 校验：
   - `size`：只比大小；
   - `sample`：首/中/尾各 1 MiB，比较本地与 Telegram 读回的 SHA-256；
   - `full`：逐 part 比较本地和远程 SHA-256。
8. 校验通过才把文件标为 `done`，WebDAV 才可见。失败标为 `failed`，**不删除本地文件**。
   WebDAV/OpenList PUT 产生的任务带 `ephemeral=true`，校验通过后会删除宿主源文件
   （以及变空的父目录）；索引和 Telegram 分片保留，后续读取直接从 Telegram。
   页面从服务器目录导入的任务不带该标记，源文件保留。
9. 任务结束写 `data/library/manifests/tgcopy-manifest-{library_id}-{job_id}.json`，并把同一份
   JSON 作为 document 发到频道，作为频道侧的自描述清单。

断点与重试：

- `pending`/`failed` 的文件重新入队；`done` 且 size/mtime 未变则跳过；
- `uploading` 的 part 先按 caption 认领，认领不到才重传；
- 失败退避 `min(30 * 2^attempts, 1800)` 秒；账号离线时任务 `next_run_at = now + 60s`；
- 暂停/取消在文件边界和分片边界检查，已发送的 part 不会回滚。

## 5. WebDAV

前缀有两层含义：

- **总挂载** `/dav/`：根目录列出所有 `enabled` 且 `dav_enabled` 的媒体库，每个库是一个子文件夹；
  库新增、删除、改名后，下一次 PROPFIND 就会反映，不需要在 OpenList 里增删存储。
- **单库地址** `/dav/{library_id}/` 或可读别名 `/dav/{库名}/`：只访问一个库。

默认只读；按库开启写入后支持：

- 读：`OPTIONS`、`PROPFIND`（Depth 0/1）、`GET`、`HEAD`；
- 写：`PUT`、`MKCOL`、`DELETE`、`MOVE`、`PROPPATCH`、`LOCK`/`UNLOCK`；
- `COPY` 返回 501（不做服务端复制，避免绕过上传队列）；只读库的写方法返回 403；
- Basic 认证：用户名 `LIBRARY_DAV_USERNAME`（默认 `dav`），密码是页面生成的 token；
  也接受 `Authorization: Bearer <token>`；
- **总挂载 token** 存在 `app_settings.library_dav_global`，可访问所有库；**单库 token** 只能访问该库；
  重新生成总挂载 token 后，必须同步更新 rclone 配置并重启挂载，否则旧 token 立即失效；
- token 只在生成时返回一次，数据库只存 `sha256(token)` 和前 6 位提示；
- `GET` 支持单区间 `bytes=start-end`、`bytes=start-`、`bytes=-suffix`；多区间返回 416；
- 返回 `206` + `Content-Range`、`Accept-Ranges: bytes`、ETag、Last-Modified；
- `If-None-Match` 命中返回 304；
- 文件内容通过 `LibraryStreamer` 按 4 MiB 块读取，块落到 `LIBRARY_CACHE_DIR` 的稀疏缓存；
  单飞 Future 合并并发请求，LRU 按 mtime 淘汰到 90%，磁盘低于 1 GiB 时旁路缓存。

只有 `done` / `verifying` 的文件出现在目录里；目录项由 `rel_path` 前缀和显式 `library_dirs` 共同推导，
`MKCOL` 创建的空目录也能在 PROPFIND 中看到。

### 5.1 写入语义

写入需要同时满足：`LIBRARY_WRITE_ENABLED=true`、库的 `writable=true`、库 `enabled` 且 `dav_enabled`。
宿主目录必须挂成 `:rw`。OpenList 建议直接用 WebDAV 存储写 `/dav/`，不经过 rclone VFS；
rclone 挂载留给 Jellyfin 时保持 `--read-only` 即可，两者互不影响。

- `PUT`：先写同目录临时文件，`os.replace` 原子替换宿主文件，再插入 `kind=upload` 任务；
  返回 `201` 和 `x-tgcopy-job`。大文件上传是异步的，PROPFIND 要等任务完成才看到文件。
  OpenList/WebDAV 任务在校验通过后删除宿主源文件；上传失败时源文件保留，便于重试。
  读取、Range、下载和校验都从 Telegram 分片进行，不依赖宿主文件。
- `MKCOL`：创建宿主目录并写 `library_dirs`；空目录也会出现在总挂载里。
- `DELETE`：先把删除意图写入 `library_cleanups`（库、账号、频道、消息 id），再按分片 `message_id` 删除 Telegram 消息，成功后才删 `library_parts` / `library_files` / 宿主文件；
  账号离线时返回 503，不会先删本地留下孤儿索引。
- `MOVE`：只允许同库内改名/移动；更新 `rel_path` 和宿主文件，不重写已发 Telegram 消息的 caption。
- 删除和移动都是不可逆的；`COPY` 不实现。
- 覆盖已有索引文件（PUT 到已存在路径、MOVE 到已存在目标）默认返回 409，并**不删除旧 Telegram 版本**。需要替换时先 `DELETE`（或换路径上传）；这是第三轮 AUD-018 的 fail-closed 策略，旧版本在新版本校验、索引切换完成前不会消失。
- Telegram `message_id` 只在单个 peer 内唯一。`library_parts.channel_id` 与消息 id 一起构成身份；同一数字 id 出现在另一个频道不会被当成共享引用。旧行在迁移 0010 中按所属库频道回填，仍为 0 的行视为未知 peer，删除时返回 409 并保留索引，绝不猜默认频道。
- 同一 `(channel_id, message_id)` 若被两行索引引用（历史迁移/手工修复），删除一行时不会删除该消息；引用保护在 `_purge_file` 内完成。

### 5.2 自动上传源

每个媒体库可以配置多个**外部监听源**，例如 qBittorrent 的 `/mnt/qb/download` 和刮削器的
`/mnt/gx/complete`。监听源不必位于库根目录下，但必须落在 `LIBRARY_WATCH_ROOTS` 允许的根目录内。

- 在「上传」页的「自动上传源」里选择根目录、可选子路径、库内目标前缀（如 `Movies`/`TV`）、
  文件范围（媒体与字幕 / 全部文件）和稳定等待时间。
- worker 每 `LIBRARY_WATCH_INTERVAL` 秒扫描；文件 size/mtime 连续稳定达到该源的
  `settle_seconds` 才入队，避免读取下载中的文件。
- 每个源有 `completion_mode`，决定「什么时候算生产者已经写完」：
  - `atomic`：生产者对**被索引的那一类文件**用原子 rename 落盘。Jellyfin 收藏同步的视频和侧车都走 `.part` + `fsync` + `os.replace`，所以它的 `atomic/all` 是安全的。Amane 的视频是 `move_mode=MOVE`，但图片、NFO、字幕是 `unlink` 后 `copyfile` 直写最终名，**不能**按 `atomic` 索引侧车；Amane 的 finish/Unraid 输出改用 `marker/all`，由任务完成事件写 bundle 声明。
  - `marker`：要求文件旁 `<name>.tgcopy-done`（或目录内 `.tgcopy-done`）存在，且 JSON 里的 `size` / `mtime_ns` 与扫描结果一致。qB 交接在 `os.replace` 成功后写单文件声明；Amane 的 `scripts/ops/amane_bundle_marker.py` 在 ORGANIZE 任务 DONE 后写目录级 bundle 声明，成员逐项绑定 size/mtime_ns。
  - `settle`：只按 `settle_seconds` 稳定等待，**仍必须**有匹配的 `.tgcopy-done` 完成声明；`LIBRARY_SOURCE_DELETE_REQUIRES_COMPLETION` 不再能关掉这条闸门，保留该配置只为兼容旧部署。
  `atomic` 依赖生产者的落盘语义，不是运行期证明；新增生产者前必须确认**它索引的每个文件类型**都原子落盘，而不是 `copyfile` 直写。只对视频安全的生产者用 `include_mode=video`，侧车文件留在源目录，不进入远端索引。
  Amane 的 `atomic/video` 是第七轮的临时隔离，不是长期形态；恢复侧车前必须同时具备任务 DONE 事件、bundle 声明和逐文件 size/mtime 绑定。bundle 声明格式为 `{"format":"tgcopy-bundle/1","producer":"amane","task_id":...,"task_started_at":...,"task_finished_at":...,"files":[{"path","size","mtime_ns"}]}`，由 `tgcopy-amane-marker.timer` 每分钟补写，已有声明默认不覆盖。任务关联只接受 `organized=1` 且 `failed/conflicted/skipped=0` 的干净结果；时间窗内候选不是恰好一个时跳过，不猜测归属。`--prune` 只接受配置库输出根之下的真实目录，拒绝符号链接、根目录本身和仍含其他文件的目录；删除前把声明改名为临时名，`rmdir` 失败会恢复声明。
- 跳过隐藏文件/目录、`_tgcopy`、`.qBittorrent`、符号链接、0 字节文件，以及
  `.part`、`.!qB`、`.tmp`、`.crdownload`、`.aria2`、`.downloading`、`.partial`、`.!ut` 等临时文件。
- 目标逻辑路径是 `target_prefix / 相对源路径`；`target_prefix` 的目录链会写入 `library_dirs`，
  即使目录里还没有文件，也会出现在 WebDAV 和 OpenList 中。同一个库同一时间只跑一个上传任务。
- 源文件只在**该任务 manifest 已发到频道之后**才删除：中途崩溃、manifest 发送失败或账号离线时源文件全部保留。
  `library_jobs.manifest_state` 记录 `none/pending/sent/failed`、`manifest_attempts` 记录尝试次数；API 额外给出
  `manifest_state_effective`：历史任务有 `manifest_message_id` 但列仍是 `none` 时显示 `legacy_recorded`，不把旧数据
  误报成未发送，也不伪造回填。上传任务的
  manifest 没发出去时任务不会报 `done`，而是按 30s/60s/…（上限 1800s）重新排队，最多 8 次后转 `failed`，
  error 里明确写 `local sources were kept`。已有 `manifest_message_id` 的任务重跑不会重复发 manifest。
  删源前会再查一次 size/mtime 和容器完整性（MP4/MOV 的 `ftyp`+`moov`），任何一个不符都保留源文件并写 `cleanup_error`。
- 清理结果会记成 `deleted` / `already_missing` / `changed` / `integrity` / `busy` / `unproven` / `failed` / `skipped`，只有前两种表示源文件真的没了；日志不再把「没删」写成「已删除」。
- 删除前还会扫描 tg-copy 容器内可见的 `/proc/*/fd`：同容器进程仍以写方式打开该路径时返回 `busy` 并保留源文件。**它看不到宿主机或其他容器（Amane、qBittorrent、Unraid mover）的 PID 命名空间**，所以外部生产者不能靠这个闸门证明写完；外部源必须用 `marker` 或 `atomic`。`LIBRARY_SOURCE_DELETE_REQUIRES_COMPLETION` 保留为兼容配置，不能关闭 `settle`/`marker` 的完成声明要求，也不会绕过 open-writer、size/mtime 复核或容器完整性检查。
- 每个库每轮最多入队 `LIBRARY_WATCH_BATCH` 个文件；剩余文件下一轮继续。
- 磁盘剩余低于 `LIBRARY_WATCH_MIN_FREE_BYTES`（默认 12 GiB）时暂停入口源新入队；`finish`/`fail` 这类 drain 源使用 `LIBRARY_WATCH_DRAIN_MIN_FREE_BYTES`（默认 1 GiB），优先把已刮削内容送出去。
- `download + ready + finish + fail` 的暂存总量超过 `LIBRARY_WATCH_MAX_STAGED_BYTES`（默认 28 GiB）时停止新增入队，并在源上显示错误。
- qBittorrent 不再直接把 `/mnt/qb/download` 交给刮削器：完成项先由 `qb_handoff.py` 原子移动到 `/mnt/qb/ready`，Amane 只监控 ready。这样避免刮削器读到 qB 的临时文件或半截复制。
- 同一个监听目录只能属于一个媒体库；路径冲突返回 `409`。
- 如果 qBittorrent 仍在做种，关闭该源的「上传校验成功后删除源文件」，否则会中断做种。

也可以直接在媒体库页面删除库：`DELETE /api/library/libraries/{id}?delete_channel=true` 会先检查频道是否仍被
Route 或其他媒体库引用；没有引用时调用 Telegram `DeleteChannelRequest` 删除频道，再删除 Destination 和库索引。
若只想删索引、保留频道，把参数设为 `false`。频道已不存在视为删除成功。

### 5.1 从已有频道恢复索引

换主机、数据库丢失，或先把媒体传进频道再建库时，不需要重新下载/上传媒体。页面提供两种入口：

- 新建媒体库时打开「已有频道，创建后导入」，填写频道数字 ID；系统先注册频道、创建空库，再自动提交导入任务。
- 已有空库在「访问」页点「从频道重建索引」，提交 `POST /api/library/libraries/{id}/import`，body `{"mode":"auto"}`。

导入任务只读频道，不下载媒体、不重写 manifest、不删除消息：

1. 优先读取频道里的 `tgcopy-library-manifest/1` manifest（caption 含 `tgcopy manifest`），取最新一份有效清单。
2. 没有可用 manifest 时，回退扫描带 `#tgcopy k=... p=... s=...` 的分片 caption，按路径和分片序号合并。
3. 校验每个分片的 `message_id`、document 大小、offset/length 连续性；缺失或大小不符的文件标记为 `failed`，不会生成不可播放的完整文件。
4. 重建 `LibraryDir`、`LibraryFile`、`LibraryPart`，WebDAV/OpenList 随即可以按 Range 读取。

导入是幂等的：已 `done` 且大小/SHA 一致的文件跳过；不同内容不覆盖；`failed`/`pending` 行可以重新导入修复。已知边界：

- 账号必须仍在频道内，且频道没有禁止读取历史；否则任务失败并显示 Telegram 错误。
- caption 里的路径最多保留 900 字符；超长路径只能依赖 manifest。
- manifest 只覆盖当时写入了 manifest 的任务；早期没有 manifest 的频道走 caption 回退。`mode=auto` 读到 manifest 后还会扫最近 `LIBRARY_IMPORT_COVERAGE_MESSAGES` 条 caption 做覆盖检查：频道里有分片、manifest 里没有的文件会计为导入错误（不会静默丢文件）；频道很大时可用 `LIBRARY_IMPORT_COVERAGE=false` 关掉这项检查。
- 分片消息缺失时无法恢复完整 SHA-256；文件会以 `failed` 出现，而不是伪装成可播放。
- 库的宿主根目录仍需存在（用于后续上传/浏览），但恢复索引本身不要求本地已有媒体文件。
- 已有 document 消息不会因为导入变成视频消息；消息类型只在发送时决定。

## 6. 部署

### 6.1 目录与权限

```bash
sudo mkdir -p /srv/media/{Movies,TV,Anime}
sudo chown -R 10001:10001 /srv/media
sudo chmod -R a+rX /srv/media
sudo mkdir -p /mnt/qb/download /mnt/gx/complete
sudo chown -R 10001:10001 /mnt/qb/download /mnt/gx/complete
sudo setfacl -R -m u:10001:rwx /mnt/qb/download /mnt/gx/complete
sudo setfacl -R -d -m u:10001:rwx /mnt/qb/download /mnt/gx/complete
```

容器内用户是 `10001`。只读模式用 `:ro`；要写回时改成 `:rw`，并确保宿主目录属主是 `10001`。
如果 qBittorrent 以其他 UID 运行，给该 UID 同样的 ACL；tg-copy 需要能读、能删除监听源里的文件。

### 6.2 compose

```yaml
services:
  tg-copy:
    environment:
      LIBRARY_IMPORT_ROOTS: /srv/media
      LIBRARY_WATCH_ROOTS: /mnt/gx/complete:/srv/media
      LIBRARY_DRAIN_ROOTS: /mnt/gx/complete/finish:/mnt/gx/complete/fail
      LIBRARY_WATCH_INTERVAL: "20"
      LIBRARY_WATCH_SETTLE: "30"
      LIBRARY_WATCH_BATCH: "50"
      LIBRARY_WATCH_MIN_FREE_BYTES: "12884901888"
      LIBRARY_WATCH_DRAIN_MIN_FREE_BYTES: "1073741824"
      LIBRARY_WATCH_MAX_STAGED_BYTES: "30064771072"
      LIBRARY_CACHE_BYTES: "2147483648"
      LIBRARY_CACHE_MIN_FREE_BYTES: "8589934592"
    volumes:
      - /srv/media:/srv/media:rw  # 只读部署可改回 :ro
      - /mnt/qb/download:/mnt/qb/download:rw
      - /mnt/gx/complete:/mnt/gx/complete:rw
      - ./data:/data
```

### 6.3 首次使用

1. 打开「媒体库」→「新建媒体库」。
2. 先在页面顶部切换到目标账号；新建媒体库固定使用当前账号，可以复用该账号下的目标频道，或勾选「新建私有频道」。媒体库创建后账号不可更改。
3. 选择分片大小（建议自动）和校验模式（建议 sample）。
4. 到「上传」页选择根目录、目录和文件，开始上传。
5. 到「接入」页生成「总挂载令牌」，按页面上的 rclone 命令创建配置；单库直连 token 仍可按需生成。

### 6.4 rclone

```bash
rclone config create tgcopy webdav \
  url http://127.0.0.1:8000/dav/ \
  vendor other user dav \
  pass "$(rclone obscure '<GLOBAL_TOKEN>')"

rclone mount tgcopy: /mnt/tg-media \
  --read-only --allow-other \
  --vfs-cache-mode writes \
  --dir-cache-time 1m \
  --vfs-read-chunk-size 8M \
  --vfs-read-ahead 64M
```

挂载根目录下会看到每个库一个文件夹（例如 `/mnt/tg-media/Media NAS 1/...`）。
`--dir-cache-time 1m` 让新增/删除的库在一分钟内出现或消失；想立刻刷新可以重启挂载。

`--vfs-cache-mode writes` 下只读文件仍然直接从 WebDAV 读，不会把整个文件缓存到本地；
`--vfs-cache-mode full` 会缓存读过的块，适合反复拖拽同一段视频，但会占磁盘。

生产环境建议交给 systemd，保证 tg-copy 先就绪再挂载、异常自动重启：

```ini
[Unit]
Description=tg-copy media library WebDAV mount
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStartPre=/usr/bin/curl -fsS http://127.0.0.1:8000/healthz
ExecStart=/usr/bin/rclone mount tgcopy: /mnt/tg-media \
  --config /root/.config/rclone/rclone.conf \
  --read-only --allow-other \
  --vfs-cache-mode writes \
  --dir-cache-time 1m \
  --vfs-read-chunk-size 8M \
  --vfs-read-ahead 64M \
  --log-level INFO
ExecStop=/bin/fusermount -u /mnt/tg-media
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Debian 13 的 `fuse3` 只提供 `fusermount3`，而 rclone 1.60 仍会查找 `fusermount`；
装完 `fuse3` 后补一个 `ln -sf /bin/fusermount3 /usr/bin/fusermount`，否则会报
`fusermount: executable file not found`。

### 6.5 OpenList

OpenList 直接添加 **一个 WebDAV 存储**，不需要给容器挂载 `/mnt/tg-media`：

| 字段 | 值 |
| --- | --- |
| 驱动 | `WebDav` |
| 地址 | `http://tg-copy:8000/dav/`（同 compose 网络）或 `https://tgfile.example.com/dav/` |
| 用户名 | `dav` |
| 密码 | 「接入」页生成的**总挂载 token** |
| 根文件夹 | `/` |
| 挂载路径 | `/Telegram` |
| 缓存过期 | `0`（禁用目录缓存，新建/删除库立即反映） |

所有媒体库会以 `/Telegram/<库名>/...` 的子文件夹出现；库增删改由 `/dav/` 根目录动态反映，
不需要为每个库新增/删除 OpenList 存储。写入时 OpenList 直接对 `/dav/` 发 PUT/DELETE/MOVE，
tg-copy 负责写宿主文件、入队上传和删除 Telegram 分片。

不要在 OpenList 里用 Local 存储指向 rclone 挂载来写入：rclone 的 VFS 写缓存会把重命名拆成
“新文件 PUT + 旧文件 DELETE”，在缓存刷新前可能留下两份宿主文件。读多写少可以用 Local，
需要读写一致性时用 WebDAV 存储。也不要用 OpenList 的原生 Teldrive 驱动——那会再建一条 Telegram 读取链路。

### 6.6 Jellyfin

```yaml
volumes:
  - /mnt/tg-media:/media:ro,rslave
```

媒体库指向 `/media/<库名>/Movies`、`/media/<库名>/TV`、`/media/<库名>/Anime`（按总挂载的子文件夹选择）。启动顺序必须是
`tg-copy → rclone mount → Jellyfin`；挂载不健康时不要让 Jellyfin 触发清理媒体库条目的维护任务。
内存紧张时（远端 3.9 GB 主机尤其明显）优先用 `.strm` 指向 WebDAV URL，而不是常驻 Jellyfin。

## 7. 运维

- 备份：`data/tgcopy.db` 是索引，`data/secret.key` 是会话密钥，二者必须一起备份；
  Telegram 频道里的分片不是备份，数据库丢了目录树就丢了。
- 重启：worker 启动后 5 秒开始认领；启动时会把遗留的 `scanning`/`running` 任务重新排队，
  已发出 message_id 的 part 直接跳过，`uploading` 但无 message_id 的 part 先按 caption 认领再重传。
- 删除：页面的「删除条目」只删索引，不删 Telegram 消息；删除整个媒体库会按页面开关同步删除 Telegram 频道；WebDAV `DELETE` 会先删 Telegram 分片再删索引/宿主文件。
- 缓存：`data/cache/library/` 可以随时清空，只会让下一次读取变慢。
- 流量：`library_traffic` 按小时记录上传与校验读取；WebDAV 播放仍由账号级 `traffic_buckets` 记账。
- 账号隔离：一个媒体库绑定一个 Telegram 账号，创建后不可更换。后续上传、校验、WebDAV 读取、
  删除分片和删除频道都通过 `library.account_id` 解析 runtime；`destination.account_id` 必须与
  创建时的账号一致。运行时若拿到别的账号的 runtime，会抛 `AccountMismatch`，任务失败而不是
  借用另一个账号继续。页面顶部切换账号后，媒体库列表、频道和统计只显示该账号的数据；
  新建媒体库固定绑定当前账号，统计条会显示绑定账号。
- 本地开发与远端生产必须使用不同的 Telegram 账号；同一个账号在两处登录会互相踢下线。

## 8. 已知限制

- 单进程 SQLite 写者；同一时间只跑一个库任务，文件级并发由配置控制。
- 上传是「先写本地索引、再发 Telegram」，不是事务性的；崩溃后靠 caption 认领和重试收敛。
- WebDAV 默认只读；写入需要全局开关 + 库开关。`COPY` 未实现；`MOVE` 不重写已发消息的 caption。
- `PUT` 是异步入队，写入后立刻 PROPFIND 可能还看不到文件；等任务 `done` 后出现。
- 分片顺序发送，单文件吞吐受账号级上传并发和 FloodWait 影响；不做跨账号分片。
- 消费端第一次 seek 需要读 Telegram；缓存命中后才是本地速度。
- 不支持 Telegram 的相册/多文档消息；每个 part 是独立 document。
- 从频道恢复索引依赖 manifest 或 `#tgcopy` caption；两者都没有的旧消息无法自动识别为媒体库文件。

## 9. 远端验证记录（2026-11-06）

在 `uhi`（23.94.49.88，3 核 3.9 GB）上完成：

| 项目 | 结果 |
| --- | --- |
| 单文件上传 | 5,495,879 B 样本，1 个 part，`message 2`，校验 `sample` 通过 |
| 多分片上传 | 20 MB 随机文件，`part_bytes=8 MiB`，3 个 part，边界 Range 206 |
| WebDAV | `HEAD` 200、`Accept-Ranges: bytes`；`Range: bytes=0-1023` 206，1024 B SHA-256 与源一致 |
| 整文件读取 | 20 MB 文件经 WebDAV 下载后 SHA-256 与源一致 |
| rclone | 1.60.1 + fuse3，systemd `tgcopy-media.service` 挂载 `/mnt/tg-media`，整文件 SHA-256 一致 |
| OpenList | 4.2.9，一个 WebDAV storage `/dav/` → `/Telegram`，列表/读取/Range/写入/改名/删除均正常 |
| 总挂载 | `/dav/` PROPFIND 返回所有库；临时库新增/删除后根目录立即变化；rclone 1m 目录缓存内反映到 OpenList |
| OpenList 多库 | `/Telegram` 下同时显示 `Media NAS 1`、`tgcopy-verify`、`tgcopy-verify-multipart` |
| 重启恢复 | 上传中 `docker restart`，启动日志 `requeued 1 interrupted job(s)`，任务继续并完成 |
| 流量 | `library_traffic` 按小时累加上传与校验读取，SQLite upsert 无唯一约束冲突 |
| 大文件 2.75 GB | account 1 自动 1900 MiB → 2 parts，约 1.5–1.7 MiB/s；account 2 自动 3900 MiB → 1 part，约 23 MiB/s |
| 大文件 4 GiB | account 2 → 2 parts（3.8 GB + 196 MB），`full` 校验通过；WebDAV ETag 与整文件 SHA-256 前缀一致 |
| 大文件 6 GiB | account 2 → 2 parts（3.8 GB + 2.19 GB），`full` 校验通过；首尾 Range 206 且 SHA-256 一致 |
| Jellyfin | 12.4.0 临时容器扫描 `/media/Movies`，`/Videos/<id>/stream?static=true` 的 Range 返回 206 |

Jellyfin 未在该 3.9 GB 主机常驻部署；验证后已删除临时容器与配置。`/mnt/tg-media` 已可作为
只读媒体目录直接挂载给 Jellyfin，内存不足时优先使用 `.strm` 指向 WebDAV。

大文件 `full` 校验按 part 读取并逐段 SHA-256；单 part 超时时间按「1 MiB/s 下限 + 60 秒」
缩放，避免 3.8 GB part 在固定 180 秒超时下被误判。
