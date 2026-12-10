# 媒体链路容量保护

这些脚本运行在 Docker 宿主机上，和 tg-copy 容器分开，避免容器自身被磁盘写满后失去控制面。

## 部署布局

```text
/opt/media-capacity/media_capacity_guard.py
/opt/media-capacity/capacity.env
/opt/qbittorrent/qb_handoff.py
/opt/qbittorrent/qb_dead_reaper.py
/opt/qbittorrent/handoff_state.json
/etc/systemd/system/media-capacity-guard.service
/etc/systemd/system/qbittorrent-handoff.service
/etc/systemd/system/qbittorrent-dead-reaper.service
/etc/systemd/system/qbittorrent-dead-reaper.timer
```

`qbittorrent-stop-finished.service` 继续负责停止已完成种子；`media-capacity-guard` 负责在低水位暂停
qBittorrent 的种子/Amane，并在高水位恢复；`qbittorrent-handoff` 负责把 qB 完成项原子移入单槽位，并清理 qB 在 download 根目录留下的孤儿 `.<hash>.parts` 占位文件
`/mnt/qb/ready`。Amane 的媒体库路径应指向 ready，而不是 download。

## 配置

`capacity.env` 的阈值均为字节（下列为 2026-12-07 宿主机实际值）：

- `CAPACITY_PAUSE_BYTES=10737418240`（10 GiB）：通过 qB WebAPI 停止下载队列（含 `queuedDL`/`metaDL`）；不暂停 qB 容器。
- `CAPACITY_RESUME_BYTES=15032385536`（15 GiB）：仅在 `status.json` 与启动日志里报告；准入判定自 2026-12-09 起改为**按剩余量逐个种子比较**（`plan_admission`：`amount_left <= free - CAPACITY_RESERVE_BYTES` 才放行，按 `amount_left` 升序补满 `CAPACITY_ACTIVE_SLOTS` 个槽），这条线不再参与停止/恢复决策。
- `CAPACITY_CRITICAL_BYTES=6442450944`（6 GiB）：清空一次性读缓存，并暂停 Amane；partial-recovery 也从这条线起算。
- `CAPACITY_RESERVE_BYTES=10737418240`（10 GiB）：为 staging/上传保留的空间。
- `CAPACITY_MAX_STAGED_BYTES=27917287424`（26 GiB）：download + ready + finish + fail 的**实际占用块**软闸；qB 未完成种子是稀疏文件，不能按 `st_size` 计算。该上限只限制 qB 新增下载，**不参与恢复判定**，否则会形成“qB 暂停 → 完成项无法移出 → staged 永不下降”的死锁。
- `CAPACITY_RESUME_HEADROOM_BYTES=4294967296`（4 GiB）：只用于**单种子超限准入**（10–20 GiB 那类）解除封禁时要求的垫余；全局停止/恢复不再加余量，否则暂停后欠量不缩、余量门槛可能永远够不到，qB 会被饿住。
- `CAPACITY_GATE_ABOVE_BYTES=10737418240`（10 GiB）：单种子**准入**闸口（10–20 GiB 的大种靠它放行，2026-12-08 起从 `CAPACITY_MAX_SINGLE_BYTES` 拆出），不是永久封禁。超过该值的种子按剩余量判定：`free - CAPACITY_RESERVE_BYTES - amount_left` 是“垫余”，下载过程中 `free` 与 `amount_left` 同速下降，垫余恒定，所以一次判定就覆盖整段下载。垫余 ≥ `CAPACITY_RESUME_HEADROOM_BYTES`（4 GiB）才解除封禁并 start，已放行的只要垫余 ≥ 0 就继续，垫余为负则停止并写入 `blocked_hashes`（带时间戳，7 天 TTL）。抬升要 4 GiB 余量、回落只要 0，避免在边界上每周期 start/stop 抖动。封禁也不是 qB 里的持久状态：只要别的脚本（恢复脚本、`resume_qb`、qB 重启）把它重新 start，它就会回到队列，所以每个周期都按真实状态复核，非 `stoppedDL/pausedDL` 就再停一次（2026-12-08 恢复 354 个种子时，55 个超限种就是靠外部 start 绕过了上限）。`blocked_hashes` 里已经从 qB 消失的 hash 会在下一周期被清掉，否则同一 hash 重新加种会被误封到 TTL 到期。加种入口不在宿主机上（浏览器/WebUI 直接调 qB API，`torrents/add` 只出现在 ttrss 的访问日志里），没有前置拒绝的钩子，这里只能做准入控制。
- `CAPACITY_OVERSIZE_TTL_SECONDS=21600`（6 小时）：被闸口挡住、连续 6 小时都够不到放行线的种子会被**删除（含文件）**，而不是在队列里躺到 7 天封禁到期。判据只在"这一轮仍然放不下"时成立——如果磁盘腾出空间、垫余已经 ≥ 4 GiB，走的是放行分支而不是删除。0 关闭。2026-12-09 实测：16 个 12.4–19.8 GiB 的大种合计剩余 156 GiB、放行线 26.4–33.5 GiB，free 只有 25 GiB，全部被删（丢掉的分片合计 93 MiB，均 <0.5%），删除后 qB 从 54 种降到 38 种，队列里不再有永远不会动的条目。
- `CAPACITY_MAX_SINGLE_BYTES=21474836480`（20 GiB）：单种子**硬上限**。超过它的种子不论磁盘多空都不启动——停掉、写 `blocked_hashes`、告警键 `oversize-hard:<hash16>`，一个种子不能吃掉整块盘。它与上面那条闸口分工明确：闸口决定“什么时候可以下”，上限决定“多大就不下”。
- `CAPACITY_BLOCK_TTL_SECONDS=604800`（7 天）：超限封禁的过期时间。旧版 `blocked_hashes` 是无时间戳的永久黑名单（2026-12-06 残留 24 条），现在每个 hash 带封禁时间，到期自动放行；读到的旧列表会以当次时间为起点重新计时。
- `CAPACITY_EMERGENCY_BYTES=4294967296`（4 GiB）：紧急线，低于此值连 qB 容器一起停。
- `CAPACITY_EMERGENCY_RESUME_BYTES=12884901888`（12 GiB）：管线服务的完整恢复线。
- `CAPACITY_ALERTS_PATH=/opt/media-capacity/alerts.json`：告警去重时间戳的独立文件（不再写进 `state.json`，避免 `run_once` 用开头快照覆盖导致连发）。

qBittorrent 需要：

```ini
Session\DefaultSavePath=/downloads/
Session\TempPathEnabled=false
Session\StartPaused=false
Session\MaxActiveDownloads=1
Session\MaxActiveTorrents=3
Session\QueueingSystemEnabled=true
Session\Preallocation=false
```

`MaxActiveTorrents` 必须明显大于待处理队列长度。qB 默认只允许 5 个 active torrent；队列超过该值时，
qB 会把多出来的种子置为 stopped/queued，guard 不会把这些“非策略停止”的种子加入恢复队列。
`MaxActiveDownloads=1` 负责下载槽位（宿主机 2026-12-08 起固定为 1：单槽下载，磁盘占用可预测，避免多槽同时写缓存把 64 GiB 的盘打满），`MaxActiveTorrents=3` 留出元数据抓取与做种的空间（宿主机实测值；
不要设成 50，磁盘只有 64 GiB，同时开太多种子会让准入判定长期处于暂停侧）。
guard 不再按 active 数量停止种子；并发只由 qB 控制，避免 guard 和 qB 队列互相 stop/resume 形成抖动。高水位时 guard 一次启动所有自己停止的 hash，qB 按 `MaxActiveDownloads=1` 自行排队；guard 侧的准入预留量由 `CAPACITY_ACTIVE_SLOTS` 与之对齐（默认 1），只把最大的一个 `amount_left` 计入需求。

