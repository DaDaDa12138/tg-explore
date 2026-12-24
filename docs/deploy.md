# 部署与运维

## 1. 前置要求

- 一台能访问 Telegram 的主机（境外 VPS 最稳；国内主机需要能连通 Telegram DC）
- Docker Engine 24+ 与 Docker Compose v2（`docker compose version` 能输出版本号）
- 1 vCPU / 512 MB 内存起步；如果用 `reupload` 模式镜像大文件，给 `/data` 留出足够磁盘
- 一个属于你自己的 `api_id` / `api_hash`：https://my.telegram.org/apps

## 2. 首次部署

```bash
git clone <this-repo> tg-copy && cd tg-copy
cp .env.example .env
```

编辑 `.env`，至少填这两项（**没有内置默认值，漏填会启动失败**）：

```ini
TELEGRAM_API_ID=<YOUR_TELEGRAM_API_ID>
TELEGRAM_API_HASH=<YOUR_TELEGRAM_API_HASH>
```

> 这两个值必须来自你自己在 https://my.telegram.org/apps 创建的应用。
> 程序会拒绝任何已知的公共 `api_id`，避免误用泄露凭据。

然后：

```bash
docker compose up -d --build
docker compose ps          # 等到 STATUS 显示 healthy
docker compose logs -f     # 观察启动日志
```

浏览器打开 `http://<主机IP>:8000`，创建管理员账号（密码 ≥ 8 位），
之后按 README 的六步完成配置。

> 首次启动会在数据卷里生成 `tgcopy.db` 与 `secret.key`。
> `secret.key` 用来加密 Telegram 会话，**丢了就要重新登录所有账号**。

