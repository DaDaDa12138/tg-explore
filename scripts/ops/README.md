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

- `CAPACITY_PAUSE_BYTES=13620882636`（预警线，`max(10 GiB, 20%)`）：通过 qB WebAPI 停止下载队列（含 `queuedDL`/`metaDL`）；不暂停 qB 容器。
- `CAPACITY_RESUME_BYTES=20431323955`（健康线，`max(15 GiB, 30%)`）：一旦因容量暂停，只有回到这条线才恢复准入（迟滞），避免在预警线附近反复暂停/恢复。
- `CAPACITY_CRITICAL_BYTES=10215661977`（硬线，`max(5 GiB, 15%)`）：清空一次性读缓存，并暂停 Amane；partial-recovery 也从这条线起算。
- `CAPACITY_RESERVE_BYTES=13620882636`（等于预警线）：为 staging/上传保留的空间；`room=free-reserve`。
- `CAPACITY_MAX_STAGED_BYTES=27917287424`（26 GiB）：download + ready + finish + fail 的**实际占用块**软闸；qB 未完成种子是稀疏文件，不能按 `st_size` 计算。该上限只限制 qB 新增下载，**不参与恢复判定**，否则会形成“qB 暂停 → 完成项无法移出 → staged 永不下降”的死锁。
- `CAPACITY_RESUME_HEADROOM_BYTES=4294967296`（4 GiB）：只用于**单种子超限准入**（10–20 GiB 那类）解除封禁时要求的垫余；全局停止/恢复不再加余量，否则暂停后欠量不缩、余量门槛可能永远够不到，qB 会被饿住。
- `CAPACITY_GATE_ABOVE_BYTES=10737418240`（10 GiB）：单种子**准入**闸口（10–20 GiB 的大种靠它放行，2026-12-08 起从 `CAPACITY_MAX_SINGLE_BYTES` 拆出），不是永久封禁。超过该值的种子按剩余量判定：`free - CAPACITY_RESERVE_BYTES - amount_left` 是“垫余”，下载过程中 `free` 与 `amount_left` 同速下降，垫余恒定，所以一次判定就覆盖整段下载。垫余 ≥ `CAPACITY_RESUME_HEADROOM_BYTES`（4 GiB）才解除封禁并 start，已放行的只要垫余 ≥ 0 就继续，垫余为负则停止并写入 `blocked_hashes`（带时间戳，7 天 TTL）。抬升要 4 GiB 余量、回落只要 0，避免在边界上每周期 start/stop 抖动。封禁也不是 qB 里的持久状态：只要别的脚本（恢复脚本、`resume_qb`、qB 重启）把它重新 start，它就会回到队列，所以每个周期都按真实状态复核，非 `stoppedDL/pausedDL` 就再停一次（2026-12-08 恢复 354 个种子时，55 个超限种就是靠外部 start 绕过了上限）。`blocked_hashes` 里已经从 qB 消失的 hash 会在下一周期被清掉，否则同一 hash 重新加种会被误封到 TTL 到期。加种入口不在宿主机上（浏览器/WebUI 直接调 qB API，`torrents/add` 只出现在 ttrss 的访问日志里），没有前置拒绝的钩子，这里只能做准入控制。
- `CAPACITY_OVERSIZE_TTL_SECONDS`：已废弃，保留仅为兼容旧 env；容量守卫**不再自动删除任何种子**。被闸口挡住的种子保留在 qB 与 `blocked_hashes` 中，由操作者决定删除或等待空间恢复；2026-12-11 曾因 6 小时 TTL 删除用户 19.48 GB 目标任务，已移除该行为。
- `CAPACITY_MAX_SINGLE_BYTES=21474836480`（20 GiB）：单种子**硬上限**。超过它的种子不论磁盘多空都不启动——停掉、写 `blocked_hashes`、告警键 `oversize-hard:<hash16>`，一个种子不能吃掉整块盘。它与上面那条闸口分工明确：闸口决定“什么时候可以下”，上限决定“多大就不下”。
- `CAPACITY_BLOCK_TTL_SECONDS=691200`（8 天）：超限封禁的过期时间。旧版 `blocked_hashes` 是无时间戳的永久黑名单（2026-12-06 残留 24 条），现在每个 hash 带封禁时间，到期自动放行；读到的旧列表会以当次时间为起点重新计时。这里故意比 reaper 的 3 天/压力 2 天 capacity-blocked 规则多留缓冲，否则 guard 先清掉 blocked 时间戳，reaper 永远看不到“已满 3 天”的候选。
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
guard 不再按 active 数量停止种子；并发只由 qB 控制，避免 guard 和 qB 队列互相 stop/resume 形成抖动。高水位时 guard 一次启动所有自己停止的 hash，qB 按 `MaxActiveDownloads=1` 自行排队；guard 侧的准入预留量由 `CAPACITY_ACTIVE_SLOTS` 与之对齐（默认 1），只把最大的一个 `amount_left` 计入需求。**启动/恢复的唯一入口是 guard**：reaper 只观察、暂停、冷却和淘汰，不能再直接 start 冷条目。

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