准入判定的欠量 `need` 会把 guard 自己停掉的 hash（`paused_hashes`）一并计入，这是硬约束：只算 active 时，一次暂停会让欠量归零，下一周期立刻满足恢复条件，再下一周期又因欠量回来而暂停——2026-12-09 07:46–08:03 就是这样把 39 个种子每 16–32 秒 stop/start 一次，17 分钟里下载吞吐为零。恢复条件因此也不再额外加 4 GiB 余量：`free - CAPACITY_RESERVE_BYTES >= need` 与暂停条件互补，不会在边界上来回翻。

## 安装

```bash
sudo install -d -m 755 /opt/media-capacity /run/media-capacity /mnt/qb/ready
sudo install -m 755 scripts/ops/media_capacity_guard.py /opt/media-capacity/
sudo install -m 755 scripts/ops/qb_handoff.py /opt/qbittorrent/
sudo install -m 644 scripts/ops/systemd/*.service /etc/systemd/system/
sudo install -m 600 scripts/ops/capacity.env.example /opt/media-capacity/capacity.env
sudo systemctl daemon-reload
sudo systemctl enable --now media-capacity-guard qbittorrent-handoff
```

`/mnt/qb/ready` 必须和 `/mnt/qb/download`、`/mnt/gx/complete` 在同一文件系统，脚本才能用
`os.replace()` 做原子 handoff。Amane 的 `AMANE_SAFE_DIRS` 要包含 `/mnt/qb/ready`，媒体库路径改为
`/mnt/qb/ready`；`amane-fail-mover` 的 `AMANE_QB_ROOT` 也改为 `/mnt/qb/ready`。

## RSS 缩略图对象修复

`rss_media_repair.py` 处理“数据库有行、磁盘没有对象”的缩略图：只从同一 feed/item/slot 仍存在的
原始对象重新生成小图，按新 sha1 落盘并只改这一行；原始对象也丢了的行只报告，不放大、不伪造。
默认 dry-run，`--apply` 才写；`--checkpoint` 可断点续跑，重复执行会把已修复行计为 present。

```bash
# 先看会修多少（不写任何文件）
python3 scripts/ops/rss_media_repair.py --db /opt/tg-copy/data/tgcopy.db \
  --objects /opt/tg-copy/data/rss/objects --limit 500

# 确认后执行；磁盘低于 1 GiB 自动停
python3 scripts/ops/rss_media_repair.py --db /opt/tg-copy/data/tgcopy.db \
  --objects /opt/tg-copy/data/rss/objects --apply --checkpoint /tmp/rss-repair.json
```

## 状态与告警

- `/run/media-capacity/status.json`：最近一次可用空间、实际暂存字节（`staged`）、逻辑大小（`staged_logical`）、`staged_over`、`emergency`、qB/Amane 状态，以及 `qb.need`/`qb.room`/`qb.headroom`（准入判定的三个输入）。
- `/opt/media-capacity/state.json`：guard 停止的 hash、Amane 暂停标记、`blocked_hashes`（hash → 封禁时间戳）。
- `/opt/media-capacity/alerts.json`：告警去重时间戳（独立文件）。此前它存在 `state.json` 里，而 `run_once` 结尾会用开头读到的快照整份覆盖，导致 2026-12-06 实测连发 4 条 “capacity recovered”；迁移后不再写 state。
- `/opt/media-capacity/alerts.log`：持续告警记录；同时写 systemd journal（`logger -t media-capacity-guard`）。
- `qb_handoff.py` 只移动 qB 状态为 `stoppedUP`/`pausedUP`、有 priority!=0 的媒体文件、实际大小与选中文件大小相差不超过 1 MiB、且 ready 槽位为空的完成项；移动后 qB 记录以 `deleteFiles=false` 删除。
- handoff 只检查 `CAPACITY_RESERVE_BYTES` 的可用空间，不按 `staged` 阻塞；`staged` 是入口限流，不是出站限流。
- ready 中最大单文件小于 `QB_HANDOFF_READY_MIN_BYTES`（默认 50 MiB，与 Amane `min_file_size` 对齐）且超过 `QB_HANDOFF_READY_STALE_SECONDS` 的旧条目，会原子移动到 `QB_READY_STALE_ROOT`，避免 20 MB 假 `.mp4` 这类广告占位永久占用单槽位。`QB_HANDOFF_MIN_MEDIA_BYTES` 仍只用于 qB 完成项的媒体大小下限。
- handoff 在移动前对选中且大于 `QB_HANDOFF_MIN_MEDIA_BYTES` 的视频文件执行 `ffprobe`；没有视频流、容器损坏或探测超时的条目会移动到 `QB_INVALID_ROOT`（默认 `/mnt/qb/invalid`），再以 `deleteFiles=false` 删除 qB 记录，避免坏文件进入 Amane 和 Telegram。`QB_HANDOFF_FFPROBE_TIMEOUT` 默认 60 秒；主机没有 `ffprobe` 时记录日志并放行，不阻塞正常下载。

## 容量准入（2026-12-09 重写）

`plan_admission(torrents, free, cold, blocked, staged_over=…, slots=…)` 取代了旧的 `download_need()` + `admission_paused()/admission_resumed()`：

- **运行中的种子**：只要 `amount_left <= free - CAPACITY_RESERVE_BYTES` 就保留，否则停掉（park）。
- **候选池**：**所有**停着的种子，不只是本 guard 停过的。qB 自己会为了提升别的种子把当前种子降成 `stoppedDL`，旧逻辑只从 `paused_hashes` 里挑，结果两边都不管、整条管线空转（2026-12-09 深夜实测）。唯一排除项是 reaper 的 `cold.json`（`CAPACITY_COLD_PATH`），否则 guard 每 16 秒就会把 reaper 刚轮转掉的种子重新启动，轮转永远无效。
- **排序**：按 `amount_left` 升序，先收尾最便宜的——把文件下完、上传、删源，才是真正把数据从盘上拿走。
- **`staged_over`**：只是软闸，超过 `CAPACITY_MAX_STAGED_BYTES` 时只准入 `amount_left <= CAPACITY_FINISH_BYTES`（默认 1 GiB）的种子，不再参与暂停/恢复判定。
- **暂停**：只有 `free < CAPACITY_PAUSE_BYTES` 才整体暂停（`pause_qb`），这是唯一的全局刹车。

`paused_hashes` 现在只是账本：每轮用 qB 实际存在的 hash 过滤一次，被删除的种子不会留在里面。

## 磁盘卫生（disk_hygiene.py，2026-12-10）

三棵会无限增长的目录，没人清就会在某个夜里把下载卡死：

| 目标 | 增长量 | 保留 |
| --- | --- | --- |
| `/opt/amane/data/logs/tasks` | 每天约 1400 个任务目录、约 400 MB；三周后 30k 目录 / 1.6 GiB，几乎全是 4 KiB 小文件 | 3 天 |
| `/opt/tg-copy/data/backups` | 每晚一份 tgcopy.db 快照，约 60 MB | 3 天，且至少留 3 份 |
| `/opt/amane/data/*.pre-migrate-*.bak` | 迁移前快照，没人再读 | 14 天，且至少留 1 份 |

`disk-hygiene.timer` 每天 04:20（±15 分钟抖动，`Persistent=true`）跑一次 `/opt/disk-hygiene/disk_hygiene.py`，输出一行 JSON 到 journal。第一次执行（2026-12-10）删掉 26,125 个任务目录、4 份旧备份、2 份迁移快照，释放 1.18 GB。

`HYGIENE_DRY_RUN=1 python3 /opt/disk-hygiene/disk_hygiene.py` 可以只看不删。

