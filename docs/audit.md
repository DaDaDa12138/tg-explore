# 源码自审与错误日志跟踪

每一轮审查都能找出问题，说明这个项目离「审完了」还很远。这份文档定的是规矩：怎么审、
怎么确认、怎么留下证据，以及哪些猜想已经被证伪过、不必再怀疑一次。

## 1. 先证伪，再动手

审查出来的「这里有问题」只是一个猜想。改代码之前必须过三道闸门，任何一道过不去，就当猜想
不成立，记进 §5。

1. **能复现**：写一个会失败的测试，或者对着现网跑一条只读查询 / 一个接口，把错误的结果摆出来。
   举不出具体输入和具体错误输出，就不是缺陷。
2. **读调用方的契约**：谁在什么时机调用这段代码、传进来什么、那个字段是不是已经有值。历史上
   多次「缺陷」是没看调用点造成的：`_claim` 的相册兄弟查询看似漏了 `next_attempt_at`，实际
   `_fail` 给同组每一行写的是同一个时间戳，行为等价。
3. **找不变量**：别处是不是已经保证了这件事不可能发生。例如「游标会回退」在 `ingest.enqueue`
   的单调保护下不成立。

复现优先写成测试：测试是可执行的证据，下次改坏了会立刻响。只有现网数据才能证明的（丢账、
重复、超预算），把查询和结果写进提交信息。

## 2. 例行审查清单

按「会花钱、会丢东西、会静默」排序，一轮挑一类，不要一次全看：

| 类别 | 看什么 |
| --- | --- |
| 请求预算 | catch-up 轮询量（`/api/debug/catchup` 的 due/used/hot）、`sources.last_synced_at` 分布、有没有大批没人读的源 |
| 队列与游标 | `_claim` 的顺序、退避中的行会不会被提前认领、`thread_json` 的 `upto/bytes/checks`、`attempts` 语义 |
| 账本与对账 | `dst_msg_ids` 在什么时候写、`busy` 轮只判删除、`missing/foreign` 的口径 |
| 媒体与续传 | `.map` 与 `.parts` 两个位图不能混用、短读、fd 泄漏、`RESUME_FREE_FACTOR` 余量 |
| 过滤 | floor 与 cap 分离（门槛是品味，cap 是预算）、广告弱证据只对短消息累计 |
| RSS | 双时钟保留、ETag 由内容决定、媒体代理的 Range 与尾片 |
| 日志与磁盘 | `data/logs/tgcopy.log`、分类占用、备份完整性 |
| 多账号 | 每条查询是否带 `account_id`、worker / 限速器 / 媒体目录是否按账号隔离 |

## 3. 错误日志跟踪

- 落盘位置：`{DATA_DIR}/logs/tgcopy.log`（2 MB × 5 轮转，容器重建不丢）。
- 每次部署后：`docker exec tg-copy sh -c "grep -c 'ERROR\|Traceback' /data/logs/tgcopy.log"` 必须是 0。
- 每天：跑一次 `scripts/audit.py`（§4），它顺带读最后 24 小时的日志。
- 传输层的 `Server closed the connection` 不算 WARNING：它由 `app/obs/logfilter.py` 过滤并计数，
  维护循环每小时汇总一行 `transport: N socket warning(s) suppressed`。所以日志里的 WARNING
  应该每一条都能对上具体缺陷。
- 值得盯的形状：同一行 WARNING 反复出现（某条路径在死循环重试）、`FloodWait` 频率上升
  （请求预算被吃掉）、`resuming at` 长时间停在同一百分比（续传卡住）、`thread ... stopped after`
  频繁出现（预算打满，规则该调了）。

## 4. 工具：scripts/audit.py

只读：不写库、不发 Telegram 请求，可以直接对着运行中的容器跑。

```bash
docker exec -i tg-copy python - < scripts/audit.py     # 现网（读 DATA_DIR）
.venv/bin/python scripts/audit.py --data ./data        # 本地
.venv/bin/python scripts/audit.py --json --hours 6     # 机器可读
```

24 项检查：卡在 sending、远未来 pending、重复发送、孤儿投递、负流量、孤儿 RSS 条目/媒体、
启用订阅没有频道、发送行没有消息 id、账本里不是消息 id、发到本账号不拥有的频道、
单帖预算被少记、连续发送数小时却没对账过的目标、对账发现消息被删、跨账号规则/分组、
到期却没人处理的 pending 行、队列等待、账号状态、RSS 行指向的文件是否还在、
仓库里有没有没人指向的旧文件（超过 1 小时宽限）、
日志里的 ERROR / WARNING / FloodWait。任一失败退出码为 1，所以能挂 cron 留痕（不推送）：