`plan_admission(torrents, free, cold, blocked, cold_due=…, resume=…, staged_over=…, slots=…)` 取代了旧的 `download_need()` + `admission_paused()/admission_resumed()`：

- **运行中的种子**：只要 `amount_left <= free - CAPACITY_RESERVE_BYTES` 就保留，否则停掉（park）。
- **候选池**：**所有**停着的种子，不只是本 guard 停过的。qB 自己会为了提升别的种子把当前种子降成 `stoppedDL`，旧逻辑只从 `paused_hashes` 里挑，结果两边都不管、整条管线空转（2026-12-09 深夜实测）。未到期的 `cold.json`（`CAPACITY_COLD_PATH`）条目仍排除，否则 guard 每 16 秒就会把 reaper 刚轮转掉的种子重新启动；到期条目回到候选池，但仍须通过容量、所有权和优先级，启动权始终只有 guard。
- **排序**：先近完成，再有真实 swarm 的新种子，再到期 cold / 等待超过 24h 的旧任务；每第 4 次准入留给最老的等待者，避免新种子饿死大文件。把文件下完、上传、删源，才是真正把数据从盘上拿走。
- **`staged_over`**：只是软闸，超过 `CAPACITY_MAX_STAGED_BYTES` 时只准入 `amount_left <= CAPACITY_FINISH_BYTES`（默认 1 GiB）的种子；已经准入过、被中断的同一代（`admitted_hashes`）可以继续，但剩余字节仍必须放得进 `free - reserve`，不是无条件放行。它不参与暂停/恢复判定。
- **启动确认**：`/torrents/start` 返回 200 不代表种子已离开 `stoppedDL`。`resume_hashes()` 在 `CAPACITY_CONFIRM_POLLS`（默认 5）× `CAPACITY_CONFIRM_INTERVAL_SECONDS`（默认 1s）内轮询实际状态；只有非 `stoppedDL/pausedDL` 才记为一次成功准入。仍停着时写 `admission_pending`，最多 `CAPACITY_ADMISSION_MAX_ATTEMPTS`（默认 3）次，之后退避 `CAPACITY_ADMISSION_RETRY_SECONDS`（默认 300s）；不把 paused 快照当成功。
- **代次身份**：`admitted_hashes` 记录确认时的 `size`、`added_on`、`left`；hash 被删除后重新添加（generation 变化）不能继承旧授权。`admission_round` 只在确认成功时递增，`queue_since` 只对成功的 hash 出队。
- **暂停**：只有 `free < CAPACITY_PAUSE_BYTES` 才整体暂停（`pause_qb`），这是唯一的全局刹车。

`paused_hashes` 现在只是账本：每轮用 qB 实际存在的 hash 过滤一次，被删除的种子不会留在里面。`python3 scripts/ops/media_capacity_guard.py --status` 是只读诊断，只打印 state/status 与 mtime，不写状态；未知参数直接退出，避免旧的手工 `status` 进程再覆盖 daemon schema。

## 磁盘卫生（disk_hygiene.py，2026-12-10）

三棵会无限增长的目录，没人清就会在某个夜里把下载卡死：

| 目标 | 增长量 | 保留 |
| --- | --- | --- |
| `/opt/amane/data/logs/tasks` | 每天约 1400 个任务目录、约 400 MB；三周后 30k 目录 / 1.6 GiB，几乎全是 4 KiB 小文件 | 3 天 |
| `/opt/tg-copy/data/backups` | 每晚一份 tgcopy.db 快照，约 60 MB | 3 天，且至少留 3 份 |
| `/opt/amane/data/*.pre-migrate-*.bak` | 迁移前快照，没人再读 | 14 天，且至少留 1 份 |