## 死种回收

`qb_dead_reaper.py` 不是按“种子存在了多久”删除，而是按**实际下载时间**判断：排队、等待元数据、被 guard 暂停的时间都不计入停滞时钟——`reset_stall_clock()` 在种子离开 `queuedDL`/`metaDL`/暂停态时把 `since` 重置为当前时刻。2026-12-08 复盘发现，旧逻辑会把“排队 4 小时后刚开始下载”的种子按 3 小时无进展直接删掉。

默认策略（与宿主机 `/opt/qbittorrent/reaper.env` 同步）：

- **整群无种**：`num_complete=0`（swarm 里没有任何人持有完整文件）且已过 `QB_REAPER_SEEDLESS_GRACE_SECONDS=1800` 宽限 → 删除，reason `swarm-seedless`。单槽下载时这是释放槽位的主要途径：等待一个不可能完成的种子没有意义。
- 未完成种子连续 `QB_REAPER_STALL_SECONDS=10800` 秒没有进展，且 `num_seeds=0` 或处于 `stalledDL`/`metaDL`/`forcedMetaDL`/`missingFiles`：删除。
- 有 seeds 但连续 `QB_REAPER_HARD_STALL_SECONDS=21600` 秒没有进展：删除。
- 进度达到 `QB_REAPER_KEEP_PROGRESS=0.995` 的任务不自动删除；但整群无种且超 `HARD_STALL` 时仍删，reason `near-complete-no-seeds`。
- **元数据黑洞**：只有 `metaDL`/`forcedMetaDL`（真正在取元数据）超过 `QB_REAPER_NO_METADATA_SECONDS=21600` 才删。`queuedDL` 的磁力链**不再按 2 小时删**：qB 只给已启动的种子取元数据，排队中拿不到元数据不代表死种（2026-12-08 抽 10 个被删的 queuedDL 磁力重新加种，7 个在 3 分钟内拿到元数据）。**没有元数据**的排队磁力链改用 `QB_REAPER_QUEUE_TTL_SECONDS=2592000`（30 天）兜底，reason `queue-ttl`（单槽 + 50 个积压时，72 小时只能轮到十来个，其余从未尝试就被删）；已经拿到元数据（`size>0`）的排队种子不设 TTL——它只是在等 qB 那一个下载槽位，恢复大批量积压时可能排队数天，reason `queued-for-slot`，等被提升为活动态后再按停滞规则判定。
- **近完成短重试**：`amount_left <= QB_REAPER_COLD_NEAR_LEFT=1073741824`（1 GiB）的 cold 条目按 `QB_REAPER_COLD_NEAR_RETRY_SECONDS=600`（10 分钟）重试，而不是 12 小时，且不消耗 `COLD_ATTEMPTS` 预算（最多 `QB_REAPER_COLD_NEAR_MAX_RETRIES=6` 次，之后回到常规 cold 计时；期间只要真有进展，预算清零）。2026-12-09 深夜：两个 98.5% / 78.9% 的种子躺在 cold 里各占 9.3 GB / 3.6 GB，磁盘只剩 14 GiB，guard 只从自己的 `paused_hashes` 里挑种子，永远轮不到它们。
- **无元数据且被暂停的磁力**：`stoppedDL`/`pausedDL` 且 `size<=0` 的种子超过 `QB_REAPER_NO_METADATA_PAUSED_SECONDS=43200`（12 小时）直接删除，reason `no-metadata-paused`。qB 只给**已启动**的种子取元数据，被 guard 停住的盲种永远拿不到元数据，也不可能自愈；年龄取 qB 的 `added_on`（`born_at()`），因为 reaper_state 被重置后 `first_seen` 会归零，12 小时的磁力会被当成刚加的。2026-12-09 实测清掉 10 个（qB 29 → 19 种）。
- **guard 暂停判定**：`guard_paused()` 只认 `status.json` 的 `actions` 含 `pause-qb` 或 qB 容器 `paused/exited/dead`。曾经把 `qb.paused_hashes > 0` 也当成暂停信号，而准入控制正常工作时这个数永远大于 0，reaper 因此**永久 frozen**（2026-12-09 23:28–00:03，六小时没有死种回收、cold 重试和轮转）。
- **前线停滞（frontier）**：整群丢了种子之后，剩下的 leecher 会停在同一个百分比上——没有任何 peer 比我们更完整，缺失的分片根本不在 swarm 里，速度归零且永远不会恢复。当没有连接种子、且所有 peer 的进度都不超过我们 `QB_REAPER_FRONTIER_MARGIN=0.01`（1%）时开始计时，超过 `QB_REAPER_FRONTIER_SECONDS=900`（15 分钟）就 cold 停放（文件保留、12 小时后重试），reason `frontier-stalled`。旧逻辑要等 3 小时无进展才释放槽位，2026-12-08 的 STARS-952 就卡在 73.55%（peer 最高 74.06%，0 种子）白占唯一槽位。数据来自 `GET /api/v2/sync/torrentPeers?hash=…`，只对 `downloading` 且未达 `KEEP_PROGRESS` 的种子查询，每轮最多几个请求。
- **元数据预热**：`qb_meta_warmup.py` 临时把 `max_active_downloads` 抬到 12、全局限速 1 MiB/s，让排队中的磁力链拿到元数据，结束后（含异常）恢复原偏好。预热期间会先 `systemctl stop media-capacity-guard`、结束（先恢复单槽）后再 `start`：guard 按单槽计算需求，12 个槽一起放开时只要其中一个暴露成 20 GiB 大种，它就算出负垫余并把**全部**种子停掉，连刚拿到的元数据也一起中断（2026-12-08 首轮预热 11/48 就是这个原因）。限速 1 MiB/s 下十分钟最多几百 MB，停机窗口没有磁盘风险。qB 只给拿到下载槽的种子取元数据，单槽下 48 个排队磁力链会一直是 `size=0`，既无法判断死活，也永远轮不到。10 分钟最多下载几百 MB。
  预热是**轮转扫描**而不是一次性开槽：拿到元数据的种子立刻被再次 stop（把槽位让给下一个），
  在活动态里超过 `QB_META_ROTATE=90` 秒仍拿不到元数据的也 stop 掉（该 swarm 这次没给，下一轮再试），
  `attempted` 集合保证每个盲种一轮只尝试一次，所以一轮就能走完整个积压而不是停在前 12 个。
  实测 2026-12-08：48 个盲种 → 第一轮 36 个里 29 个拿到元数据（约 2.5 分钟），
  第二轮 7 个里 5 个，合计 34/36；剩下 2 个 tracker 报有 peer 但始终不给元数据。
  **cold 队列不参与重启**：预热结束时会把停掉的已知种子重新 start，而 cold.json 里的种子是被 reaper 故意停住、由它自己按 12 小时重试的；
  若不排除，每轮预热都会把它们放回唯一下载槽（2026-12-09 实测：JUQ-162 31.56%/0 种子被复活抢槽，IPZZ-977 8.07% 被挤回队列）。
  现在 `cold_hashes()` 读 `QB_META_COLD_PATH`（默认 /opt/qbittorrent/cold.json），这些 hash 既不 stop 也不 start。
  手动补跑：`cd /opt/qbittorrent && set -a && . ./reaper.env && set +a && QB_URL=http://127.0.0.1:8080 python3 -u qb_meta_warmup.py --slots 7 --rate 2097152 --timeout 420 --rotate 180`（凭据在 reaper.env，stop.env 里也有）。