## 3. 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `TELEGRAM_API_ID` | **无默认值（必填）** | 自己应用的 api_id；填成公开流传的示例值会拒绝启动 |
| `TELEGRAM_API_HASH` | **无默认值（必填）** | 自己应用的 api_hash；留空会拒绝启动 |
| `SECRET_KEY` | 空 | 留空则自动生成 `data/secret.key`；也可显式指定 |
| `COOKIE_SECURE` | `false` | 走 HTTPS 时设为 `true` |
| `DATA_DIR` | `./data`（镜像内 `/data`） | 数据库、密钥、临时文件 |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 容器内监听地址 |
| `DATABASE_URL` | 空（用 SQLite） | 可指向 Postgres，例如 `postgresql+asyncpg://...` |
| `CATCHUP_INTERVAL` | `60` | 差量补偿间隔（秒），最小 5 |
| `FOLDER_SYNC_INTERVAL` | `1800` | 重新读取分组成员的间隔（秒），最小 60；新加入分组的频道会被自动接管。一次刷新要把对话框列表翻几页，和 `DESTINATION_SYNC_INTERVAL` 一起构成补偿扫描之外的第二大请求来源 |
| `DESTINATION_SYNC_INTERVAL` | `600` | 重新发现「账号能发帖的频道」的间隔（秒），最小 60；在别的设备上新建的频道、刚拿到的管理员权限靠它进列表 |
| `DESTINATION_AUDIT_INTERVAL` | `3600` | 回读目标频道、和投递记录对账的间隔（秒），最小 300；每个目标一次请求，找出「记了已发送但消息不在」和「消息在但没记账」 |
| `CATCHUP_BATCH` | `500` | 单次补偿最多取多少条 |
| `CATCHUP_SOURCES_PER_ROUND` | `60` | 每轮补偿最多轮询多少个来源频道。一轮只取「到期」的频道，最久没问的先问，所以窗口小于到期集合也不会漏，只是分摊到多轮。设 `0` 表示每轮全部轮询 |
| `CATCHUP_HOT_WINDOW` | `3600` | 一个频道产出过待发行之后多久算「热」（秒）。热频道每轮都问，因为这时漏掉一个事件最值得一分钟内补上 |
| `CATCHUP_COLD_INTERVAL` | `900` | 「有人读但已经安静」的频道多久问一次（秒）。实测 51 个被规则读的频道里有 45 个大部分分钟都没有新消息 |
| `CATCHUP_IDLE_INTERVAL` | `3600` | 没有任何启用规则/订阅在读的频道多久轮询一次（秒）。设 `0` 表示每轮都问 |
| `CATCHUP_RATE` | `8` | 历史读取自己的节奏（req/s）。补偿曾经借下载侧的节奏器，与正在跑满带宽的传输抢预算；现在两者独立，历史吃到 FloodWait 也只停历史、不写账号冷却（传输不受影响）。投递路径的读（源消息、相册、讨论组、评论页）也走这个节奏器，补历史时不会变成一串突发请求 |
| `CATCHUP_UNREADABLE_RETRY` | `900` | 已被探针证实读不到历史的来源（`sources.unreadable`）多少秒后重试一次；它们每轮都占窗口位置却永远返回空 |
| `ALBUM_WINDOW` | `1.2` | 相册聚合静默窗口（秒） |
| `PER_DEST_RATE` | `0.5` | 单个目标频道每秒最多几条 |
| `PER_ACCOUNT_RATE` | `20/60` | 账号级限速（条/秒数） |
| `MAX_ATTEMPTS` | `8` | 单条消息最多连续失败多少次后判为永久失败。只数失败：重启把投递放回队列不算，评论帖每发出一批也会清零 |
| `WORKER_CONCURRENCY` | `3` | 普通账号同时进行的投递数上限（跨目标频道）；规则内部的普通消息仍然串行，评论帖按 `THREAD_CONCURRENCY` 并发。会员账号另有 `PREMIUM_WORKER_CONCURRENCY`，两者互不影响 |
| `SEND_TIMEOUT` | `1800` | 单条投递（含大文件下载+上传）的硬超时秒数；超时按可重试失败处理，避免卡死整个目标的队列 |
| `THREAD_STALL_TIMEOUT` | `1800` | 「连同评论区一起转发」的帖子在**毫无进展**多少秒后才取消。不是总时长：`done` 前进、或这条投递自己的 chunk 还在传，都算在动（别的规则在传不算），所以几小时的 4 GB 帖子也能发完；设 `0` 关闭看门狗 |
| `THREAD_DELAY_SECONDS` | `1200` | 「连同评论区一起转发」的帖子要等发帖后多少秒才开始投递。评论区图集通常在发帖后 2–9 分钟才出现，等 20 分钟能一次抓全；补历史的老帖子发布时间已过，立刻到期。设 `0` 回到「立刻转发」 |
| `AD_FILTER` | `1` | 拦截博彩镜像与引流广告（`backend/app/pipeline/spam.py`，4 分阈值）。被拦下的消息写一行「已跳过」的投递记录，界面上显示「拦截广告」；某条规则不想拦就设 `filter_json.block_ads=false`。设 `0` 全局关闭 |
| `THREAD_RECHECK_SECONDS` | `900` | 评论帖发完后再过多少秒补看一次，只补发这期间新出现的评论媒体（已发过的按 media id 去重）。设 `0` 关闭补看 |
| `THREAD_CONCURRENCY` | `3` | 普通账号的一条规则里同时进行几条评论帖。帖内永远按 id 升序，重试与补看只续发没发过的；普通消息仍等这些帖落地后才发。设 `1` 回到严格全局串行（一条大帖会堵住整条规则）。会员账号看 `PREMIUM_THREAD_CONCURRENCY` |
| `UPLOAD_STREAMS` | `8` | 大于 10 MB 的文件分片并发上传的流数；设 `1` 退回 Telethon 的单流上传 |
| `DOWNLOAD_STREAMS` | `8` | 单个文件最多几条并行下载流，每 16 MB 加一路 |
| `DOWNLOAD_GATE` | `4` | 整个账号同时进行的 `getFile` 请求上限。同一个 168 MB 视频实测 4 与 6 都在 3.4–4.5 MB/s 波动、无稳定差别，8 不会更快；速度既已封顶就取小值，请求越少越不容易吃到 `FLOOD_PREMIUM_WAIT` |
| `STREAM_TRANSFERS` | `true` | 大于 32 MB 的文件边下边传，墙钟时间约等于较慢的一侧 |
| `PREMIUM_UPLOAD_STREAMS` | `16` | 会员账号的并发上传流数。会员不受非会员那套限流，实测 16 路可跑 21.7 MB/s |
| `PREMIUM_DOWNLOAD_STREAMS` | `16` | 会员账号的单文件并行下载流数，实测 16 路 13–27 MB/s |
| `PREMIUM_DOWNLOAD_GATE` | `32` | 会员账号的 `getFile` 并发上限；11 个文件在飞时闸门 16 只够每个文件 1 条流（实测 5.9 MB/s），32 让每个文件 2 条流，稳定 15.7–17 MB/s |
| `DOWNLOAD_PIPELINE_DEPTH` | `2` | 每条下载流同时在飞的请求数。深度 1 时一条流要等上一片写完才发下一片（245 MB 文件实测 10.5 MB/s）；2 让下一片提前发出，同样 16 个请求在飞实测 12.5 MB/s（+19%），socket 数量不变。再加到 32 个在飞只到 12.9 MB/s |
| `PREMIUM_WORKER_CONCURRENCY` | `5` | 会员账号同时进行的投递数上限。并发是**按账号**的：Telegram 分别计量每个账号，抬高会员账号的并发不会给普通账号多派一次请求，反之亦然 |
| `PREMIUM_THREAD_CONCURRENCY` | `3` | 会员账号的一条规则里同时进行几条评论帖（普通账号仍是 `THREAD_CONCURRENCY`）。改这两个值只影响会员账号自己的队列。**默认与普通账号相同**：实测抬到 5 后每条帖各开 16 条下载流，80 个任务抢 16 个槽位，会员账号的下载速率反而从 27 次/秒塌到地板；流数分摊修好之后再抬才安全 |
| `RSS_ENABLED` | `true` | 是否开放 `/rss/<token>.xml` 订阅端点。设 `false` 时所有订阅地址返回 404，界面上仍能看到设置 |
| `RSS_DEFAULT_MAX_ITEMS` | `50` | 新订阅默认显示多少条。窗口只是默认视图，**不再删除旧条目**：滚出窗口的条目仍可用 `?limit=&before=` 回补 |
| `RSS_MAX_ITEMS_LIMIT` | `1000` | 单条订阅窗口的上限，界面里填更大的值会被夹到这里 |
| `RSS_MEDIA_MAX_BYTES` | `52428800`（50 MB） | 订阅里单个附件的全局上限（生效值取它与订阅自己的 `media_max_bytes` 的较小者）。图片在此范围内会落盘成永久对象，视频仍按需从 Telegram 流式读取 |
| `RSS_ITEM_RETENTION_DAYS` | `30` | 条目按消息发布时间保留多少天，`0` 永久。这是**真正**的删除条件（窗口只影响默认显示条数） |
| `RSS_THUMB_SIDE` | `480` | 小图（永久对象）的长边像素。本来就是小图的不放大、直接复用原字节 |
| `RSS_THUMB_QUALITY` | `82` | 小图 JPEG 质量。实测照片平均 113 KB，480px/82 约 30 KB |
| `RSS_KEEP_ORIGINALS` | `true` | 是否把原图也落到本机。订阅里的 `enclosure` / `media:content` 指原图，`media:thumbnail` 指小图；关掉就只存小图 |
| `RSS_ORIGINAL_DAYS` | `15` | 原图保留天数，过期由维护循环自动删除，`/media/` 之后 301 到永久的小图（旧链接不会失效） |
| `RSS_ORIGINAL_MAX_BYTES` | `8589934592`（8 GiB） | 原图总量预算，超了从最旧的删。15 天 × 约 30 MB/天实测约 0.45 GB，留足余量 |
| `RSS_ORIGINAL_MAX_BYTES_PER_FILE` | `4194304`（4 MB） | 单张原图落盘上限，超过只留小图（正文图片极少这么大，避免一张大图吃光预算） |
| `RSS_MEDIA_STORE_MAX_BYTES` | `17179869184`（16 GiB） | 整个对象仓库（原图 + 小图）的硬上限，超出时按最旧原图先删 |
| `RSS_FEED_LIMIT_MAX` | `500` | 订阅 `?limit=` 能开到的最大值，下游回补历史时用 |
| `RSS_PRUNE_INTERVAL` | `900` | 保留策略执行间隔（秒，下限 300）。bookkeeping 循环 6 小时一轮太慢，15 天保留要当天生效 |
| `RSS_MEDIA_CONCURRENCY` | `2` | 每个账号同时进行的订阅媒体下载数。它和转发共用账号的下载闸门，调高会和投递抢带宽 |
| `RSS_AUTO_SEED` | `true` | 订阅为空时是否自动从「本规则已投递的帖子 + 目标频道历史」补齐，让新订阅读者立刻看到内容 |
| `RSS_SEED_LIMIT` | `50` | 自动/手动补齐时最多补多少条（最终仍受订阅自己的 `max_items` 限制） |
| `PUBLIC_BASE_URL` | 空 | 订阅地址对外用的域名，例如 `https://tgfile.example.com`。反代在容器外时**必须显式设置**：uvicorn 默认只信任来自 127.0.0.1 的 `X-Forwarded-*`，不设会生成 `http://<容器 ID>:8000/rss/...` 这种阅读器打不开的地址 |
| `METRICS_TOKEN` | 空 | 配置后 `GET /metrics` 需要 `Authorization: Bearer <token>`；留空时该端点返回 404，完全不暴露 |
| `THUMB_RETENTION_DAYS` | `30` | 投递记录缩略图缓存（`{DATA_DIR}/thumbs`）保留天数，维护循环定期清理 |
| `MEDIA_KEEP_HOURS` | `24` | 失败投递留在 `{DATA_DIR}/media/<账号>` 的续传文件保留多久。文件在重试成功、被跳过或规则被删后就没人取了，维护循环按这个时长清掉；调大给「过几小时再重试」留余地，调小省盘 |
| `LIBRARY_IMPORT_ROOTS` | `/srv/media` | 媒体库可浏览的宿主目录，冒号分隔；容器里挂到同一路径，只读或读写按需 |
| `LIBRARY_PART_BYTES` | `0` | 单个 Telegram document 的分片字节数；`0` 自动（非 Premium 1900 MiB / Premium 3900 MiB），配置值也会被夹到账号上限 |
| `LIBRARY_VERIFY_MODE` | `sample` | 上传后校验：`size` / `sample`（首中尾各 1 MiB）/ `full`（逐分片 SHA-256） |
| `LIBRARY_CACHE_DIR` | 空 | 稀疏区间缓存目录；空则用 `{DATA_DIR}/cache/library` |
| `LIBRARY_CACHE_BYTES` | `6442450944`（6 GiB） | 缓存上限，LRU 淘汰到 90%；磁盘低于 `LIBRARY_CACHE_MIN_FREE_BYTES` 时先淘汰最旧分块，仍不足则旁路 |
| `LIBRARY_CACHE_MIN_FREE_BYTES` | `8589934592`（8 GiB） | 读缓存保留的最低可用空间；低于该值时 `ChunkCache` 主动删除最旧分块，给上传/刮削让路 |
| `LIBRARY_CACHE_CHUNK` | `4194304`（4 MiB） | WebDAV 读取与缓存块大小 |
| `LIBRARY_UPLOAD_CONCURRENCY` | `1` | 同时上传的文件数；单文件内部仍按账号 `upload_streams` 并发 |
| `LIBRARY_STREAM_CONCURRENCY` | `8` | 同时进行的 WebDAV 读流数；槽位在整个响应体期间占用，取 2 时两条长命读流就会让其余请求「头已发、体不来」 |
| `LIBRARY_SEND_INTERVAL` | `3` | 同一媒体库相邻分片的最小间隔（秒），给转发投递让路 |
| `LIBRARY_MAX_SCAN_FILES` | `20000` | 单次扫描的文件上限 |
| `LIBRARY_HASH_MAX_BYTES` | `0` | 超过该字节数跳过上传前 SHA-256；`0` 不限制 |
| `LIBRARY_DAV_USERNAME` | `dav` | WebDAV Basic 用户名；令牌在页面生成，只存 SHA-256 |
| `LIBRARY_WRITE_ENABLED` | `false` | WebDAV 写回总开关；开启后每个库还要单独开启 `writable`，并把宿主目录挂成 `:rw` |
| `LIBRARY_WATCH_ROOTS` | 空（回退 `LIBRARY_IMPORT_ROOTS`） | 自动上传源允许的宿主根目录，冒号分隔；例如 `/mnt/qb/download:/mnt/gx/complete:/srv/media` |
| `LIBRARY_WATCH_INTERVAL` | `20` | 自动上传源扫描间隔（秒） |
| `LIBRARY_WATCH_SETTLE` | `30` | 文件大小/mtime 连续稳定的默认等待秒数；每个源可覆盖 |
| `LIBRARY_WATCH_BATCH` | `50` | 每个源每轮最多入队文件数，避免一次建过多行 |
| `LIBRARY_WATCH_MIN_FREE_BYTES` | `12884901888`（12 GiB） | 入口源（如 `/mnt/qb/ready`）低于该值时暂停新文件入队；已上传文件的源清理仍继续 |
| `LIBRARY_WATCH_DRAIN_MIN_FREE_BYTES` | `1073741824`（1 GiB） | drain 源（finish/fail）专用的低水位；低于该值才暂停，优先把已刮削内容上传完 |
| `LIBRARY_DRAIN_ROOTS` | 空 | drain 源根目录，冒号分隔；通常为 `/mnt/gx/complete/finish:/mnt/gx/complete/fail`。这些源使用更低的入队水位 |
| `LIBRARY_WATCH_MAX_STAGED_BYTES` | `30064771072`（28 GiB） | download + ready + finish + fail 的暂存总量上限；超过后停止新增入队，等待上传释放空间 |
| `LIBRARY_IMPORT_MAX_MESSAGES` | `200000` | 从频道重建索引时最多扫描的消息数 |
| `LIBRARY_IMPORT_MAX_MANIFESTS` | `5000` | 重建索引时最多读取的 manifest 消息数 |
| `LIBRARY_IMPORT_MANIFEST_MAX_BYTES` | `8388608`（8 MiB） | 单个 manifest 的最大字节数 |
| `BACKUP_INTERVAL` | `86400` | 自动备份间隔（秒）。每份是 `{DATA_DIR}/backups/tgcopy-YYYYMMDD-HHMMSS.db`，走 SQLite 在线备份接口，不用停机；`0` 关闭 |
| `BACKUP_KEEP` | `14` | 保留最近几份自动备份，更旧的自动删除。只认本程序写出的文件名，手放进目录的其它文件不动 |
| `TRAFFIC_RETENTION_DAYS` | `400` | 流量小时桶（`traffic_buckets`）与宿主机样本（`host_samples`）保留天数；400 天够跨年同比，又不会让库无限长 |
| `TRAFFIC_TIMEZONE` | `Asia/Shanghai` | 计费周期按哪个时区切月。厂商的账单月通常按北京时间 0 点切，改这里会改变「本月」的起止 |
| `TRAFFIC_FLUSH_SECONDS` | `30` | 内存里的流量桶多久落一次盘。调小更实时但写库更频繁；进程重启最多丢这一段 |
| `DELIVERY_RETENTION_DAYS` | `180` | 投递记录保留天数，过期且已结束（已发送/已跳过/失败）的记录会被定期清理；设 `0` 永久保留 |
| `TELEGRAM_PROXY` | 空 | 兜底代理，形如 `socks5://<USER>:<PASSWORD>@host:1080`、`http://host:3128`、`mtproxy://host:443:secret`。**数据库里保存的代理优先**，此变量只在数据库没有配置时生效 |