```cron
17 4 * * * root docker exec -i tg-copy python - < /usr/local/bin/tgcopy-audit.py >> /var/log/tgcopy-audit.log 2>&1
```

其中「发送行没有消息 id」「账本里不是消息 id」「发到本账号不拥有的频道」「单帖预算」
只判 `sent_at >= 2026-10-31` 的行（脚本里的 `CUTOVER`）：账本按批写回、预算计入失败尝试、
改目标时搬队列都是那天上线的，更早的行是历史，永远会失败。

「连续发送数小时却没对账过」（`AUDIT_STALE_HOURS = 6`）判的是对账循环是否还活着：目标频道
已经有 6 小时以上的发送记录、却没有任何一次 `last_audit_at`，说明 `_audit_loop` 停了。
「对账发现消息被删」直接读 `destinations.audit_json` 的 `missing_count`，把界面上的徽章搬进
每天一份的日志里。

「到期却没人处理」（`_stalled_rows`）判的是 worker 是否还活着：`pending`、已到期
（`coalesce(next_attempt_at, received_at) <= now`）、规则启用、账号 online 且不在 FloodWait、
入库超过 2 小时。这是会失败的一项，而下面那行「队列等待」只报数字——一条大评论帖合法地占着队首，
不能算故障；而一条到期的行干等两小时，只可能是 worker 停了或者规则被悄悄停用。`origin='backfill'`
的行被刻意饿着（见 §4.1），不计入。

## 5. 已证伪的猜想

记下来，避免下一轮再怀疑一次。每条都带当时的证据：

| 猜想 | 结论 | 证据 |
| --- | --- | --- |
| `Channel.restricted` 可以当门禁 | 不成立 | 148 个 restricted 频道里 125 个照常可读；按它跳过误停 132 个来源，已回退 |
| 相册兄弟行会被提前认领 | 不成立 | `_fail` 给同组每一行写同一个 `next_attempt_at`，实际同步 |
| 上传是吞吐瓶颈，加闸门能提速 | 不成立 | 仪表显示 uploaders idle 96.6%，瓶颈在下载 |
| 1 MB 分片比 512 KB 快 | 不成立 | Telegram 只接受 4096 的 2 的幂次倍，其余回 `LimitInvalidError` |
| 会员下载闸门 64 比 32 好 | 不成立 | 实测 2.6–4.1 MB/s vs 15.7–17 MB/s |
| 提高并发能救非会员账号 | 不成立 | 账号级限流，1.37 MB/s 不随流数变化 |
| 宿主机网卡吞吐可以横向比较 | 不成立 | 同配置两次测到 14.77 / 4.86 MB/s，取决于在飞文件数 |
| 项目外流量 = 宿主总量 − 项目量 | 不成立 | 含校准 offset，界面曾显示 9 TB |
| `Message.photo` 为空就是没有附件 | 不成立 | 链接预览也给 `MessageMediaWebPage` |
| ETag 用 `feed.updated_at` | 不成立 | 每次抓取都 `fetch_count+1`，永不 304 |
| `FLOOD_WAIT` 累加 `attempts` 会把可恢复行判失败 | 不成立 | `_fail` 的 `failure.flood_seconds` 分支先写 `PENDING` 并 `return`，根本走不到 `attempts >= limit` 的判死分支；`ENDLESS_RETRY_CODES` 只额外保护 `DOWNLOAD_THROTTLED` |
| 关闭 Telethon 自带 catch-up 会永久漏消息 | 不成立 | 应用 `_catchup_loop` 每 `CATCHUP_INTERVAL` 扫窗口并处理 `UpdateChannelTooLong`；最坏情况是重启后晚 60 秒补历史，不是丢消息 |

## 6. 已知残留（取舍或配置，不是缺陷）