- **慢速任务**：进度低于 `QB_REAPER_SLOW_MAX_PROGRESS=0.30` 的活动任务，在 `QB_REAPER_SLOW_SECONDS=7200` 窗口内平均低于 `QB_REAPER_SLOW_SPEED_BYTES=262144`（256 KiB/s）且过了 900 秒宽限就判慢，走 cold 停放（停止 + 记入 cold.json，文件保留，12 小时后重试），不删文件。单槽下载下 44 KiB/s 的种子会把队列堵 53 小时（8 GiB 计），1730 GiB 的积压永远轮不到，所以阈值从 10 KiB/s 提到 256 KiB/s：单槽时“轮转”比“救活某一个冷门种”更重要。
- `queuedDL`、`checking*`、`moving` 不删除；`QB_REAPER_INCLUDE_STOPPED=0`（默认）时 `stoppedDL`/`pausedDL` 整类跳过——guard 的暂停不是停滞，旧值 1 会让每次容量暂停都变成 3 小时删除倒计时。
- **非破坏性删除（cold）**：已经下了一部分（`size - amount_left > 0`）的种子不再直接 `deleteFiles`，而是 `stop` 后记入 `/opt/qbittorrent/cold.json`，`QB_REAPER_COLD_RETRY_SECONDS=43200` 后自动重启重试；累计 `QB_REAPER_COLD_ATTEMPTS=3` 次或超过 `QB_REAPER_COLD_MAX_AGE_SECONDS=604800` 才真正删文件。`QB_REAPER_COLD_MAX_BYTES=21474836480` 是冷缓存的磁盘上限，超出按最久停放顺序淘汰。零字节条目没有可保留的数据，直接删。
- **槽位轮转（rotate）**：单下载槽下，一个 10 KiB/s 的种子能把队列堵几十小时（2026-12-08 实测 ABF-280：67.76%、剩 2.32 GiB、9.8 KiB/s、1 个连接种子，按此速度还要 68 小时）。所以新增 `rotate_stalled()`：活动种子（`downloading`/`stalledDL`/`forcedDL`）的 `dlspeed` 连续 `QB_REAPER_ROTATE_SECONDS=1800` 低于 `QB_REAPER_ROTATE_SPEED_BYTES=262144`，且队列里另有拿到元数据的 `queuedDL` 在等槽位时，走 `cold_park`（reason `rotate-slow-<speed>Bps`，文件保留）把槽位让出去，12 小时后自动重试。进度 ≥ `QB_REAPER_ROTATE_MAX_PROGRESS=0.98` 的不动；队列空着也不转（没有可转的对象）。手动把某个慢种让位：`cold_park(hash, torrent, 'manual-rotate', cold, now)` + `stop_torrent(hash)`，2026-12-08 对 JUQ-162（6.95 GiB、31.56%、0 连接种子）就是这么做的。
- 容量 guard 处于 `pause-qb` 时走 `reclaim_frozen()`，只清理“`amount_left` 六小时未变且整群无种”的冻结条目（reason `frozen-no-swarm-seeds`），其余保持不动并重置计时/测速窗口。
- 删除前写 `/opt/qbittorrent/reaper.log`，记录 hash、名称、状态、进度、原因；`QB_REAPER_DRY_RUN=1` 时只记录不删除。

安装：

```bash
sudo install -m 755 scripts/ops/qb_dead_reaper.py /opt/qbittorrent/
sudo install -m 644 scripts/ops/systemd/qbittorrent-dead-reaper.service /etc/systemd/system/
sudo install -m 644 scripts/ops/systemd/qbittorrent-dead-reaper.timer /etc/systemd/system/
sudo install -m 600 scripts/ops/reaper.env.example /opt/qbittorrent/reaper.env
sudo editor /opt/qbittorrent/reaper.env   # 填入 QB_PASS；先保持 DRY_RUN=1
sudo systemctl daemon-reload
sudo systemctl enable --now qbittorrent-dead-reaper.timer
```

先观察：

```bash
sudo systemctl start qbittorrent-dead-reaper.service
sudo tail -n 20 /opt/qbittorrent/reaper.log
sudo journalctl -u qbittorrent-dead-reaper.service -n 30
```

确认 `would-delete` 候选合理后，把 `QB_REAPER_DRY_RUN=0`，再 `systemctl restart qbittorrent-dead-reaper.timer`。

## 入库完整性门禁（tg-copy）

2026-12-06 的 XVSR-910 事故暴露了第二道缺口：settle 只看 size+mtime，挡不住“复制被挂起”的半截文件。
现在 tg-copy 在**扫描排队之前**做一次容器级校验：

- 代码：`backend/app/library/integrity.py`（纯 stdlib）；配置：`LIBRARY_WATCH_INTEGRITY=mp4|off`（`backend/app/config.py` 的 `library_watch_integrity`，默认 `mp4`）。
- 覆盖 `.mp4/.m4v/.mov`，逐 box 解析 ISO-BMFF：32 位 size、`size==1` 的 64 位 largesize、`size==0` 到 EOF。
- **只认已知顶层类型**（`KNOWN_BOX_TYPES`：ftyp/styp/moov/moof/mdat/mfra/meco/sidx/ssix/prft/emsg/pdin/free/skip/wide/uuid/meta/udta）。
  最后一个完整 box 之后若读到非已知类型、或长度越界的未知类型，记为**尾部填充**并停止解析：不超过 `TRAILING_LIMIT`（1 MiB）直接放行。
  只有已知类型越界才报 `... box declares N B at offset X, N past EOF`；缺 `ftyp`、缺 `moov`/`moof` 仍判截断。
- 命中后移动到 `<watch root>/.quarantine/<rel>.bad`（隐藏目录，scanner 的 `HIDDEN_PREFIX`/`RESERVED_DIRS` 会跳过，任何 `include_mode` 都不会再列出），并把 source 的 `last_error` 写成 `quarantined truncated file(s): <rel> (<reason>)`。
- 结论按 `(size, mtime_ns)` 缓存在 `LibraryJobs._integrity_seen`，同一份坏文件不会被反复解析；文件被替换后自动重判。
- 小于 64 KiB 的文件跳过检查（片头/占位文件），`.mkv` 不做（容器里没有 ffprobe）。
- 部署：宿主机没有源码，改完要打包 → `docker build -t tg-copy:<tag>` → 改 `/opt/tg-copy/docker-compose.yml` 的 image → `docker compose up -d`。2026-12-08 的镜像 tag 是 `ui-library-20261208`（含尾部填充修正）。
- 首个实战命中：2026-12-07 22:49 镜像侧（`jellyfin_favorites_sync.py` 的同款校验）拦下 MIST-539，理由是
  `7206 box declares 859388209 B at offset 7586723315, 859388079 B past EOF`；核对 `/mnt/tg-media` 上
  library 4 的原文件也只有 7,586,723,445 B —— **坏在上游入库那一步，不是镜像下载的问题**，Telegram 里那份
  无法修复，只能重新下载源文件再传。`.bad` 与坏源等大，确认后应立刻删掉（本次已删，回收 7.6 GB）。

### 事故记录：2026-12-08 尾部填充被当成截断（误删 6 个文件）

聚合站压制的 mp4 常在 `mdat` 之后追加几十到一百多字节填充（重复字母 + 一长串数字）。旧校验器把这段填充
无条件当新 box 头解析，于是把**完好文件**报成截断，例如
`1862 box declares 892874800 B at offset 9322219034, 892874710 B past EOF`。

- 规模：随机抽 60 个 >500 MB 的 Media Nas 2 文件，**10 个（17%）被误判**；10 个的尾部长度只有 24–255 B。
- 反证：同批文件 `ffprobe` 时长/编码正常、`ffmpeg -v error -sseof -10 … -f null -` 返回 0；box 链显示
  `ftyp → moov → mdat` 之后就是填充。