宿主机端口用 compose 的 `PORT` 控制：`PORT=8080 docker compose up -d`。

### 走代理连 Telegram

主机直连不上 Telegram（国内主机常见）时，有两种配置方式：

1. **Web 界面（推荐）**：设置 → 网络代理 → 选类型、填地址端口，点「测试连接」看往返延迟，
   再「保存并应用」。保存前会先用新配置连一次 Telegram，连不上会保留原配置并提示错误，
   不会把账号踢下线。
2. **环境变量兜底**：`TELEGRAM_PROXY=socks5://<USER>:<PASSWORD>@10.0.0.2:1080`，重启容器生效。
   数据库里一旦保存过代理，以数据库为准。

支持 `socks5`（含用户名密码）、`http`、`mtproxy`（`mtproxy://host:port:secret`，secret 为
32 位十六进制）。MTProxy 走的是 Telegram 自己的混淆协议，只对 Telegram 流量有效。

## 4. 数据、备份与迁移

数据都在命名卷 `tgcopy-data`（容器内 `/data`）：

| 文件 | 说明 |
| --- | --- |
| `tgcopy.db` | 账号、分组、规则、队列、去重表 |
| `tgcopy.db-wal` / `-shm` | WAL 文件，备份时要一起 |
| `secret.key` | 会话加密密钥（若未设置 `SECRET_KEY`） |
| `media/{账号 ID}/` | 重传模式的临时下载文件；每个账号一个子目录，重启时只清自己那一个 |