- 评论帖只在发帖后约 35 分钟（1200 s + 900 s 补看一次）内补看评论区，更晚出现的评论不会进来。
- 规则 6 的 `auto_reupload` 是关的：禁转发频道的帖子记 `PROTECTED` 跳过（打开就发，但流量翻倍）。
- 2026-10-31 之前的评论帖行没有账本、预算少记（历史，`CUTOVER` 之外）。
- 断点续传已有实证：11-01 21:51 重启后 (8).mp4 打出 `1923 of 2351 parts are already on disk`，93.4 秒搬完 1.1 GB（dc4 上从头下要约 190 秒）。
- 相册被打断后重启，会把该相册里**已经上传完的文件重下一遍**（11-01 21:51 实证：(6).mp4 1.1 GB 在
  21:47 上传完、21:54 又从 0 下了一遍），因为分片在上传成功那一刻就被删掉（`_forget`），而相册是
  一条消息、必须整批就位才能发。相册消息本身不会重复，代价只是流量；要消掉得把分片留到相册发出为止
  （三个 1.1 GB 文件就是 3.3 GB 磁盘）。
- 机房 pacer 冷启动（容器重启、账号档位变化）仍要付 1–3 次拒绝当探针代价：`DC_PACER_START=12`
  开局，没被拒过时按自身的一半探路，DC4 第一次探过 12 的速率是 18，被拒后落到 12.6，再按"墙×0.9"
  二分上去。11-02 18:27 那次是 3 次：`18.0 -> 12.6`、`14.4 -> 10.1`、`13.0 -> 9.1`——当天的墙只有
  13（10-31 是 16，墙本身会移动），最后收敛到 11.7，那个 1.1 GB 文件 207.9 秒搬完（5.52 MB/s，
  正好是 DC4 的带宽天花板），`self-wait` 只有 37 秒。翻倍那一版要付 7 次（11-01 21:47：12 → 24 → 48
  → 64，然后 `64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8 -> 8.0`，90 秒内 7 张罚单），所以改成一半。
  要彻底消掉它得把学到的墙持久化，而 `Sender` 没有 DB 句柄；何况墙会移动（16 → 13），存下来的
  值第二天就是错的，所以没有再往那个方向走。重启后前 30 秒没有 DC4 文件就不付这个代价。
- 关闭 Telethon 自带 catch-up 后，容器重启到应用 `_catchup_loop` 首轮之间最多有 60 秒不补历史。
  这是有意的取舍：换掉的是 Telethon 对每个频道无节流的 `getChannelDifference`（2026-11-05 08:05
  4 秒内 29 条 FloodWait）。实时事件仍然即时到达，只有「断线期间漏掉的历史」晚一个间隔。
- 会话半死（TCP 活着、MTProto 不回话）现在由 `PacedClient` 的 60 秒请求期限兜住，
  代价是最坏情况下一个分片要等 60 秒才重试，重建会话期间该账号的其余请求也会一起超时一次。
  11-02 五次（02:05、03:16、10:13、16:05、18:27）都是先一条 `Server resent the older message ... ignoring`
  （Telethon 丢掉重复消息、也不回 ack，服务端会继续重发），60 秒后期限兜住，重连后 1–2 秒续上，
  合计一天损失约 5 分钟。16:05 那次是 `GetHistoryRequest`（补看历史），不是取文件，说明期限覆盖的不只是下载。
  要更快只能缩短期限（正常分片 0.3–1.5 秒），代价是慢链路上误杀正常请求。
- Telegram 的惩罚不只是 FloodWait，也可能是**静默降速**。11-02 10:19–11:20 DC5 每个请求
  从 0.45 秒变成 1.5 秒（每个流 0.34 MB/s，16 条流合计 5 MB/s，此前同一账号同机房 15.5 MB/s），
  `pacer` 等待只有 0–3 秒、`gate` 0 秒、没有任何 FloodWait，宿主机到外网仍有 35–76 MB/s。
  它紧跟在 10:11:47 那条 `download dc5 pacing backed off: 64.0 -> 44.8` 和 10:14:47 的会话重建之后，
  11:20 DC5 没文件了才结束（之后没有 DC5 文件，未能验证恢复曲线）。判断：这是 Telegram 侧的
  按账号限速，我们这边没有可以"修"的东西；能做的只是别把 `dc rate` 当唯一解释——
  看 `at`/`net` 与 `pacer` 的对比就知道瓶颈在服务端还是在我们的 pacer 上。

## 7. 一轮审查的收尾

1. 每一处修复都有测试（或提交信息里的现网证据）。
2. `pytest` + `ruff` + `tsc` + `eslint` 全绿。
3. 更新 `docs/architecture.md` 里被改动的那一段，别让文档和代码分叉。
4. 构建、部署、现网复核：`scripts/audit.py` 全过、日志 0 ERROR。
5. 结论汇报时写清「修了什么、证据是什么、还剩什么」。