- 后果：凭校验结论用 `rclone deletefile` 删了 6 个 mp4——Media Nas 2 的 ABF-386、MIST-539、HBAD-745、ZMAR-172
  与 jellyfin-loved 的 HBAD-745、ZMAR-172 副本。tg-copy 的 DAV `DELETE` 会连 Telegram 消息一起删
  （`webdav.py` 的 `_purge_file` 调 `delete_messages`），所以没有回收站，只能重新下载。
- 修复：两个实现（`backend/app/library/integrity.py`、`scripts/ops/jellyfin_favorites_sync.py`）都改成"已知类型 +
  1 MiB 尾部容忍"，并补三条回归测试（尾部填充放行、数字形状填充放行、>1 MiB 垃圾仍报）。
- 复验：按 10 个真实样本的 `(size, box 偏移, 声明长度)` 造稀疏副本，旧逻辑 9/10 复现原报错，新逻辑 10/10 放行；
  真截断副本（`mdat` 声明 8 GB、文件 6 GB）仍报 `mdat box declares 8000000000 B at offset 32, 2000000032 B past EOF`。

**运维红线**：校验器只是嫌疑犯，不是判决。删除任何源文件或 Telegram 副本之前，必须拿到第二个独立信号
（`ffprobe` 失败、播放失败、或 `ffmpeg -f null -` 非零退出）；只有 box 链警告时，先隔离、不删。

**连带损伤：收藏标记会一起消失。** 文件被 DAV `DELETE` 后，Jellyfin 下一次库扫描把条目当作「文件缺失」
移除，条目的 `UserData.IsFavorite` 随之消失——收藏数从 46 掉到 42，镜像脚本随即 `idle`（它只枚举收藏）。
四个标题重新上传、扫描回库后，必须重新打收藏，否则永远不会被镜像到 `jellyfin-loved`：

```bash
KEY=$(grep -oP '^JELLYFIN_TOKEN=\K.*' /opt/jellyfin-favorites/sync.env)
UID=CC1623F5-E215-4B9F-9AA3-E65433AA8B24
# 1) 按番号搜索条目拿 Id
curl -s -H "Authorization: MediaBrowser Token=$KEY" \
  "http://127.0.0.1:8096/Items?searchTerm=ABF-386&Recursive=true&IncludeItemTypes=Movie&Fields=Path"
# 2) 重新打收藏（204，无返回体）
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H "Authorization: MediaBrowser Token=$KEY" \
  "http://127.0.0.1:8096/Users/$UID/FavoriteItems/<ItemId>"
```

删除前先取消收藏、删完再打回，可以少一次「条目消失 → 收藏丢失」；删除动作本身不可逆（DAV 会连 Telegram
消息一起删），所以真正的防线仍然是上面的运维红线。

## WebDAV 读流槽位（2026-12-08 事故）

`LIBRARY_STREAM_CONCURRENCY` 是**整段响应体**级别的信号量：`webdav.py` 的 `_get()` 把 body 生成器整个包在
`async with self._stream_slots:` 里，槽位直到流结束才释放。默认值一度是 2，于是两条长命读流（Jellyfin 扫描
一个 4–8 GiB 文件 + 镜像任务再拉一个）就把槽位占满，**其余所有请求都是「响应头已发、body 一个字节不来」**：

- 症状：`jellyfin_favorites_sync` 每 60 s 报 `Jellyfin download failed ...: timed out`；`curl -r 0-4194303`
  返回 `code=206 ttfb=0.03s total=90s size=0`；rclone 日志 `ReadFileHandle.Read error: ... i/o timeout`；
  小文件（poster.jpg）同样卡住，PROPFIND 却一律 207 —— 元数据正常、数据读取全阻塞。
- 排查顺序：先确认 DAV 元数据可用（PROPFIND 207），再看 `ss -tnp | grep :8000` 是否有长命连接；
  重启 tg-copy / 停止 Jellyfin 扫描任务都**不能**恢复，因为槽位会被新请求立刻重新占满。
- 处理：`LIBRARY_STREAM_CONCURRENCY=8`（`/opt/tg-copy/.env`）→ `docker compose up -d`。恢复后
  poster.jpg `200 0.56 s`、4 MiB range `206 ttfb 0.033s`。
- 仓库默认值已同步为 8（`backend/app/config.py`、`.env.example`、`deploy/`、`docs/deploy.md`）。
  部署时按「预期同时长读流数」再往上调，别贴着业务量设。

配套的 `LIBRARY_CACHE_BYTES` 取 **4 GiB**（2026-12-09 从 8 GiB 降下来，见「运维要点」里
`RESERVE_BYTES` 的推导）：缓存只是读回加速，不足时 LRU 会裁到 90%（日志里的
`library cache evicted N chunks` 属正常），真正决定并发的是上面的槽位。缓存占用会吃掉
`free`，所以它和镜像的 `RESERVE_BYTES` 必须一起算；free 低于 `LIBRARY_CACHE_MIN_FREE_BYTES`
（8 GiB）时缓存会主动让路。

## Docker 日志流保护

`docker logs` / `docker stats` 客户端如果父进程退出而客户端没有关闭，dockerd 会一直保留日志流复制，
可能持续占用一个 CPU 核。`docker_client_guard.sh` 由 systemd timer 每分钟检查一次，只终止
**已失去父进程（PPID=1）**且运行超过 `MAX_AGE_SECONDS`（默认 300 秒）的 `docker logs` /
`docker stats` 客户端；不会动仍在交互 shell 中的日志命令，不处理 `docker events`，也不会重启容器。

部署：

```bash
sudo install -d -m 755 /opt/docker-guard
sudo install -m 755 scripts/ops/docker_client_guard.sh /usr/local/sbin/docker-client-guard
sudo install -m 644 scripts/ops/systemd/docker-client-guard.service /etc/systemd/system/
sudo install -m 644 scripts/ops/systemd/docker-client-guard.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now docker-client-guard.timer
```

查看清理记录：

```bash
journalctl -t docker-client-guard --since today
```

日常排查容器日志时仍建议加超时，避免客户端长期挂起：

```bash
timeout 10 docker logs --tail 100 <container>
```


## Jellyfin 收藏镜像

把 Jellyfin 中收藏的视频复制到 tg-copy 的 `Media Nas 3` 库，即 OpenList 的
`/Telegram/Media Nas 3/jellyfin-loved`。宿主机脚本只负责从 Jellyfin 拉取，**一次只暂存一个文件**；
tg-copy 现有的 watch source 负责上传、重试、校验和删除暂存文件，因此不需要修改后端镜像。

### 组成

```text
/opt/jellyfin-favorites/jellyfin_favorites_sync.py
/opt/jellyfin-favorites/sync.env
/opt/jellyfin-favorites/status.json
/opt/jellyfin-favorites/skipped.json        # 完整性校验失败的收藏，size 不变前不再重试
/opt/jellyfin-favorites/sync.lock
/srv/media/jellyfin-loved-inbox/          # watch source，脚本写入，tg-copy 上传后删除
/srv/media/jellyfin-loved-failed/         # 多次失败后的隔离区
/etc/systemd/system/jellyfin-favorites-sync.service
```

watch source 必须指向 library 5，`target_prefix=jellyfin-loved`，`recursive=1`，
`delete_after_upload=1`。脚本在每轮开始前会校验这些字段，不匹配就拒绝下载。

### 安装