**在线备份（推荐，两种方式）**：

最简单的是在界面「设置 → 系统与备份」点「下载备份」，等价于 `GET /api/system/backup`：
服务端用 SQLite 的在线备份 API 复制一份一致的快照，下载下来就是可直接打开的 `.db`。
注意它**不含** `secret.key`，迁移或恢复时要把 `secret.key` 一起带走，否则账号会话解不开。

命令行等价写法：

```bash
docker compose exec tg-copy python - <<'PY'
import sqlite3, pathlib, shutil
src = sqlite3.connect("/data/tgcopy.db")
dst = sqlite3.connect("/data/backup.db")
with dst:
    src.backup(dst)
dst.close(); src.close()
shutil.copy("/data/secret.key", "/data/backup.key")
print("done")
PY
docker compose cp tg-copy:/data/backup.db ./tgcopy-backup.db
docker compose cp tg-copy:/data/backup.key ./tgcopy-backup.key
```

**迁移到新主机**：

```bash
# 旧机
docker compose down
docker run --rm -v tgcopy-data:/data -v "$PWD":/out alpine \
  tar czf /out/tgcopy-data.tgz -C /data .
# 传到新机后
docker volume create tgcopy-data
docker run --rm -v tgcopy-data:/data -v "$PWD":/in alpine \
  tar xzf /in/tgcopy-data.tgz -C /data
# 拷贝 .env 后
docker compose up -d --build
```

只要 `tgcopy.db` 与 `secret.key` 一起搬过去，账号会话就能继续用，无需重新登录。

**迁移必须先停旧机、再起新机。** 同一个 Telegram 会话在两台机器上同时连，服务端会永久作废这个
auth key（`AuthKeyDuplicatedError`），账号只能重新登录。如果旧机是 `restart: unless-stopped`，
光 `docker compose stop` 不够——主机重启或 docker 重启都会把它拉起来，建议直接 `docker compose down`，
并把旧库里的 `session_enc` 清空（见 troubleshooting 同名条目）。

**同一个数据目录只能跑一个实例。** 进程启动时会对 `/data/.instance.lock` 加 `flock`，
第二个实例会直接退出并在日志里打印占锁进程：

```
CRITICAL 另一个实例正在使用 /data（pid=1）。同一个数据目录只能跑一个实例…
```