`disk-hygiene.timer` 每天 04:20（±15 分钟抖动，`Persistent=true`）跑一次 `/opt/disk-hygiene/disk_hygiene.py`，输出一行 JSON 到 journal。第一次执行（2026-12-10）删掉 26,125 个任务目录、4 份旧备份、2 份迁移快照，释放 1.18 GB。

`HYGIENE_DRY_RUN=1 python3 /opt/disk-hygiene/disk_hygiene.py` 可以只看不删。

## 死种回收（iteration-017 条件自动淘汰）

`qb_dead_reaper.py` 是**唯一允许删除 qB 种子的组件**。容量 guard 只负责暂停/恢复，任何 guard 代码都不再删除种子；2026-12-11 的误删事故（F016-01）就是旧 guard 在 6 小时 TTL 后 `deleteFiles=true` 造成的。

### 保护优先

删除前依次拒绝：已完成/做种、`keep`/`protected`/`tgcopy-keep`/`no-reap` 标签、用户暂停、下载根目录之外、与其他种子共享的路径、接近完成、以及本轮已确认但被重新确认失败的条目。qB 5 的 `pausedDL` 是用户暂停，始终保护；`stoppedDL` 可能是 guard 停止、reaper 冷却停车，也可能是用户主动 stop，因此只有 guard `paused_hashes`/`blocked_hashes` 拥有的 hash，或 `cold.json` 中带**同代次**来源证据（`source=reaper-park|reaper-cold`、`stop_confirmed=true`、`added_on`/`size` 与当前种子一致）的 hash 才可能进入评估。没有来源的旧 cold、hash 重加后 `added_on`/size 变化、以及任何 `pausedDL` 一律保持用户/未知保护。

### 规则（健康 / 压力）

压力模式由 guard 根据实际可用空间低于健康线或 `staged` 超过软闸判定，连续 2 次观测生效；恢复也走迟滞，避免在边界抖动。表中“压力”列是同一规则在压力模式下的更短窗口，不是另一套删除器。

| 原因 | 健康 | 压力 | 证据 |
| --- | --- | --- | --- |
| `metadata-blackhole` / `metadata-paused-blackhole` | 6 h | 3 h | `size<=0` 或无元数据，≥3 次独立探测，累计尝试 ≥1 h |
| `seedless-ttl` | 12 h | 6 h | `num_complete=0`，3 个窗口，≥1 h 实际活动，且无字节/piece 进展 |
| `no-progress-ttl` | 24 h | 12 h | 累计有效下载机会 ≥2 h，`last_progress` 之后无任何进展 |
| `slow-ttl-*` | 24 h | 12 h | 实际活动 ≥3 h，平均 <64 KiB/s，ETA >7 天（压力 >72 h） |
| `oversize-permanent` | 6 h | 2 h | `size > 20 GiB` 硬上限、进度 <5%、连续 3 次确认 room 仍不足 |
| `capacity-blocked-ttl` | 72 h | 48 h | guard `blocked_hashes` 的持久时间戳，且仍低价值 |
| `near-complete-no-progress` | 24 h 额外机会 | 12 h 额外机会 | ≥`KEEP_PROGRESS` 或剩余 ≤512 MiB，可靠元数据，且确实无进展 |

活跃证据按当前代次累计：`active_total_seconds` 跨 cold 轮转保留，`active_seconds` 只表示本次连续窗口；用户/guard/服务长暂停超过 `QB_REAPER_NO_PROGRESS_RESET_GAP_SECONDS`（默认 6h）才重开无进展窗口。`last_progress` 只由 ≥`QB_REAPER_MIN_PROGRESS_BYTES`（默认 1 MiB）的真实推进更新。
| `queue-backlog` | 7 d | 3 d | 普通受管队列长期未完成，且无有效进展 |

“接近完成”优先于无种/无进度规则；它只获得一次有限机会，不会永久延长。`num_seeds=0` 只是一次连接状态，不作为唯一证据；种子群事实用 `num_complete`。未知种源、tracker 故障、容量等待和 cold cooldown 都不会被当成“死种”。

### 槽位轮换