```bash
sudo install -d -o amane -g amane -m 775 /srv/media/jellyfin-loved-inbox
sudo install -d -o amane -g amane -m 775 /srv/media/jellyfin-loved-failed
sudo install -d -o amane -g amane -m 755 /opt/jellyfin-favorites
sudo install -m 755 scripts/ops/jellyfin_favorites_sync.py /opt/jellyfin-favorites/
sudo install -m 644 scripts/ops/systemd/jellyfin-favorites-sync.service /etc/systemd/system/
sudo install -m 640 -o root -g amane scripts/ops/jellyfin-favorites.env.example /opt/jellyfin-favorites/sync.env
sudo editor /opt/jellyfin-favorites/sync.env   # 填入 JELLYFIN_TOKEN；先保持 DRY_RUN=1
```

Jellyfin API key 可以在 Jellyfin 控制台创建，或直接使用现有的 `amane` key。请求头必须是
`Authorization: MediaBrowser Token=<key>`；`X-Emby-Token` 在该版本返回 401。

### 创建 watch source

优先在 tg-copy 的 Library 页面为 `Media Nas 3` 新建 watch source：路径
`/srv/media/jellyfin-loved-inbox`，target prefix `jellyfin-loved`，include mode `all`，
recursive 开启，delete after upload 开启，settle 30 秒。include mode 必须是 `all` 而不是
`media`：nfo 不在 tg-copy 的 `MEDIA_EXT` 里，`media` 模式会把刮削文件直接过滤掉
（`backend/app/library/scanner.py` 的 `if mode == "media" and not is_media(name)`）。
改成 `all` 不需要重启容器，`_watch_tick` 每个 tick 都重新读 `library_watch_sources`。
也可以直接用 SQL 初始化（先备份）：

```bash
sudo sqlite3 /opt/tg-copy/data/tgcopy.db ".backup '/opt/tg-copy/data/tgcopy.db.bak.$(date +%s)'"
sudo sqlite3 /opt/tg-copy/data/tgcopy.db <<'SQL'
INSERT OR IGNORE INTO library_dirs (library_id, rel_path) VALUES (5, 'jellyfin-loved');
INSERT INTO library_watch_sources
  (library_id, path, label, target_prefix, include_mode, recursive,
   delete_after_upload, settle_seconds, enabled, created_at, updated_at)
VALUES
  (5, '/srv/media/jellyfin-loved-inbox', 'Jellyfin Favorites',
   'jellyfin-loved', 'all', 1, 1, 30, 1, datetime('now'), datetime('now'))
ON CONFLICT(path) DO UPDATE SET
  library_id = excluded.library_id,
  label = excluded.label,
  target_prefix = excluded.target_prefix,
  include_mode = excluded.include_mode,
  recursive = excluded.recursive,
  delete_after_upload = excluded.delete_after_upload,
  settle_seconds = excluded.settle_seconds,
  enabled = excluded.enabled,
  updated_at = datetime('now');
SQL
```

### 先 dry-run

```bash
sudo systemctl daemon-reload
sudo -u amane bash -c 'set -a; . /opt/jellyfin-favorites/sync.env; set +a; /usr/bin/python3 /opt/jellyfin-favorites/jellyfin_favorites_sync.py --once --dry-run'
sudo -u amane cat /opt/jellyfin-favorites/status.json
```

确认 `candidate` 是最小的收藏文件（默认 `ORDER=size_asc`），且 `free_bytes` 大于
`needed_bytes + reserve_bytes`。脚本不会在 dry-run 时创建 `.part` 文件。

### 启动

```bash
sudo sed -i 's/^DRY_RUN=1/DRY_RUN=0/' /opt/jellyfin-favorites/sync.env
sudo systemctl enable --now jellyfin-favorites-sync.service
sudo journalctl -u jellyfin-favorites-sync.service -f
```

第一轮只下载一个文件；下载完成后 `status.json` 的 `last_result` 为 `downloaded`，文件出现在
`/srv/media/jellyfin-loved-inbox/`。tg-copy 的 LibraryWorker 随后上传到 library 5，
校验通过后删除暂存文件。OpenList 中应出现
`/Telegram/Media Nas 3/jellyfin-loved/<相对路径>`。

### 运维要点

- `RESERVE_BYTES=12884901888`（12 GiB）。判定是 `free >= 需要字节 + RESERVE_BYTES`
  （`disk_ok()`），空间不足时脚本只等待，不会启动下载。这个数的正确算法是
  **缓存上限 + 8 GiB 真余量**：`disk_ok()` 只算视频文件本身，而 tg-copy 会把读过的内容写进本地
  读缓存（`LIBRARY_CACHE_BYTES`），下载一个 8 GiB 文件时缓存最多同步涨 8 GiB，最坏剩余是
  `RESERVE_BYTES - (缓存上限 - 当前缓存)`。
  - 2026-12-08 起是 16 GiB（对应缓存上限 8 GiB，最坏剩余 8 GiB）；
  - 2026-12-09 改成 12 GiB 并同时把 `LIBRARY_CACHE_BYTES` 降到 4 GiB：最坏剩余仍是 12 GiB
    （反而更高），但每个文件的门槛降了 4 GiB。起因是 5 个新收藏（合计 26 GiB）在 16 GiB 保留线
    下全部排队，而 64 GiB 的盘上 qB 半成品占了 16 GiB。
  - 只降 `RESERVE_BYTES` 而不动缓存上限是错的：保留 8 GiB + 缓存上限 8 GiB 时，冷缓存读一个
    8.88 GiB 文件最坏剩余会到 0，直接 ENOSPC——这正是 16 GiB 当初要防的事。
  - 兜底还有一层：`LIBRARY_CACHE_MIN_FREE_BYTES=8 GiB`，free 低于该值时 `ChunkCache` 会主动
    淘汰最旧分块给上传/刮削让路。
  - `status.json` 的 `reserve_bytes` 若显示旧值，那是 `write_status` 的合并顺序问题，已在
    2026-12-08 修复（继承的旧 payload 先写、实时配置后写）。
- 默认保留 Jellyfin 的相对路径（例如 `Movies/2022/ADN-426/ADN-426-....mp4`）。
  `FLATTEN=1` 会压平目录，可能重名，不建议开启。
- 取消收藏不会删除已经复制到 `jellyfin-loved` 的文件；该目录是归档，不是双向同步。
- 同一目标路径已 `done` 且大小一致时跳过；大小不一致时写入 `status.json` 的 `manual` 列表，
  需要人工确认（Jellyfin 文件被替换或元数据异常）。
- 下载中断会保留 `.part`，下次用 HTTP Range 续传；超过 `PART_TTL_SECONDS` 的残留会自动清理。
- `STUCK_DONE_SECONDS` 后仍未删除的 done 暂存文件会被脚本清掉；`STUCK_FAILED_SECONDS` 后
  且重试次数达到 `MAX_ATTEMPTS` 的失败文件会移入 `jellyfin-loved-failed`。
- `MAX_FILES_PER_RUN=0` 表示常驻循环不限制；设为正数时，服务处理完该数量后退出（systemd 不会
  自动重启，因为退出码为 0），适合一次性批处理。
- `INTEGRITY_CHECK=mp4`（默认）会在文件进入 inbox 前解析 ISO-BMFF 的 box 链：任一 box
  声明长度越界、或整份文件没有 `moov`/`moof` 索引，就判定为截断，文件改名成 `<rel>.bad` 移入
  `jellyfin-loved-failed`，并记入 `skipped.json` —— 该收藏在大小变化前不会被重复下载，避免
  每轮重拉一个 8 GB 的坏文件。`status.json` 的 `quarantined` 就是这类条目数，日志里有
  `integrity check failed: ... quarantined at ...`。