这是为了避免两份进程同时消费队列 → 同一条消息发两遍。确实要并行跑（例如迁移期间临时读旧库），
设 `ALLOW_MULTI_INSTANCE=1` 可以跳过加锁，但请确保它们不指向同一个 `tgcopy.db`。

**多账号不需要多实例。** 在同一个实例里登录多个 Telegram 账号即可，隔离由程序保证：
每个账号有自己的会话、限速、队列 worker 与 `media/{账号 ID}/` 临时目录，
投递记录与统计都按账号过滤。只有「同一个 Telegram 用户」不能重复登录（会 409 拒绝），
因为两条会话会让同一条消息发两遍。

Premium 账号在账号卡上会显示 `Premium` 徽标，单文件上限自动放宽到 4 GB；
程序每次心跳（约 10 分钟）重新读一次 `get_me()`，所以账号升级成 Premium 后**不需要重启**。

## 5. HTTPS（强烈建议）

会话 Cookie 里是管理员身份，公网裸 HTTP 不安全。用 Caddy 一行搞定自动证书：

```caddyfile
tg.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy 会自动处理 WebSocket 升级。用 Nginx 的话：

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;   # /ws/events 是长连接
}
```

启用 HTTPS 后记得把 `.env` 里的 `COOKIE_SECURE` 改成 `true` 并重启。

顺带的好处：控制台可以当 PWA 装到手机主屏或桌面（`manifest.webmanifest` + `sw.js`，只缓存外壳，不缓存接口）。
service worker 只在**安全上下文**注册，所以 `http://<IP>:8000` 上装不了，必须走域名 + HTTPS。

### 媒体库（服务器目录 → Telegram → WebDAV）

完整设计见 [library.md](library.md)。部署只需要三件事：

```bash
sudo mkdir -p /srv/media/{Movies,TV,Anime}
sudo chown -R 10001:10001 /srv/media
sudo chmod -R a+rX /srv/media
sudo mkdir -p /mnt/qb/download /mnt/gx/complete
sudo chown -R 10001:10001 /mnt/qb/download /mnt/gx/complete
sudo setfacl -R -m u:10001:rwx /mnt/qb/download /mnt/gx/complete
sudo setfacl -R -d -m u:10001:rwx /mnt/qb/download /mnt/gx/complete
```

如果 qBittorrent 容器以其他 UID 运行（常见 `1000` 或 `abc`），给该 UID 同样的 ACL；tg-copy
需要能读、能删除这些文件。

```yaml
services:
  tg-copy:
    environment:
      LIBRARY_IMPORT_ROOTS: /srv/media
      LIBRARY_WATCH_ROOTS: /mnt/qb/ready:/mnt/gx/complete:/srv/media
      LIBRARY_DRAIN_ROOTS: /mnt/gx/complete/finish:/mnt/gx/complete/fail
      LIBRARY_WATCH_INTERVAL: "20"
      LIBRARY_WATCH_SETTLE: "30"
      LIBRARY_WATCH_BATCH: "50"
      LIBRARY_WATCH_MIN_FREE_BYTES: "12884901888"
      LIBRARY_WATCH_DRAIN_MIN_FREE_BYTES: "1073741824"
      LIBRARY_WATCH_MAX_STAGED_BYTES: "30064771072"
      LIBRARY_CACHE_BYTES: "2147483648"
      LIBRARY_CACHE_MIN_FREE_BYTES: "8589934592"
      LIBRARY_IMPORT_MAX_MESSAGES: "200000"
      LIBRARY_IMPORT_MAX_MANIFESTS: "5000"
      LIBRARY_IMPORT_MANIFEST_MAX_BYTES: "8388608"
    volumes:
      - /srv/media:/srv/media:rw  # 只读部署可改回 :ro
      - /mnt/qb/ready:/mnt/qb/ready:rw
      - /mnt/gx/complete:/mnt/gx/complete:rw
```

`deploy/docker-compose.yml` 里所有 `LIBRARY_*` 可调项都写成 `${LIBRARY_X:-默认值}`，由 compose 从
`deploy/.env` 插值；只有 `LIBRARY_WRITE_ENABLED` 固定为 `false`（不允许写监听目录，属于安全策略，
改它需要同时改卷挂载和库的 writable 开关）。注意 docker 的 `environment` 优先级高于 `env_file`：
以前这里是字面量，`.env` 里改了也不生效；现在两者取值一致，改 `.env` 后 `docker compose up -d` 即生效。

然后在「媒体库」页面新建库、上传，在「接入」页生成**总挂载 token**。OpenList 直接加一个
**WebDAV 存储**：地址 `http://tg-copy:8000/dav/`（同 compose 网络）或
`https://tgfile.example.com/dav/`，用户名 `dav`，密码填总挂载 token，根 `/`，挂载路径 `/Telegram`。
Jellyfin 用 rclone 把 `/dav/` 挂到 `/mnt/tg-media`，媒体库路径选
`/media/<库名>/Movies` 这类子目录。库新增、删除、改名后，`/dav/` 根目录会立即反映，
不需要改 OpenList 存储。OpenList 存储的 `cache_expiration` 建议设为 `0`，否则新库要等
一个缓存周期才出现。需要 OpenList 写入时，把 `/srv/media` 挂成 `:rw` 并开启
`LIBRARY_WRITE_ENABLED` 与目标库的 `writable`；rclone 给 Jellyfin 时保持 `--read-only`。
**本地开发与远端生产必须使用不同的 Telegram 账号**，否则同一账号两处登录会互相使会话失效。

#### rclone 挂载（Jellyfin 侧）

`deploy/systemd/tgcopy-media.service` 使用 `Type=notify`：rclone 的 `mountlib` 在 `MountFn` 成功返回后调用
`sd_notify(READY=1)`，v1.59.2 与生产在用的 v1.60.1 都有这段代码（`cmd/mountlib/mount.go`），不需要为了
notify 升级到 1.66。它证明的是 FUSE 挂载已建立，不证明远端读得通，所以启动后仍先跑读探测再重启 Jellyfin：

