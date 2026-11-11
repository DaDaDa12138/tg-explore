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

`capacity.env` 的阈值均为字节：

- `CAPACITY_PAUSE_BYTES=12884901888`（12 GiB）：通过 qB WebAPI 停止下载队列（含 `queuedDL`/`metaDL`）；不暂停 qB 容器。
- `CAPACITY_RESUME_BYTES=21474836480`（20 GiB）：只恢复 guard 自己停止的种子。
- `CAPACITY_CRITICAL_BYTES=8589934592`（8 GiB）：清空一次性读缓存，并暂停 Amane。
- `CAPACITY_RESERVE_BYTES=16106127360`（15 GiB）：为 staging/上传保留的空间。
- `CAPACITY_MAX_STAGED_BYTES=30064771072`（28 GiB）：download + ready + finish + fail 的**实际占用块**上限；qB 未完成种子是稀疏文件，不能按 `st_size` 计算。该上限只限制 qB 新增下载，不阻塞 handoff 出站，否则会形成“qB 暂停 → 完成项无法移出 → staged 永不下降”的死锁。
- `CAPACITY_MAX_SINGLE_BYTES=12884901888`（12 GiB）：单种子上限；超过时停止该种子并告警。

qBittorrent 需要：

```ini
Session\DefaultSavePath=/downloads/
Session\TempPathEnabled=false
Session\StartPaused=false
Session\MaxActiveDownloads=1
Session\MaxActiveTorrents=50
Session\QueueingSystemEnabled=true
Session\Preallocation=false
```

`MaxActiveTorrents` 必须明显大于待处理队列长度。qB 默认只允许 5 个 active torrent；队列超过该值时，
qB 会把多出来的种子置为 stopped/queued，guard 不会把这些“非策略停止”的种子加入恢复队列。
`MaxActiveDownloads=1` 仍负责单下载槽位，`MaxActiveTorrents=50` 只解除 qB 自己的活动种子上限。
guard 不再按 active 数量停止种子；并发只由 qB 控制，避免 guard 和 qB 队列互相 stop/resume 形成抖动。高水位时 guard 一次启动所有自己停止的 hash，qB 按 `MaxActiveDownloads=1` 自行排队。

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

## 状态与告警

- `/run/media-capacity/status.json`：最近一次可用空间、实际暂存字节（`staged`）、逻辑大小（`staged_logical`）、qB/Amane 状态。
- `/opt/media-capacity/state.json`：guard 停止的 hash、Amane 暂停状态和告警去重时间。
- `/opt/media-capacity/alerts.log`：持续告警记录；同时写 systemd journal（`logger -t media-capacity-guard`）。
- `qb_handoff.py` 只移动 qB 状态为 `stoppedUP`/`pausedUP`、有 priority!=0 的媒体文件、实际大小与选中文件大小相差不超过 1 MiB、且 ready 槽位为空的完成项；移动后 qB 记录以 `deleteFiles=false` 删除。
- handoff 只检查 `CAPACITY_RESERVE_BYTES` 的可用空间，不按 `staged` 阻塞；`staged` 是入口限流，不是出站限流。
- ready 中最大单文件小于 `QB_HANDOFF_READY_MIN_BYTES`（默认 50 MiB，与 Amane `min_file_size` 对齐）且超过 `QB_HANDOFF_READY_STALE_SECONDS` 的旧条目，会原子移动到 `QB_READY_STALE_ROOT`，避免 20 MB 假 `.mp4` 这类广告占位永久占用单槽位。`QB_HANDOFF_MIN_MEDIA_BYTES` 仍只用于 qB 完成项的媒体大小下限。
- handoff 在移动前对选中且大于 `QB_HANDOFF_MIN_MEDIA_BYTES` 的视频文件执行 `ffprobe`；没有视频流、容器损坏或探测超时的条目会移动到 `QB_INVALID_ROOT`（默认 `/mnt/qb/invalid`），再以 `deleteFiles=false` 删除 qB 记录，避免坏文件进入 Amane 和 Telegram。`QB_HANDOFF_FFPROBE_TIMEOUT` 默认 60 秒；主机没有 `ffprobe` 时记录日志并放行，不阻塞正常下载。

## 死种回收

`qb_dead_reaper.py` 不是按“种子存在了一小时”删除，而是按**一小时没有任何下载进度**删除。大文件正常下载超过一小时、qB 队列等待、容量 guard 暂停都不应被误判为死种。

默认策略：

- 未完成种子连续 `QB_REAPER_STALL_SECONDS=3600` 秒没有进展，且 `num_seeds=0` 或处于 `stalledDL`/`metaDL`/`forcedMetaDL`/`missingFiles`：删除种子及文件。
- 有 seeds 但连续 `QB_REAPER_HARD_STALL_SECONDS=21600` 秒没有进展：删除。
- `queuedDL`、`checking*`、`moving` 不删除；`stoppedDL`/`pausedDL` 默认跳过，避免误删用户或 guard 暂停的任务。
- 容量 guard 处于 `pause-qb` 时整轮跳过，并重置计时，避免把“策略暂停”当成死种。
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