- 只覆盖 `.mp4/.m4v/.mov`；`.mkv` 等容器需要 ffprobe，宿主机没有，故跳过检查。
- **tg-copy 的 `LIBRARY_DRAIN_ROOTS` 必须包含 `/srv/media/jellyfin-loved-inbox`**。否则该目录按
  「ingress」对待，受 `LIBRARY_WATCH_MIN_FREE_BYTES`（12 GiB）水位限制：磁盘一旦低于 12 GiB，
  已下载到 inbox 的文件既不会被上传、也不会被删除，镜像脚本同时卡在 “inbox already has 1 regular
  file(s)”，形成一个 8 GB 级别的空间死锁（2026-12-04 实际发生过 3 小时）。放进 drain roots 后按
  `LIBRARY_WATCH_DRAIN_MIN_FREE_BYTES`（1 GiB）下限继续上传，传完即释放空间。
- 隔离区 `jellyfin-loved-failed` 不会自动清理；确认源文件已损坏/已替换后应手工删除，否则一个
  `.bad` 就长期占住与源文件等大的空间。
- 日志：`journalctl -u jellyfin-favorites-sync.service`；状态：`/opt/jellyfin-favorites/status.json`。

### 刮削文件（nfo / 封面 / 缩略图）

视频镜像只搬运 Jellyfin 返回的 `MediaSources`，侧车文件（nfo、poster.jpg、fanart.jpg、
thumb.jpg、extrafanart/）由 `run_sidecars()` 单独补齐，走同一个 inbox 和同一个 watch source，
所以目标端结构与源目录一致：`jellyfin-loved/Movies/2022/ADN-426/poster.jpg`。

- 开关：`MIRROR_SIDECARS=1`；源根：`SIDECAR_SOURCE_ROOT="/mnt/tg-media/Media Nas 2"`
  （宿主机经 rclone 挂载看到的就是库根）；每轮上限 `SIDECAR_MAX_FILES=40`、
  `SIDECAR_MAX_BYTES=512 MiB`。
- 只在**视频行已 done** 的收藏上补侧车，且跳过目标端已存在的 key —— 所以重复运行是幂等的，
  不会重复上传。
- 目录规则（`sidecar_files()` + `dedicated_folder()`）：
  - **专用目录**（目录名是视频 stem 的前缀，例如 `Movies/2022/ADN-426/` 里的
    `ADN-426-....mp4`）：整目录收，包含 `extrafanart/` 子目录；
  - **共享目录**（目录名不是任何视频 stem 的前缀，例如 `Movies/2026` 里平铺 16 个 mp4）：只收
    文件名以该视频 stem 开头的文件（`ABC-001.nfo`、`ABC-001-thumb.jpg`），不进子目录。
    没有这条规则，一个共享目录会把别人的封面算成自己的，pending 会从 700 涨到一万
    （2026-12-09 实测 10481）。
  - 判定只用**目录名**，不去数目录里有几个视频：数视频要经 rclone 挂载列目录，上传高峰时
    listing 会返回空/不全，共享目录会被误判成专用目录，把邻居的封面搬进来。
- 视频优先：`run_once` 只在没有视频候选时才补侧车，所以大文件下载不会因为小图排队而延后。
- 补历史时按 `POLL_ACTIVE_SECONDS`（30 秒）轮询而不是 `POLL_IDLE_SECONDS`（300 秒）：inbox 里
  还有待传文件就返回“有进展”，否则 811 个侧车按 40 个一批要空等一个多小时。日志只在 inbox
  文件数变化时打一行（`note_inbox()`），不会每 30 秒刷屏。
- `status.json` 的 `done` 只数收藏视频（`target_stats()` 按收藏 path 反查），侧车数量在
  `sidecars` 字段。两者相加等于目标库该前缀下的 done 行数。
- 单张图 < 10 MB，tg-copy 对图片走 `force_document`，原字节保存，不会被压成 Telegram photo。
- 追平历史（2026-12-09 首次上线时补了 700 多个文件）：

```bash
sudo sqlite3 /opt/tg-copy/data/tgcopy.db \
  "select status, count(*) from library_files where library_id=5
     and rel_path like 'jellyfin-loved/%' and rel_path not like '%.mp4' group by status;"
```

### 镜像对账（verify_mirror.py）

数据库行数只能说明"我们以为传了什么"。独立对账脚本 `scripts/ops/verify_jellyfin_mirror.py`
重新按上面的目录规则算一遍**期望集**（不 import 同步脚本，避免同一个 bug 自证清白），再与目标
目录逐文件比大小：

```bash
sudo /opt/jellyfin-favorites/verify_mirror.py          # favorites=50 dirs=50 sidecars=891 missing=0 size_mismatch=0 extra=0
sudo /opt/jellyfin-favorites/verify_mirror.py --json   # 机器可读，退出码 1 表示有缺失
```

两个必须注意的形态问题（2026-12-09 都踩过）：

- 目标侧必须用**和期望集一样的形态**取文件：专用目录 `rglob`、共享目录只看顶层。对共享目录
  也 `rglob` 会把子目录里其它视频的 artwork 全算成父目录的 extra（`Movies/2026` 一条就误报 785 个）。
- rclone VFS 的目录缓存在上传高峰会返回**空 listing**，期望集会算成 0、所有文件变成 extra。
  脚本里 `list_entries()` 重试 4 次 × 2 秒。

### 事故记录：2026-12-06 容量死锁与截断上传

**1) critical 之后的恢复死锁（已修）**

`media_capacity_guard` 在 `free < CAPACITY_CRITICAL_BYTES`（6 GiB）时会 `stop_pipeline()` 停掉
`amane-unraid-stage-mover` / `amane-fail-mover` / `qbittorrent-handoff` 三个服务并 pause Amane，
但恢复分支要求 `free >= CAPACITY_EMERGENCY_RESUME_BYTES`（12 GiB）。管线全停后没有任何进程会释放
空间，于是 6–12 GiB 区间成了死区（本次实测 free 停在 10.99 GiB，靠人工 `docker unpause` +
`systemctl start` 才出来）。

现在 `run_once()` 在完整恢复分支之前多了一条 partial-recovery：`free >= CAPACITY_CRITICAL_BYTES`
且 state 里还留着 `stopped_services`/`stopped_containers` 时，立刻重启 drain 侧服务并 unpause
Amane（qB 仍按 `CAPACITY_RESUME_BYTES` 单独判定），日志记为 `capacity-partial-recovery`。
判断依据：**只要过了 critical 线，就该让能搬数据的进程先跑起来，否则永远到不了 12 GiB。**

**2) XVSR-910 截断上传（settle 与慢复制的竞争）**

Amane 的 ORGANIZE 把文件复制进 `/mnt/gx/complete/finish` 时，宿主机正处于容量危机，复制停顿超过
180 s；watch source 3 的 `settle_seconds=180` 只看「size + mtime 在窗口内没变」，于是把只写了
6,105,915,392 B 的前缀当成完整文件上传并删源，最终库里多出一个截断条目（完整文件 6,725,901,752 B）。
完整文件随后被 fail-mover 落到 `/mnt/gx/complete/fail`，由 watch source 4 正常上传。

处置步骤（先删截断条目，再改完整条目的路径，顺序不能反，否则撞
`UNIQUE(library_id, rel_path)`）：

```bash
rclone deletefile "tgcopy:Media Nas 2/Movies/2026/<NAME>/<FILE>.mp4"
sqlite3 /opt/tg-copy/data/tgcopy.db \
  "UPDATE library_files SET rel_path='Movies/2026/<NAME>/<FILE>.mp4', name='<FILE>.mp4' WHERE id=<FULL_ID>;"
```

教训：`settle_seconds` 只能防「文件还在长」，防不住「复制被挂起」。容量压力期间不要同时跑
Amane 复制和大文件上传；真要长期解决，应在写入侧用「临时名 + 原子 rename」落盘（Amane 目前没有）。

### 回滚