```bash
sudo install -m 0755 scripts/ops/tgcopy-mount-probe.sh /usr/local/bin/tgcopy-mount-probe
sudo install -m 0644 deploy/systemd/tgcopy-media.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tgcopy-media
```

探测脚本要求挂载点是真的 mountpoint，并且能读出真实文件的第一个字节（首次启动空库允许没有文件）。
探测失败时 systemd 会跳过后面的 `docker restart jellyfin`，避免让 Jellyfin 去扫一个坏挂载；
`StartLimitBurst=5` / `StartLimitIntervalSec=300` 保证挂载持续失败时不会每 10 秒重启一次 Jellyfin。
`--vfs-cache-max-size 8G --vfs-cache-max-age 72h` 给 VFS 缓存封顶（rclone 默认不限制）。
只有比 v1.59.2 更老的 rclone 才没有这段 sd_notify；那时才需要把 `Type=notify` 换成 `Type=simple`。
生产实测 `rclone v1.60.1-DEV`，保持 `Type=notify` 即可。

### 订阅地址（RSS）

RSS 订阅地址由后端自己拼，域名来自 `PUBLIC_BASE_URL`；没设时退回请求头里的
`X-Forwarded-Proto` / `X-Forwarded-Host`。Caddy 会带这两个头，所以用 Caddy 时通常能直接
工作；用 Nginx 时务必按上面的写法加上 `X-Forwarded-Proto`，否则会生成 `http://` 开头的地址。

订阅里的附件是边读边发的（支持 `Range` 断点续传），Nginx 下建议给这个前缀关掉缓冲，
否则大视频会先被整段缓存再吐出去：

```nginx
location /rss/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

订阅是独立的：在「RSS 订阅」页面勾选若干关注的频道就能生成一个地址，不依赖转发规则；
一个地址可以覆盖多个频道，条目按发布时间混排。

订阅地址里的令牌就是凭据（拿到就能订阅），所以不要把地址贴到公开场合；泄漏时在
「RSS 订阅 → 选中订阅 → 换新地址」即可立刻吊销旧地址。

此时 compose 里可以把端口只绑在本机：`"127.0.0.1:8000:8000"`。

## 6. 升级

生产环境不要手工 `docker compose up` 或执行全局 `docker image prune -f`。升级必须走
`scripts/ops/deploy_app.py`：它持有 `backup_dir/.deploy.lock`、校验镜像与 Alembic revision、
拒绝运行中的库任务、先做在线 SQLite 备份并校验，再替换容器；失败时不会启动新容器。
部署后同一把锁内还会运行一次 `storage_maintenance.py --mode post-deploy --apply`，
写入存储状态与审计记录。

```bash
git pull
python3 scripts/ops/deploy_app.py \
  --compose /opt/tg-copy/docker-compose.yml \
  --db /opt/tg-copy/data/tgcopy.db \
  --backup-dir /opt/tg-copy/state/backups \
  --state-dir /opt/tg-copy/state \
  --image tg-copy:candidate-<SHORT12> \
  --expected-revision 0019 --yes