单下载槽下，一个 10 KiB/s 的活跃任务会占住队列数天。`rotate_stalled()` 用窗口内实际字节增量（不是瞬时 `dlspeed`）计算均速：连续 30 分钟 <64 KiB/s、且存在等待者时，调用 qB stop 精确 hash 并把条目放入 `cold.json`，保留全部 partial 文件，2 小时后重试。等待者包括 qB 的 `queuedDL`、普通停着的候选，以及 **retry_at 已到期的 cold 条目**（它们已回到 guard 候选池）；未到期 cold 不算，避免无替代时热循环。轮换**从不删除**；用户暂停、保护标签和 blocked 任务不参与。近完成任务只要还在移动就保留槽位；若已连续 30 分钟完全无进展，也会被停车冷却（不删除），避免最后 1 MiB 永久占住单槽；它的 24 h 近完成删除保护仍独立生效。`cold.json` 的未到期条目被 guard 排除，避免 guard 下一周期又把刚轮换的任务启动；到期后只作为 guard 的候选，reaper 不再直接 start。只有带同代次系统来源的到期 cold 条目会进入正常证据门（仍不启动、不删除未成熟项）；旧条目缺少 `source`/`added_on` 时继续按用户暂停保护，不批量回填。`park_rotation()`/`cold_park()` 只有在 stop API 成功后、再回读同 hash 的 `added_on`/`size` 并确认 qB 已处于 `stoppedDL`/`pausedDL` 才写入 cold；API 200 但状态未变、代次变化、失败或 dry-run 都不写 cold，`stop_confirmed=false` 的条目不具所有权。

准入 planner 的顺序是：近完成 → 48 h 内且 metadata/swarm 有证据的新种 → 等待 ≥24 h 的旧任务 → 其余；每第 4 次准入保留一个旧等待者，避免持续新种把旧队列饿死。未知 metadata/种源只获得有界探测，不假定新=健康。

### 删除预算与记录

- 旧状态只有 `budget: {day,count,bytes}` 时，`migrate_state()` 会在启动时把它转成 `budget_events`：优先使用 `evictions.jsonl` 的确认记录，没有记录时只把同一天的旧额度记到当前时刻；缺失的 `pending_evictions` 初始化为空，不伪造删除意图。迁移后即使没有候选也会落盘。
- 每轮最多 `QB_REAPER_MAX_DELETIONS_PER_RUN=3`，滚动 24 小时最多 10 个 / 10 GiB **实际已下载字节**（`size - amount_left`，不是名义总大小；删除一个 11.5 GB 但只下载 45 MB 的种子只计 45 MB）。窗口按事件时间计算，不按日历日，跨午夜、重启和并发执行都不会重置；未完成的 intent 也预留字节额度。
- 删除前先把 intent（operation_id、hash、generation、路径、reason、字节数）写入 `reaper_state.json` 并 fsync；API 请求前再标记 `REQUESTED`。只有 qB 确认 hash 消失后才写 `evictions.jsonl`、记预算和 7 天冷却；归档失败保留 `CONFIRMED_ARCHIVE_FAILED`，不重复删除。
- 删除前重新读取同一 hash，比较 `added_on`、大小、标签、分类、路径、状态、进度和剩余字节；变化则跳过。
- 只有路径不被其他种子共享时才 `deleteFiles=true`；删除后再次查询，确认 hash 消失；失败/超时立即停止本轮，保留 intent 和额度，下一轮先对账，不自动重试同一 generation。
- `/opt/qbittorrent/evictions.jsonl` 为 0600、最多 500 行，保存 operation_id、hash、名称、大小、实际 downloaded、进度、原因和 magnet；不写入公开仓库。`cooldowns` 记录 7 天内不再自动删除同一 hash；升级到该逻辑前已归档的删除会从 `evictions.jsonl` 回填 7 天冷却。外部重新添加本身无法被宿主机拦截，这是当前边界。
- 历史误删的 `69da08fa` 不会被重新添加。

### 水位

以生产 `/` 实际容量为准：健康 `≥max(15 GiB, 30%)`，预警 `<max(10 GiB, 20%)`，硬保留 `max(5 GiB, 15%)`。guard 继续负责暂停/恢复；reaper 只删除低价值未完成项，避免为了“腾空间”删除已完成媒体或冲突文件。

### 安装与观察

```bash
sudo install -m 755 scripts/ops/qb_dead_reaper.py /opt/qbittorrent/
sudo install -m 644 scripts/ops/systemd/qbittorrent-dead-reaper.service /etc/systemd/system/
sudo install -m 644 scripts/ops/systemd/qbittorrent-dead-reaper.timer /etc/systemd/system/
sudo install -m 600 scripts/ops/reaper.env.example /opt/qbittorrent/reaper.env
sudo editor /opt/qbittorrent/reaper.env   # 填 QB_PASS；先保持 DRY_RUN=1
sudo systemctl daemon-reload
sudo systemctl start qbittorrent-dead-reaper.service
sudo tail -n 30 /opt/qbittorrent/reaper.log
```