```bash
sudo systemctl disable --now jellyfin-favorites-sync.service
sudo sqlite3 /opt/tg-copy/data/tgcopy.db "DELETE FROM library_watch_sources WHERE path='/srv/media/jellyfin-loved-inbox';"
sudo rm -rf /srv/media/jellyfin-loved-inbox /srv/media/jellyfin-loved-failed
```

已经上传到 library 5 的文件不会因为回滚而删除；需要清理时在 tg-copy 或 OpenList 中按普通条目删除。


## 监听入库完成声明（AUD-003）

默认 `LIBRARY_WATCH_COMPLETION=settle`，仍按 size/mtime 稳定窗口入队。设为 `marker` 后，文件必须有完成声明才入队：

- 文件旁 `<name>.tgcopy-done`，或所在目录的 `.tgcopy-done`；
- 声明是 JSON 时必须带与扫描一致的 `size` / `mtime_ns`，空文件视为已声明；
- `qb_handoff.py` 在 `os.replace` 成功后写入 `<dest>/.tgcopy-done`（文件）或同名兄弟声明，移动失败不会留下声明。

上传成功并删除源文件时，声明一并删除，避免同名新文件被误判为完成。

## RSS 缺失缩略图回抓计划（AUD-015）

```bash
scripts/ops/rss_media_refetch_plan.py \
  --db /opt/tg-copy/data/tgcopy.db \
  --objects /opt/tg-copy/data/rss/objects \
  --out /tmp/rss-refetch-plan.json \
  --rate 20 --batch 50 --checkpoint /tmp/rss-refetch-checkpoint.json
```

只读 SQLite，不联网；按 `src_channel_id/src_msg_id` 分组，按 `sha1` 去重对象并保留每个索引槽位，输出消息级计划、对象数、批次、预计耗时和断点。对象路径按 `sha1[:2]` 分片。`--apply` 在本轮返回 3：真实回抓需要单独授权和限速 worker。

## Amane bundle 完成声明（第八轮）

Amane 的 ORGANIZE 任务在视频 move、NFO/图片/字幕直写都结束后才变成 DONE。`amane_bundle_marker.py`
把该任务的时间窗映射到实际变化的 bundle 目录，写一个目录级 `.tgcopy-done`：

```bash
sudo /usr/bin/python3 /opt/tg-copy/scripts/amane_bundle_marker.py            # dry-run
sudo /usr/bin/python3 /opt/tg-copy/scripts/amane_bundle_marker.py --apply    # 写声明
```

工具只接受 `organized=1`、`failed/conflicted/skipped=0` 的任务，并通过 `task_links` 找到 DONE 的
SCRAPE 父任务，取其 `number`；只有目录名等于该 number 或以 `number-`/`number ` 开头、且在任务时间窗内
被触碰的候选才有效。候选不是恰好一个时进入 `deferred`，不生成声明。`--prune` 只清理配置输出根之下的
空 bundle，拒绝符号链接和仍含文件的目录。

声明格式 `tgcopy-bundle/1`，记录 `source_task_id`、`number`、`bundle_identity`（device/inode），
`files[]` 逐项记录 `path`/`size`/`mtime_ns`；已有声明默认不覆盖，需要重写才加 `--force`。状态文件默认
`/opt/tg-copy/data/amane-marker.state.json`，只前进不后退。

上传删除完成后，bundle 目录只剩声明文件。工具会把写过的声明记入状态，后续每次运行在目录已无其他文件时
删除声明并逐级删除空目录；也可手动清理一个已知目录：

```bash
sudo /usr/bin/python3 /opt/tg-copy/scripts/amane_bundle_marker.py --apply --prune /mnt/gx/complete/finish/2026/ADN-805
```

只要目录里还有任意媒体或侧车文件，声明就会保留。

常驻方式（oneshot + timer，不是 daemon）：

```bash
sudo install -m 0644 scripts/ops/systemd/tgcopy-amane-marker.service /etc/systemd/system/
sudo install -m 0644 scripts/ops/systemd/tgcopy-amane-marker.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tgcopy-amane-marker.timer
```

Amane finish（源 3）和 Unraid 输出（源 5）用 `completion_mode=marker`、`include_mode=all`；fail（源 4）
保持 `marker/video` 隔离，不自动上传半成品。Jellyfin 收藏仍可 `atomic/all`，因为它对本机和侧车都用
`.part` + `fsync` + `os.replace`。

## 容器替换前的版本化日志

```bash
sudo /usr/bin/python3 /opt/tg-copy/scripts/capture_container_logs.py \
  --container tg-copy --version 0.1.0-rc.5 --out /opt/tg-copy/data/logs
```

只抓一次 `docker logs`，脱敏 token/IP/手机号，单个文件上限 20 MiB，同时写 JSON 摘要（行数、字节数、
是否截断、UTC 时间）。不是日志守护进程；容器重建前执行，避免历史随 json-file 日志消失。


## Amane bundle marker 并发与重试

`amane_bundle_marker.py` 对 checkpoint 旁的 `.lock` 文件加非阻塞 `flock`：上一轮全量扫描未结束时，本轮直接输出 `{"skipped": "another marker scan is running"}` 并以 0 退出。任务窗口出现 0 个或多个候选时，该任务进入状态文件里的 `deferred` 映射，按 60s 起、上限 1h 的退避重试，最多 10 次；`last_task_id` 仍会推进到已检查的最新任务，因此一个长期歧义任务不会反复扫描后续任务、也不会阻塞新任务。重试耗尽或任务永久不干净时写入持久 `needs_review`，不再静默丢弃；`--list-review`、`--retry-review ID`、`--resolve-review ID --note` 用于人工复查和留痕。

`--prune` 在 marker 已被改名、`rmdir` 尚未完成的崩溃场景下，会从 bundle 内或父目录恢复唯一的临时 marker；恢复前校验 marker 的 `bundle_identity` 与当前目录 device/inode 一致，若还有别的文件、存在多个临时 marker、或目录已重建，则拒绝清理。

`capture_container_logs.py` 已把 `docker logs` 的 stderr 合并进同一份切片，并在 JSON 中记录 `stderr_merged`、`level_counts`、`truncated`、`truncated_reason`、`input_bytes`、`seconds`。输入上限默认 64 MiB、运行上限 60s、单行上限 1 MiB；达到任一上限会终止 `docker logs`，不会把整段历史读进内存。捕获摘要里的 0 error 只代表切片内计数，原始日志审计仍以 `docker logs` 为准。

## SQLite 备份

`python3 scripts/ops/backup_sqlite.py --source data/tgcopy.db --destination data/tgcopy-$(date -u +%Y%m%dT%H%M%SZ).db`

必须用该脚本或 `sqlite3 .backup`，不要只 `cp tgcopy.db`：WAL 未合并时副本可能是旧 revision。脚本先写同目录临时文件，校验 `integrity_check`、revision、文件/分片/任务/cleanup 计数和 SHA-256，再 `fsync` + 原子替换；失败不会留下目标文件。

部署入口同样强制备份：

```bash
python3 scripts/ops/deploy_app.py \
  --compose /opt/tg-copy/docker-compose.yml \
  --db /opt/tg-copy/data/tgcopy.db \
  --backup-dir /opt/tg-copy/data \
  --image tg-copy:<tag> --yes
```

脚本持有 `data/.deploy.lock`，校验 compose 选中的镜像，拒绝 `queued/running` 任务；随后调用 `backup_sqlite.py`，备份失败、完整性不为 `ok`、revision 不符或没有文件时以非零退出，不会执行 `docker compose up`。启动后等待容器 `healthy`，失败只报错，不自动用旧数据库覆盖当前状态。`--dry-run` 只打印步骤，不写备份、不启动容器。