```

本地开发仍可 `docker compose up -d --build`，但不得对共享镜像缓存执行全局 prune；镜像/备份
生命周期由第 7 节的存储维护定时器负责。数据库 schema 由 Alembic 在启动时自动迁移（`Database.migrate()`）：空库直接建到 head；
没有 `alembic_version` 的老库先做一次性 adoption（补列/索引、重建 `rss_feeds`、回填来源）再
`stamp 0001`；已有版本号的库只 `upgrade head`。**升级前请先做一次上面的备份**——迁移会改表结构，
备份是唯一的退路。

查看当前版本或手动升级（通常不需要，`up -d` 已经跑过）：

```bash
docker exec tg-copy alembic -c backend/alembic.ini current
docker exec tg-copy alembic -c backend/alembic.ini upgrade head
```

镜像里已设 `DATA_DIR=/data`，CLI 与应用读同一个库。**不要在生产库上执行 `downgrade base`**：
初始 revision 的 downgrade 会删掉全部表；回滚镜像即可，旧代码会忽略新增的列/表。

### 6.1 版本映射与回滚

一次部署至少记录四样东西，出问题时才能判断「回滚代码」够不够：

```bash
git rev-parse HEAD                                   # 源码 commit
docker inspect -f '{{.Config.Image}} {{.Image}}' tg-copy   # 镜像 tag + digest
docker exec tg-copy alembic -c backend/alembic.ini current  # 数据库 revision
docker exec tg-copy env | grep -E '^LIBRARY_|^TELEGRAM_' | sort  # 实际生效配置
```

把 commit、镜像 digest、DB revision 和上面那组环境变量一起写进变更记录（`docker compose config`
输出的是插值后的结果，也可以直接存档）。

回滚顺序：

1. `docker compose stop tg-copy`，保留 `/data` 卷不删；
2. 用上一个 commit 重新 `build` 并以**原镜像 tag** `up -d`（不要复用被覆盖的 latest）；
3. 数据库只做向前兼容：旧代码会忽略新列/新表，所以**回滚代码时不要 `alembic downgrade`**；
4. 只有当迁移本身写坏了数据（例如回填逻辑错误）时，才从升级前的备份恢复 `tgcopy.db` +
   `secret.key`，再启动旧镜像；`secret.key` 丢失会让所有 Telegram 会话失效。

`alembic downgrade` 不等于安全回滚：初始 revision 的 downgrade 会删全表，中间 revision 的
downgrade 也可能丢列数据。仓库里没有 GitHub Release 时，版本号以 commit + 镜像 digest 为准，
不要用浮动 tag 当作「已知版本」。

## 7. 日常运维

```bash
docker compose ps                      # 健康状态
docker compose logs -f --tail=200      # 日志
curl -s localhost:8000/healthz | jq    # 健康检查
docker stats tg-copy                   # 资源占用
```

### 存储与保留策略

镜像、备份集合、暂存文件和状态快照由 `scripts/ops/storage_maintenance.py` 统一治理，默认
dry-run；低峰定时器 `tgcopy-storage-maintenance.timer`（每天 04:30，Persistent）执行
`--mode daily --apply`。它保留当前健康镜像 + 1 个已验证回滚镜像、最近 3 组已验证完整
部署备份（且至少 2 组可恢复），不执行全局 prune，不删除无 manifest 的旧备份。管理员可在
设置页「存储与保留策略」看到只读状态；应用本身没有 Docker socket 或删除按钮。

iteration-069 起（`storage-policy-069`），可恢复集合必须通过材料验证：数据库完整性 + 密钥副本
（与库内加密列 Fernet HMAC 配对）+ 固定到来源镜像的 compose 副本 + 来源/回滚镜像在本机可用；
旧版清单或无法验证的集合只算 `db_verified`。部署账本、镜像身份或扫描不完整时删除计划
fail-closed（只报告不删除）。项目磁盘账本包含受保护旧数据（如旧 `/opt/tg-copy/backups`），
5 GiB 软预算超限不等于可回收，逐项确认用只读清单：
`python3 scripts/ops/storage_ledger.py --state-dir /opt/tg-copy/state --data-dir /opt/tg-copy/data --backup-dir /opt/tg-copy/state/backups --compose-dir /opt/tg-copy --inventory`。
库缓存治理通过 `.env` 的 `LIBRARY_CACHE_MODE=off|report_only|enforce` 分阶段启用（默认 off），
高/低水位 2 GiB / 1.6 GiB，状态写入 `data/runtime/library-cache-status.json`。

安装/切换定时器、完整策略阈值、状态文件格式与回滚步骤见 `scripts/ops/README.md` 的
“存储与保留策略维护（iteration-067）”。安装新 timer 并确认 next run 正常后，停用旧的
`tg-copy-image-cleanup.timer` 与 `tg-copy-cache-cleanup.timer`（旧脚本分别使用全局
`docker image prune -f` 和直接 `find -mtime +14 -delete`，不符合当前策略）。

日志默认按 10 MB × 3 轮转。应用日志同时保留最近 500 条在内存环形缓冲里，界面「诊断 → 运行日志」
可以按级别（全部 / 信息 / 警告 / 错误）筛选查看，重启后清空。

要查更早的记录不要用 `docker compose logs`：容器每次 `up -d` 都会重建，上一轮运行的日志随容器一起消失。
应用自己会把日志写到 `{DATA_DIR}/logs/tgcopy.log`（2 MB × 5 份轮转，容器重建后仍在）：

```bash
docker exec tg-copy tail -n 200 /data/logs/tgcopy.log     # 当前这份
docker exec tg-copy ls -lh /data/logs                     # 轮转出来的 .1 … .4
```

### 常见调参

- 频道刷屏很快、经常触发 `FLOOD_WAIT`：调小 `PER_ACCOUNT_RATE`（例如 `15/60`），
  或调大 `PER_DEST_RATE` 的间隔（`1` 表示每秒 1 条 → 改为 `2` 即每 2 秒一条）。
- 消息很多、积压严重：调大 `WORKER_CONCURRENCY`（同时投递的目标数），
  但要注意账号级限速才是真正的瓶颈。
- 相册偶尔被拆：把 `ALBUM_WINDOW` 调大到 `2.0`。

### 监控（Prometheus 抓取）

`GET /metrics` 输出 Prometheus 文本格式，全部数字来自本地 SQLite 与运行时状态，
一次抓取只查一次数据库、不发任何 Telegram 请求。`METRICS_TOKEN` 为空时这个端点**根本不存在**（404），
配置后必须带 `Authorization: Bearer <token>`（或 `?token=`），否则 403。

```bash
# 1. 生成一个 token（24 字节随机）
openssl rand -hex 24

# 2. 写进 /opt/tg-copy/.env，然后重建容器
echo 'METRICS_TOKEN=<粘贴上一步的输出>' >> /opt/tg-copy/.env
docker compose up -d

# 3. 验证：带 token 200，不带 token 403
curl -s -H "Authorization: Bearer <token>" localhost:8000/metrics | head
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/metrics
```

Prometheus 配置（容器里的 Prometheus 与本项目同在 `ttrss_public_access` 网络时用服务名）：

```yaml
# prometheus.yml
scrape_configs:
  - job_name: tgcopy
    scrape_interval: 30s
    authorization:
      credentials: "<token>"
    static_configs:
      - targets: ["tg-copy:8000"]     # 同一 docker 网络
      # 不同网络时用宿主机：["192.168.50.36:8000"]，并确保端口只对本机/内网开放
```

没有现成 Prometheus 时，加一个容器即可（复用本项目已加入的网络）：

```yaml
# docker-compose.yml 追加
  prometheus:
    image: prom/prometheus:latest
    restart: unless-stopped
    volumes:
      - ./prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - prometheus-data:/prometheus
    networks: [ttrss_public_access]
volumes:
  prometheus-data:
```

值得配告警的五个指标：

```yaml
# prometheus/rules/tgcopy.yml
groups:
  - name: tgcopy
    rules:
      - alert: TgCopyQueueStuck
        # 只算「到期却没跑」的行；退避或评论帖延迟中的行进 tgcopy_queue_waiting。
        expr: tgcopy_queue_oldest_seconds > 1800
        for: 10m
        annotations:
          summary: "最老的待投递消息已经晚了 {{ $value }} 秒"
      - alert: TgCopyAccountOffline
        expr: tgcopy_account_online == 0
        for: 5m
        annotations:
          summary: "账号 {{ $labels.account }} 掉线"
      - alert: TgCopyFloodWindow
        expr: tgcopy_account_flood_seconds > 300
        for: 5m
        annotations:
          summary: "账号 {{ $labels.account }} 被 Telegram 限流 {{ $value }} 秒"
      - alert: TgCopyFailures
        expr: increase(tgcopy_deliveries_24h{status="failed"}[1h]) > 3
        annotations:
          summary: "一小时内新增 {{ $value }} 条永久失败"
      - alert: TgCopyQuotaPace
        # 按本周期已跑出来的速度外推：> 1 表示重置之前就会把额度用完。
        # 周期前六小时没有预测值（指标为 0），不会误报。
        expr: tgcopy_traffic_forecast_ratio > 1
        for: 6h
        annotations:
          summary: "按当前速度，本周期会用掉配额的 {{ $value }} 倍"