先看 `would-delete`，再设 `QB_REAPER_DRY_RUN=0`，从小批量 `MAX_DELETIONS_PER_RUN=1` 开始，确认 `evictions.jsonl`、qB 列表和磁盘后再恢复正常 3/轮并启动 timer。2026-12-11 的首个实际批次删除了 `76e47f8f…`（名义 11.54 GB、实际已下载 45.3 MB）。按 iteration-018 的修正口径，它属于“当前 room 不足”的容量淘汰，而不是永久超过 20 GiB 的单任务硬上限；历史记录保留原始 `oversize-no-room` 字符串，新规则使用 `oversize-permanent` / `capacity-blocked-ttl`。记录在 `evictions.jsonl`。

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

工具只接受 `organized=1`、`failed/conflicted/skipped=0` 的任务，并通过 `task_links` 找到**恰好一个**
DONE 的 SCRAPE 父任务：父任务必须与 ORGANIZE 任务有相同的非空 `root_task_id`，且父任务的
`payload.media_file_id` 必须出现在 ORGANIZE 的 `payload.media_file_ids` 中。`organize:<key>` 的 key
后缀只作定位，不当作 library id 或可信身份。父任务数量为 0 或多个、跨 generation、跨媒体文件或父任务
未完成时一律不生成声明并进入 `needs_review`；候选不是恰好一个时进入 `deferred`，不生成声明。`--prune` 只清理配置输出根之下的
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

## 存储与保留策略维护（iteration-067）

`storage_maintenance.py` 统一管理生产机上的 tg-copy 镜像、自动备份集合、暂存文件与只读状态快照。默认 dry-run，只有显式 `--apply` 才删除或创建文件；部署后由 `deploy_app.py` 自动以 `--mode post-deploy --apply` 调用一次（持有同一个 `.deploy.lock`）。

```bash
# 只出计划，不写文件
python3 scripts/ops/storage_maintenance.py \
  --compose /opt/tg-copy/docker-compose.yml \
  --db /opt/tg-copy/data/tgcopy.db \
  --backup-dir /opt/tg-copy/state/backups \
  --data-dir /opt/tg-copy/data --state-dir /opt/tg-copy/state --mode manual

# 受控执行（低峰定时器使用同一命令加 --apply）
python3 scripts/ops/storage_maintenance.py ... --mode daily --apply
```

策略（`storage-policy-067`）：镜像保留当前健康版本 + 1 个已验证回滚版本（2 个唯一 ID）；备份保留最近 3 个已验证完整部署集合，且至少 2 个可恢复集合（不足时先生成并校验）；托管开销软预算 5 GiB，备份 1 GiB，缓存 2 GiB，日志 json-file `max-size=10m`/`max-file=3`；主机可用空间预警 `max(20%, 12 GiB)`、硬门禁 `max(10%, 8 GiB)`，部署准入还需加上镜像解包、下一次 SQLite 快照、WAL 与 512 MiB 余量。不调用全局 `docker image prune`，不使用 `--force`，不删除无 manifest 的旧备份（只在快照中列为待人工确认）。

可信根：`--state-dir`（默认 compose 同级 `state/`，生产 `/opt/tg-copy/state`）必须 root 所有、0750、组为应用数据组；`.deploy.lock`（0640，组只读、无组/其他写）、`storage-state.json`、`storage-audit.json`、`storage-status.json` 与 `backups/` 都由 root 创建并校验 owner/mode/nlink，普通应用无法替换或伪造。应用容器只读挂载该目录，读取 `STORAGE_STATUS_PATH=/state/storage-status.json`，并以 `STORAGE_LOCK_PATH=/state/.deploy.lock` 共享同一把 flock（只读 fd 上取独占锁）；应用自动备份仍写 `data/backups/`，由维护作业作为外部备份统一计入预算与保护，应用内删除返回 409。

状态文件：`state/storage-status.json`（0640，只含白名单计数，无路径/镜像 ID/摘要/密钥）与 `state/storage-audit.json`（最多 30 条 / 5 MiB）。应用只读该快照，经 `GET /api/system/storage-policy` 提供给管理员；应用内没有 Docker socket，也没有删除入口。

### 安装与定时器切换

```bash
sudo install -m 0644 scripts/ops/systemd/tgcopy-storage-maintenance.service /etc/systemd/system/
sudo install -m 0644 scripts/ops/systemd/tgcopy-storage-maintenance.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tgcopy-storage-maintenance.timer
# 旧的镜像/缓存清理定时器由本组件取代，确认新定时器 next run 正常后再停用
sudo systemctl disable --now tg-copy-image-cleanup.timer tg-copy-cache-cleanup.timer
```

生产部署时把 `scripts/ops/storage_maintenance.py` 与更新后的 `deploy_app.py`、`backup_sqlite.py` 放到 `/opt/tg-copy/scripts/`（systemd 单元按该路径编写）。回滚：停用新 timer，恢复旧的 `cleanup-images.sh` / `cleanup-cache.sh` 定时器，删除新单元并 `daemon-reload`；不删除已有备份与镜像。

校验和（部署前核对）：

```
SHA256  scripts/ops/storage_maintenance.py  9d3195b6b6a2598a4143aa3ad861af4a761366b917ab6d7f755cac5fa7261f33
SHA256  scripts/ops/deploy_app.py           91d37e257e7e4bc2d4297da2c1193357529b4e1bd3c90e2bff684552151fa478
SHA256  scripts/ops/storage_ledger.py       a6a46b12e9e444532801ef91eaa5ccf235fdd53c5e099d99df0429823f277043
```

## 存储与保留策略维护（iteration-069：可恢复性证据与有界缓存）

策略版本升到 `storage-policy-069`，备份清单 schema 升到 `tgcopy-backup-set-2`（v1 旧清单只计 `db_verified`）。

- 三级证据：`DB_VERIFY`（SQLite 完整性、迁移版本、计数）→ `MATERIAL_VERIFIED`（数据库 + 密钥副本 + 固定到来源镜像的 compose 副本 + 来源/回滚镜像本机可用，且密钥副本与库内 `accounts.session_enc` 通过 Fernet HMAC 配对）→ `RESTORE_DRILL_VERIFIED`（清单记录的隔离启动演练；CI 不能启动真实镜像，默认 `not_drilled`，不冒充）。只有 `material_verified` 计入“完整可恢复集合”。
- 删除门禁 fail-closed：部署账本缺失/当前镜像与容器不一致/身份标签或版本不匹配/恢复集合来源镜像缺失/扫描不完整时，清空镜像与备份删除计划并关闭破坏性类别。创建新备份后重新扫描并重新过门禁；备份删除循环每一步都重新扫描（不再使用 `verify_hash=False`），删除前校验 inode/mtime/size/dev/uid。无 `--force`、无全局 prune。
- 磁盘账本：`storage_ledger.py` 把 state/data/runtime/logs/backups/cache/部署临时文件/旧根（如 `/opt/tg-copy/backups`）分为 managed / protected_legacy / unknown，逻辑大小与分配大小（`st_blocks×512`、硬链接按 dev/inode 去重）分列；5 GiB 软预算包含受保护旧数据，超预算不等于可回收。`python3 scripts/ops/storage_ledger.py --inventory` 只读输出逐项清单（safe_managed_disposable / protected_required / manual_pending / unknown），不执行删除。
- 缓存治理（`backend/app/library/cache.py`）：`LIBRARY_CACHE_MODE=off|report_only|enforce`（默认 `off`），`LIBRARY_CACHE_HIGH_BYTES`（默认 2 GiB）、`LIBRARY_CACHE_LOW_BYTES`（0 表示高水位 80%）、`LIBRARY_CACHE_TTL_SECONDS`（默认 14 天）。enforce 下写入前按水位/磁盘/inode 准入，超限旁路；LRU + TTL 回收；流出口的活跃读租约（`lease_path`）不被驱逐，全部被占用时停止缓存写入并记录 `all_pinned`；状态写 `data/runtime/library-cache-status.json`，维护作业只读汇总进状态快照。应用单实例锁保证同一数据目录只有一个写进程。
- 状态/API/UI：known_total/budget/ledger、材料已验证/未验证/演练、最新可恢复时间与 RPO、缓存模式/动作/水位/租约/旁路、只读清单汇总；保留策略、数据库已验证、主机恢复集合分列，不再混写“6 / 保留 3”。`deploy_app.py` 在切换镜像前把恢复 compose 固定到上一版完整镜像 ID，可用 `--expected-image-id` 校验候选镜像 sha256。