```

队列类指标只算启用中的规则：手动停用的规则会把队列冻结在 `pending`（界面显示「已冻结」），
这些行不计入 `tgcopy_queue` 与 `tgcopy_queue_oldest_seconds`，否则 `TgCopyQueueStuck` 会一直响。
一条永远不会再启用的规则应该用 `POST /api/routes/{id}/queue/purge` 把冻结行删掉（见 troubleshooting）。
`tgcopy_queue_waiting` 是「存在但还没到期」的行数，配合年龄看：年龄 0 + waiting 大 = 只是等重试时间。

### 宿主机采集：流量与硬盘（可选）

流量统计页有两行数字**不能**由容器自己读：

- **网卡计数**：容器里的 `/proc/net/dev` 与 `/sys/class/net` 属于容器自己的网络命名空间，
  把宿主机的 `/proc/net/dev` 只读挂进来也只会看到 `lo` 和 `eth0`（几百字节），拿不到 `ens3` 的累计计数。
- **Docker 占用**：镜像、容器、卷与构建缓存需要 docker 命令，而容器没有挂 socket。

所以这两件事都交给宿主机的 cron，每 5 分钟推一次样本（文件系统容量与项目自身占用由应用自己算，
不依赖这个脚本）：

```bash
# 1. 把脚本放到宿主机（仓库里就有）
install -m 0755 scripts/host-traffic.sh /usr/local/bin/tgcopy-traffic.sh

# 2. 复用 METRICS_TOKEN 作为上报凭据（没配就先生成一个，见上一节）
printf '%s\n' '<METRICS_TOKEN>' > /etc/tgcopy-traffic.token
chmod 600 /etc/tgcopy-traffic.token

# 3. 每 5 分钟上报一次
printf '%s\n' '*/5 * * * * root /usr/local/bin/tgcopy-traffic.sh' > /etc/cron.d/tgcopy-traffic

# 4. 立刻手动跑一次，看有没有报错
/usr/local/bin/tgcopy-traffic.sh && echo pushed
```

脚本从 `/proc/net/route` 找默认路由的接口名（也可用 `TGCOPY_IFACE=ens3` 指定），读
`/sys/class/net/<iface>/statistics/{rx,tx}_bytes`；再用 `df -Pk` 取数据目录所在文件系统的
总量/已用/剩余（默认统计 `/`，可用 `TGCOPY_DISK_PATH=/data` 指定别的挂载点），用
`docker system df` 取镜像、容器、卷与构建缓存（这台机器没有 docker 时这一段自动省略），
一起 POST 到 `/api/traffic/host`：

```json
{
  "rx": 57404402443, "tx": 50896532446, "iface": "ens3", "boot_id": "da84fc7c-…",
  "disk": {
    "path": "/", "total": 152165949440, "used": 42714796032, "free": 101646970880,
    "docker": { "images": 20720000000, "images_reclaimable": 14820000000,
                "containers": 92990000, "volumes": 2396000, "cache": 1969000000 }
  }
}
```

应用只存「累计计数 + 相邻样本的差值」，所以重启容器、重启脚本都不会丢数；机器重启
（`boot_id` 变化）时把新计数当作新基线，不会把开机以来的全量算进当月。磁盘那一段是快照，
每次上报覆盖，只保留最近一条带 payload 的样本——升级脚本之前已经上报过的磁盘数字不会被抹掉。

第一条样本只作基线（差值为 0），所以装完之后要等第二个样本（默认 5 分钟）才会出现数字。
超过 30 分钟没有新样本，界面会标「采集滞后」——这时先看 `/etc/cron.d/tgcopy-traffic` 与
`grep tgcopy-traffic /var/log/syslog`。

**校准**：云厂商面板的数字通常比这里的载荷字节大 2–5%（TCP/IP 头、重传），
而且面板里还包含本机其他软件。拿到真实账单后，在流量统计页点「手动校准」，填厂商面板上的
本周期总量即可——校准存的是「偏移量」，只对当前周期有效，跨月自动失效。

## 8. 安全清单

- [ ] `.env` 里填的是自己应用的 `api_id` / `api_hash`（公共值会被拒绝启动）
- [ ] 已启用 HTTPS 且 `COOKIE_SECURE=true`
- [ ] 管理员密码足够强，且没有把 8000 端口直接暴露到公网
- [ ] 已开启控制台两步验证（设置 → 登录安全），恢复码离线保存
- [ ] 知道「同一个数据目录只能跑一个实例」，没有手工起第二份容器指向同一个卷
- [ ] 已备份 `tgcopy.db` + `secret.key`
- [ ] 配了 `METRICS_TOKEN` 的话，token 只给 Prometheus，不要把带 token 的 URL 发到群里
- [ ] 只给目标频道必要的发帖权限（不要给管理员）


## 候选镜像（不提交、不发布）

```bash
SHA=$(git rev-parse HEAD)
DIRTY=$(sha256sum <(git diff) | cut -c1-16)
docker build -t tg-copy:candidate-$(date +%Y%m%d)-${SHA:0:12}-${DIRTY} \
  --build-arg GIT_SHA="$SHA" --build-arg SOURCE_DIRTY="$DIRTY" \
  --build-arg BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)" .
```

镜像带 `org.opencontainers.image.revision` 与 `io.tgcopy.source-dirty`；`SOURCE_DIRTY` 必须覆盖未提交改动（含未跟踪文件摘要），只写 commit 不足以追溯。启动 smoke 需要 `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` 占位值，健康检查通过后再查 `alembic_version` 是否为 `0007`。
