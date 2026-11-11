# 架构

> 最近一次全量审查（前端架构、前后端契约、死代码、逻辑错误、工程化）见
> [review-2026-11.md](review-2026-11.md)：含证据行号、外部依据与本轮已修/待修清单。

## 1. 总体结构

单进程 asyncio 应用，FastAPI 提供 HTTP/WebSocket，Telethon 负责 Telegram 侧，
SQLite（WAL）同时充当配置库与任务队列。

```
┌──────────────────────────── Web (React SPA) ────────────────────────────┐
│  登录 / 账号 / 分组 / 目标 / 规则 / 投递记录 / 实时事件流                  │
└───────────────┬─────────────────────────────────────────┬───────────────┘
                │ REST /api/*（Cookie + CSRF）             │ WS /ws/events
┌───────────────▼─────────────────────────────────────────▼───────────────┐
│ FastAPI                                                                  │
│  ├─ api/routes_auth      管理员登录、会话 Cookie                          │
│  ├─ api/routes_accounts  Telegram 登录状态机、账号健康                    │
│  ├─ api/routes_folders   分组枚举、频道同步、加入频道                     │
│  ├─ api/routes_destinations 目标频道（选择 / 新建）                       │
│  ├─ api/routes_routes    转发规则 CRUD、补历史                            │
│  ├─ api/routes_stats     队列统计、投递记录、重试                          │
│  ├─ api/routes_settings  代理配置、连通性测速、只读调参                     │
│  ├─ api/routes_backfills 补历史任务进度与取消                              │
│  ├─ api/routes_system    系统信息、在线下载 SQLite 备份                     │
│  ├─ api/routes_debug     消息查看、字节比对、任务栈（诊断）                 │
│  └─ api/ws               事件广播                                         │
├──────────────────────────────────────────────────────────────────────────┤
│ RuntimeManager  ── 每个账号一个 AccountRuntime                            │
│   AccountRuntime                                                          │
│     ├─ TelegramClient（StringSession，加密存储）                          │
│     ├─ Ingestor          事件 → 过滤 → 去重 → 落库为 deliveries           │
│     ├─ CatchUpPoller     每 60s 差量补齐                                  │
│     ├─ DeliveryWorker×N  每条规则一个串行 worker                          │
│     ├─ Sender            forward / copy / reupload 降级                   │
│     ├─ RateLimiter       目标级 + 账号级限速                              │
│     ├─ Watchdog          30s 连接检查、10min get_me 会话体检               │
│     └─ FloodLoop         冷却到期自动恢复 online                          │
└──────────────────────────────────────────────────────────────────────────┘
```

## 2. 数据模型

| 表 | 作用 | 关键约束 |
| --- | --- | --- |
| `admin_users` | 管理员（argon2 哈希） | `username` 唯一 |
| `accounts` | Telegram 账号、加密会话、健康状态 | `phone` 唯一 |
| `folders` | 从 Telegram 同步来的分组 | `(account_id, folder_id)` 唯一 |
| `folder_sources` | 分组 ↔ 频道 多对多 | `(folder_id, source_id)` 唯一 |
| `sources` | 源频道（含 access_hash、noforwards、游标） | `(account_id, channel_id)` 唯一 |
| `destinations` | 目标频道（含发帖权限、慢速模式） | `(account_id, channel_id)` 唯一 |
| `routes` | 转发规则：来源 → 目标 + 模式 + 过滤 | 索引 `(account_id, destination_id, enabled)` |
| `deliveries` | **任务队列**：一条源消息 × 一条规则 | `UNIQUE(route_id, src_channel_id, src_msg_id)` |
| `dedupe` | 内容指纹去重 | `UNIQUE(account_id, fingerprint)` |
| `app_settings` | 运行时配置（代理等），值为 JSON | `key` 主键 |
| `backfill_jobs` | 补历史任务（running / finished / failed / cancelled + 进度） | — |
| `traffic_buckets` | 流量小时桶：`(account_id, route_id, bucket)` → 下载/上传字节 | `UNIQUE(account_id, route_id, bucket)`；**故意不建外键**，删账号或规则后历史桶仍保留 |
| `host_samples` | 宿主机网卡累计计数样本（`rx_bytes`/`tx_bytes` + 到达时算好的差值） | 索引 `taken_at` |

两个后加的列值得单独说明：`accounts.paused` 让一个账号「断开接收但保留规则与会话」
（worker 不 claim、补偿不发请求，恢复后自动接着跑）；`deliveries.media_kind` 在入队时从根消息抄下
photo/video/document/audio/album/text，投递列表画媒体图标时不必再回头问 Telegram；
`deliveries.down_bytes` / `up_bytes` 记这一条投递实际搬运的字节，投递详情与「按规则流量」都由它汇总。

运行日志不入库：`obs/logbuffer.py` 保留最近 500 条在内存环形缓冲里，供诊断页按级别筛选
（写库会让每次 `log.info` 都多一次事务，热路径上代价太高）；同时由 `obs/logfile.py` 写一份到
`data/logs/tgcopy.log`（§8.5），因为容器一重建，`docker logs` 就什么都不剩了。

### 2.1 时间戳契约

数据库里所有时间都是 **naive UTC**（`utils.now()` 去掉 tzinfo，SQLite 没有时区类型），
出站一律经 `utils.utc_iso()` 转成带 `Z` 的字符串。这条规则以前只覆盖一半端点
（26 处直接 `.isoformat()` 漏了时区），前端只好在 `lib/format.ts` 里补 `Z` 兜底；
现在 `backend/tests/test_api_contract.py` 会遍历 17 个 GET 端点，断言任何 ISO 形状的字符串
都以 `Z` 结尾，新端点写漏了测试就红。`routes_traffic.py` 里两处 `offset_cycle` 字符串
是内部比较用的，不进响应体。

`deliveries` 是整套系统的核心，它同时承担三个职责：幂等键、队列、审计记录。

```
status: pending → sending → sent
                    └──→ failed（fatal 或超过最大重试次数）
                    └──→ pending（可重试，带 next_attempt_at 退避）
         pending → skipped（源消息已删除 / 被过滤）
```

## 3. 消息流转

### 3.1 实时路径

```
Telegram ──NewMessage──▶ AccountRuntime._on_new_message
                          ├─ 忽略自己发的消息（out=True）与 service message
                          ├─ 频道不在 sources 里 → 丢弃
                          ├─ 有 grouped_id → 进相册缓冲，静默 1.2s 后整组下发
                          └─ 否则立即 _dispatch
_dispatch ──▶ Ingestor.enqueue
                ├─ 找匹配的 routes（source 级优先于 folder 级）
                ├─ 过滤（关键词 / 黑名单 / 最短长度）
                ├─ 内容指纹去重（dedupe 表，7 天窗口，**只拦跨频道重复**：
                │   同一频道再发一次同样的文件算新消息，不拦）
                ├─ 插入 deliveries（UNIQUE 冲突即视为重复）
                └─ 推进 sources.last_msg_id
             ──▶ wake_workers() 唤醒目标 worker
```

### 3.2 补偿路径

每 `CATCHUP_INTERVAL`（默认 60s）对每个源执行：

```python
async for msg in client.iter_messages(peer, min_id=source.last_msg_id,
                                      reverse=True, limit=CATCHUP_BATCH):
    batch.append(msg)
```

`reverse=True` + `min_id` 表示“取 id 大于游标的、按 id 升序”，一次最多 500 条，
下一轮继续。因为入队是幂等的，重复扫描不会产生重复投递。

每次轮询都是一次 history 请求，所以**一轮只轮询窗口内的 `CATCHUP_SOURCES_PER_ROUND`（默认 60）
个来源**（`_catchup_window`）：来源只有十几个时等于全量扫描，几百个时把请求分摊到多轮。没有这个
窗口时，一个有 477 个来源的账号每分钟发 477 次 history 请求，换来的是每分钟一次的 28 秒 `FloodWait`。

**窗口按「这个频道有多值得问」分三档**。账号关注的频道数和管理员真正在复制/订阅的频道数完全是
两件事：实测账号 2 有 454 个启用来源，其中 **440 个没有任何启用规则或订阅在读**（一个分组就
贡献了 422 个频道）。`reload_sources()` 用一次查询算出 `used`（启用规则的 `source_id` 或所属分组、
启用订阅的频道）。但只分 used / idle 两档还不够：实测整机**每小时约 4000 次 `GetHistory`**，而 24
小时只有 530 条投递，等于 **150–370 次请求换一条有效消息**——其中绝大多数是「有人在读、但那个频道
本来就没在更新」的安静频道。live 事件已经把新消息在一秒内送到，补偿只是漏事件的网，所以：

| 档 | 条件 | 节奏 |
| --- | --- | --- |
| 热 | `used` 且 `hot_until > now`（最近 `CATCHUP_HOT_WINDOW`＝3600s 内产出过一条真正入队的消息） | 每轮（60s） |
| 冷 | `used` 但已安静 | `CATCHUP_COLD_INTERVAL`＝900s |
| 空闲 | 没有任何启用规则/订阅在读 | `CATCHUP_IDLE_INTERVAL`＝3600s |

同一档里的到期时间再按频道 id 做 ±25% 的**确定性抖动**（`_spread`）：一个分组是一次性扫进来的，
这些频道会在同一秒被盖戳、又在同一秒到期，实测账号 1 就是每 15 分钟一次性问 12 个，而一轮里
12 个 `GetHistory` 正是换来 FloodWait 的形状。用 id 派生而不是随机数，重载配置不会打乱节奏。

**重启不等于全量扫描**。容器刚起来时 `self.sources` 是空的，所有频道都算「从没问过」，454 个来源
会在头八分钟里以每轮 60 个的速度被扫一遍——实测这波扫尾当场换来一次 9 秒 `FloodWait`。现在
`reload_sources()` 在首次装载时给「没人读」的频道直接盖戳（`polled_at = now`），它们的下一次询问
自然落在 45–75 分钟后的抖动窗口里；`used` 的频道仍然留 0，重启后的第一轮就去补断线期间漏掉的
消息。

排序键是 `(档位, polled_at)`——同一档里最久没问的先问，这本身就是公平轮转，所以原来那个
`_catchup_cursor` 环形指针已经删掉。窗口小于到期集合时，没轮到的频道下一轮自然排在最前面。
`hot_until` 只在 `ingestor.enqueue()` 真的产出待发行时打（`_dispatch`），被广告/清晰度过滤掉的
频道不会因为「发得多」而买到更快的节奏。`polled_at`/`hot_until` 跨 reload 保留，改一条规则不会
让所有安静频道同时变成「到期」；连接看门狗重连成功后会把 `polled_at` 全部清零，补上断线期间漏掉的
事件。按这个分档，账号 2 的请求量从约 4000 次/小时降到约 1000 次/小时。

**每个安静频道的「我碰过它」不再各写一次事务**。`_touch_source()` 以前对每个安静来源单独开一个
写事务（`UPDATE sources SET last_synced_at`），一轮六十个静默频道就是每分钟 60 次事务、约
86k 次/天，全部排队等那把全局单写者锁——而投递队列也在等同一把锁。现在它只改内存里的
`SourceRef` 并把 id 记进 `_touched`，轮末由 `flush_touched()` 用**一条** `UPDATE ... WHERE id IN (...)`
写回。

补偿请求有**自己的节奏器**：一轮窗口如果整批发出去，就是几秒内六十个 `GetHistory`，
正好是换来 FloodWait 的形状。现在每个来源在请求前先 `await self._pace()`，等的是
`AccountRuntime.history_pacer`（`CATCHUP_RATE`，默认 8 req/s），六十个请求摊平到七秒左右。
它以前借下载侧的 `RequestPacer`，等于让历史扫描和正在跑满带宽的传输抢同一个预算。

**投递路径的读也吃同一个节奏器**。补偿扫描不是唯一的 `GetHistory` 来源：一条投递要读源消息（worker 的
`get_messages`）、帖子的相册（`_album_messages`）、讨论组（`GetDiscussionMessageRequest`）和评论的每一页
（`GetRepliesRequest`）。补历史时这些请求按队列速度连续发出——两百条待发行就是两百个 GetHistory 挤在
几分钟里，形状和当初那个「六十个请求一秒内发完」完全一样。现在 `Sender` 接一个 `pace_history` 回调
（`AccountRuntime.pace_history`），四处读之前各取一个名额。它只做间隔、不等 FloodWait 窗口：一条投递不会
因为历史侧正在退避而卡住，取不到名额也只是一次 1/8 秒的等待。

**历史限流不再停传输**（这是 8 小时样本里最贵的一处）。`GetHistory` 吃到 FloodWait 时现在走
`note_history_flood()`：只把 `history_until` 往后推、让历史节奏器降档，**不写
`Account.flood_until`、不改账号状态、不发事件**——因为账号行是每个 worker claim 之前都要查的，
写在那里等于让一次历史请求把整台机器上正在跑的 15 MB/s 上传一起停掉。实测那 8 小时里 89 次
FloodWait 有 61 次来自 catch-up，且几乎都发生在没有任何文件在动的时段。历史窗口到期前
`catchup_source()` 直接返回 0、`_catchup_loop` 用 `_await_history` 等它（最多 45 秒）而不是整轮跳过；
传输侧的 `_await_throttle` 完全不受影响。

窗口的游标**按实际完成的来源数前进**（只数 used 频道），而不是按窗口宽度。原先一轮跑到一半吃到限流，后面的来源
被直接跳过，游标却已经走完整窗——477 个来源要等 8 轮（约 8 分钟）才会回头看，实测有
436/477 个来源的 `last_synced_at` 超过 30 分钟没动。现在一旦 `throttled_for() > 0` 就结束本轮、
把游标停在断点上，下一轮从这里接着扫。

**能区分「频道安静」和「游标卡住」**是这套东西能维护的前提，所以补了两列：
`sources.head_msg_id` 来自分组同步时顺手读到的 `dialog.top_message`（零额外请求），
`head_msg_id - last_msg_id` 就是落后条数，接口以 `lag` 返回、频道列表上显示「落后 N」；
`last_synced_at` 改为**每次触达服务器就写**（不只是有新消息时），否则一个安静的频道和一个
死掉的频道在数据库里长得一模一样。`GET /api/debug/catchup` 把游标位置、当前限流剩余秒数、
两个方向节奏器的速率和落后最多的五个来源一起打出来，排查时不用再猜。

**读不到历史的来源**（`sources.unreadable`）是另一类死源：实体能解析、`dialog.top_message`
有值，但历史请求一条消息都不给，于是游标永远停在 0、`lag` 越滚越大，看起来像严重积压
（实测账号 2 有 24 个这样的来源，最大的显示「落后 56273」，其中包括与成人内容无关的
「Linux.do 热门话题」）。判据不能只看标记——先按 Telegram 自己的 `Channel.restricted`（年龄分级）
做了一版，结果账号 2 有 148 个来源带着这个标记，其中 **125 个照常投递**，按它跳过等于把 125 个
正常来源停掉。所以 `restricted` 只作为信息字段保留，真正的判据是**探针**：当一批历史为空而
`head_msg_id > last_msg_id` 时，补一次 `get_messages(limit=1)`——

- 返回空 → `unreadable=1`，`last_error` 写明原因，之后按 `CATCHUP_UNREADABLE_RETRY`（默认 900s）
  重试，而不是每轮都占一个窗口位置；
- 返回的最新消息 id 仍在游标之后 → 只有头部可读、区间读不到，同样标记 `unreadable`，
  **绝不把游标跳到头部**（那会跳过只是被暂时隐藏的消息，实时更新会自己把游标推上去）；
- 返回的最新消息 id 不高于游标 → 头部过期（中间的帖子被删了），用这个实测值修正 `head_msg_id`。

安静的频道永远不会触发探针（`head == cursor` 时不需要），所以代价只有死源每 15 分钟一次请求。
频道列表对这类来源显示「无法读取」而不是「落后 N」；`GET /api/debug/channel` 也直接返回
`latest`（同一次探针）、`history_error`、`banned_from_viewing` 与 `restriction_reason`，
方便现场判断是年龄分级、地区限制还是频道被 Telegram 封禁。

**Telegram 为什么不给内容**（`sources.block_reason`）：死源到底是「年龄分级」「地区限制」还是
「频道违反规则被封」从外面看不出来，但 dialog 列表里的 `Channel.restriction_reason` 已经带着
Telegram 自己的一句话（例如 "This channel can't be displayed because it violated Telegram's Terms
of Service."）。分组同步时顺手抄进 `sources.block_reason`（零请求），前端在「无法读取」徽章的
tooltip 里原样显示，恢复读取时清空。
`POST /api/accounts/{id}/sensitive-content` 仍保留：它调用
`account.setContentSettings(sensitive_enabled=True)` 打开账号开关，并把该账号的 `unreadable`
清掉让它们立刻重新探测——但这不是证明过的解法（账号 2 开关本来就是开的，仍有 24 个死源），
所以文案只说「可能是原因之一」。

新来源的**基线**尽量不花请求：分组同步时读到的 dialog 列表本身带着每个频道的最新消息 id
（`dialog.dialog.top_message`），`sync_folder` 直接用它把 `sources.last_msg_id` 写好并置
`baselined=1`，省掉每频道一次 `get_messages(limit=1)`。只有拿不到 top（例如共享分组里
尚未加入的频道）时才退回补偿循环里的一次性基线请求。

另外监听 `UpdateChannelTooLong`：Telegram 在客户端落后太多时会发这个更新而不是逐条消息，
收到就立即对该频道执行一次 catchup。

**Telethon 自带的 `catch_up` 是关闭的。** `build_client()` 的 `catch_up` 默认 `False`，
`runtime.py` 启动账号时也显式传 `False`：Telethon 的 `catch_up()` 只是把 `UpdatesTooLong`
放进更新队列，随后 `_update_loop` 会对每个 channel 紧循环调用 `getChannelDifference`，没有节流。
生产日志 2026-11-05 08:05 在 4 秒内对 29 个频道打出 `FloodWaitError`，正是这条路径。
应用自己的 `_catchup_loop` 已按 `CATCHUP_INTERVAL` 补偿并处理 `UpdateChannelTooLong`，
关掉它后重启最多晚 60 秒补历史，换掉的是无节流的请求风暴。

### 3.2.1 分组成员刷新

每 `FOLDER_SYNC_INTERVAL`（默认 1800s）重新读取一次分组（`messages.GetDialogFilters` +
`messages.GetDialogs(folder=...)`）。往分组里新加的频道会被写入 `sources` 并立即纳入
实时监听与补偿扫描——不需要用户再点一次「同步分组」。频道被移出分组时，对应的
`folder_sources` 链接会被删除，规则随之不再覆盖它（已入队的历史投递不受影响）。

同一套逻辑用在目标频道上（`DESTINATION_SYNC_INTERVAL`，默认 600s 扫一次 `iter_dialogs`）。
它以前对**每个**可发帖频道都写一次 `last_synced_at`，83 个目标频道等于每五分钟 83 条 UPDATE
（约 24k 条/天），全部走单写者锁、全部是没变化的行。现在只有字段真的变了（标题、用户名、
发帖权限、`last_error`）才写，另外每小时无条件重写一次时间戳，界面上的「上次同步」仍然新鲜。

两个定时扫描在启动后都先等一会儿（目标频道 30s、分组 60s，且不超过各自间隔的一半）：容器刚起来
时补偿扫描正在补断线期间漏掉的消息，一次 `GetDialogs` 分页扫描挤进同一秒就换来一次 18 秒
`FloodWait`——那是账号级冷却，会把正在跑的传输一起停掉。分页扫描本身也会被 Telegram 抽风打断
（2026-11-01 08:00 一条 `RpcCallFailError ... (caused by GetDialogsRequest)`）：一页失败整轮扫描就作废，
新频道会隐身一个完整间隔，所以 `sync_destinations()` 失败时返回 `failed: 1`，循环改用 120 秒重试而不是等 600 秒。

两者的间隔在 2026-10-31 从 900/300 秒放宽到 **1800/600 秒**：补偿扫描降下来之后，这两次全量翻页
成了第二大请求来源（454 个来源的账号上约 3000 次/天），放宽一半就省一半，代价只是新频道最晚
10 分钟、分组变化最晚 30 分钟才被发现。

### 3.2.2 广告营销信息过滤

来源分组里总有几类频道是靠卖东西活着的：赌场镜像（一条消息里四个域名 + 博彩话术）、
只发一个别的频道链接的引流号、"资源搜索群 / 暗网" 的机器人漏斗。这些内容按主题识别不可靠，
按**形状**识别则很稳：一条正常帖子不会同时要你去四个不同域名、不会整条只有一个 `t.me` 链接、
不会用表情墙围住一串网址。

规则在 `backend/app/pipeline/spam.py`，每条命中加分，达到 `AD_SCORE = 4` 才丢弃：

| 命中 | 分值 | 说明 |
| --- | --- | --- |
| 博彩用语 | 3 | 博彩、娱乐城、百家乐、返水、真人视讯、pg电子… |
| 博彩品牌话术 | 2 | 信誉至上、实力派、老品牌、USDT平台、返水无上限… |
| 收益承诺 | 3 | 日赚、躺赚、稳赚、带单、导师、内部消息… |
| 引流话术 | 2/条，封顶 4 | 资源搜索群、暗网、点击开始使用、加微信、进群、免费领取…（短消息按整张表计分；长消息只认其中「没人会随手写」的八个：资源搜索群、搜索群、暗网、备用网址、永久地址、防失联、点击开始使用、获取资源） |
| 售卖话术 | 2/条，封顶 4 | 免税烟、云霄烟、一条起发、当天下单、物流单号、批发价、招代理…（≥2 条才计分，长消息也算：这不是主题词，是柜台） |
| 频道邀请链接 | 3 / 4 | `t.me/+hash`、`t.me/joinchat/…` 一个 3 分、两个及以上 4 分。正常帖子链接到某条消息，广告链接到一扇门 |
| 招揽话术 | 1/条，封顶 2 | 私聊、客服、代理、招商、上车、欢迎关注、频道置顶——技术贴和新闻里也会出现，所以只算半分且单独凑不满（只在短消息里计分） |
| 多域名 | 2 | 同一条消息里 ≥2 个不同域名（`t.me` 不算） |
| 只有频道链接 | 4 | 去掉链接后正文不足 15 字，且含 `t.me` 链接 |
| 只有链接 | 2 | 同上但不含 `t.me`（单独一个新闻链接仍会放过） |
| 表情刷屏 | 2 | 长度 ≥40 且表情占比 ≥25%（只在短消息里计分） |
| 自定义表情刷屏 | 1 | 实体数 ≥15（一条消息挂 126 个 emoji 实体是博彩广告的典型形状；只在短消息里计分） |

设计取向是**宁可漏一条广告，不可错杀一条内容**：任何一个弱信号单独出现都不够
（一条提到「赌场」的新闻只拿 3 分，照常转发），因此阈值可以保持很低而不误伤。
实测样本里被拦下的只有博彩镜像与引流帖，带链接的新闻、VPN 赞助帖都保留。
「招揽话术」这一类是踩过坑才拆出来的：`私聊` 曾与 `资源搜索群` 同权，于是
`BetterForward: 基于 Telegram 话题的多管理员私聊转发机器人` 这种功能说明被两条弱词凑成 4 分拦下。

**弱证据只在短消息里算数**（`AD_LONG_TEXT = 300`）：引流话术、招揽话术、表情刷屏、自定义表情刷屏
都只在正文不超过 300 字时计分，更长的帖子只认硬信号（博彩用语、品牌话术、收益承诺、售卖话术、
频道邀请链接、多域名、只有链接）——一条长文里的同一个词是普通叙述，不是招揽。
但「资源搜索群 / 备用网址 / 防失联」这类词不属于普通叙述（`HARD_FUNNEL`），长消息里照样计分：
一条 300 多字的 `本频道专用搜索群 … 点我跳转加入搜索群 …` 就是这样漏出去的——按短消息算 4 分，
按长消息算 0 分，而它确实转发到了目标频道。这条也是踩坑加上的：`#XMoney` 的信用卡
实测长文里写了一句「想上车的朋友可以先看看条款」，被 `引流话术 + 自定义表情刷屏` 判 5 分拦下；
一条 62 字的 cosplay 图集 `[89P-157MB] … 上车` 被判 4 分。`上车` 同时从「引流话术」降到
「招揽话术」（1 分），因为它在中文优惠/技术内容里是很普通的说法。

过滤发生在**入队之前**（`Ingestor.enqueue`），判据只看帖子的根消息——相册的正文在根消息上，
丢掉根就等于丢掉整帖，不会留下半个相册。被拦下的消息**不留白**：写入一行
`status=skipped`、`error="AD: 博彩用语 + 多域名"` 的投递记录，界面显示「拦截广告」，
鼠标悬停能看到命中的规则。这样「这条为什么没转」永远有答案。

开关有两层：部署级 `AD_FILTER`（默认开），规则级 `filter_json.block_ads=false` 单独关掉某条规则
（界面在「内容过滤」页签里，只有一个「拦截广告营销信息」开关）。上线前可以先试跑：
`GET /api/debug/spam?route_id=N&limit=30` 把该规则最近 30 条已投递消息重新读回来打分，
返回会被拦下的条目、命中的规则和正文——用真实流量判断规则集，而不是等转发出去才发现误杀。
每次读取间隔 200ms，30 条约 10 秒。

**评论区的图集也过一遍**：`send_thread` 在挑要转发的评论时，对每条带媒体的评论调同一个
`spam.classify()`（`Sender.ad_filter` 是部署级开关，规则级仍看 `filter_json.block_ads`），
命中的评论不转发、只记一条 `thread %s: … and %s advertising comment(s) were skipped` 的 INFO。
评论区正是卖东西的地方：一条图片配一段「本频道专用搜索群 / 加微信」的说明，图片本身看着像内容，
只有文案能说明它是什么。

已知边界：跨频道重复投放的同一段广告文案不做文本去重，只按上面的形状规则判断；
入队时被拦下的帖子不会因为规则后来关掉过滤而补发（要补就重新入队）。

### 3.2.3 视频质量下限

来源分组里有大量三秒预告、480×270 的样片和几十 MB 的低清片段。它们不是广告，也不该占队列：
一条这样的视频要花掉和正片一样多的下载/上传带宽，却几乎没有内容价值。所以规则可以给视频设一个门槛：

| 键 | 单位 | 范围 | 含义 |
| --- | --- | --- | --- |
| `filter_json.min_video_short_side` | px | 0–4320 | 视频**短边**低于它就不转发 |
| `filter_json.min_video_bytes` | bytes | 0–20 GiB | 视频体积小于它就不转发 |
| `filter_json.max_video_bytes` | bytes | 0–20 GiB | 视频体积**大于**它就不转发（只在会再上传的规则上生效，见 §3.2.4） |
| `filter_json.max_thread_bytes` | bytes | 0–2 TiB | 一个帖子（含评论区）最多镜像多少字节 |

两个键为 0 或不存在表示不限制。分辨率按短边判断，竖屏 720×1280 算 720p 而不是 1280p；
这样同一个阈值对横屏和竖屏是同一把尺子。

判定用 `pipeline/transform.py` 的 `video_skip_reason()`：只有带 `DocumentAttributeVideo` 且不是
`DocumentAttributeAnimated`（Telegram 的 GIF）的文档才算视频；尺寸或体积 Telegram 没报出来时**放行**——
量不出来不是丢掉它的理由。**报出来的数字太离谱也算没报**：`MIN_PLAUSIBLE_SIDE = 32`，短边低于它就不当分辨率
看（真实视频最低 144p = 176×144）。11-02 16:06 有一条 448.9 MB、20 分钟的 mp4 报的是 `1×1`（上传机器人没读
文件头），1080p 门槛据此把它连同封面图和正文一起整帖丢掉；1 像素的电影不存在，那是「量不出来」的另一种写法。
命中时返回人话原因（`视频短边 270px 低于 720px`），
规则预演（`GET /api/routes/{id}/preview`）把它显示在 `reason` 里，同时给出 `width`/`height`/`size`，
方便判断阈值是不是设得太高。

`video_skip_reason()` = `video_floor_reason()`（质量下限）+ `video_cap_reason()`（体积上限，且仅当这条
规则确实会再上传时才计入，见 §3.2.4）。两者在单条消息上是同一件事，但在**整帖判断**上必须分开：见下。

丢弃的粒度是**整个帖子**，不是单条消息：

频道帖子的正文（番号、标题、演员）通常挂在**封面图**上，视频排在它后面。只丢视频、留下封面图和正文，
目标频道就会出现「有番号、有封面、没有片」的空帖——这正是 1080p 门槛下 ROYD-362 那类帖子的实际表现
（相册 = 720p 正片 + 180p 预告 + 两张封面，其中一张封面带正文）。所以：

- `post_video_reason()` 判断整个帖子：帖子里的视频**全都**低于门槛才返回原因；只要有一条过关就返回 `None`
  （180p 预告 + 1080p 正片的相册不能被预告拖下水，只丢预告那一条）。它只看 `video_floor_reason()`，
  **不看** `max_video_bytes`：体积上限是花钱的开关，不是对内容的判决——一个 3 GB 的电影不该把同一
  相册里的 10 张封面和正文一起带走。超上限的视频由逐条过滤丢掉，帖子照发；
- 普通消息（`Ingestor.keep`）：整帖命中则一条都不入队，来源游标照常前进，只在封面图上留一行
  `skipped`（`error` 写 `FILTERED: <原因>`）；
- 相册（`Ingestor._enqueue_post`）：整帖命中且帖子有评论区（`root.replies.replies > 0`）时仍入队，
  但 `thread.album` 记成空列表——评论区才是这条规则要的内容；没有评论区就不入队；
- 评论区（`deliver.send_thread`）：帖子相册整组丢弃、评论照发；两者都空时抛 `FILTERED`，
  worker 把整行标 `skipped`。评论里的小视频仍然逐条过滤（日志 `thread N: M comment video(s) …`）。

每一次拒绝都会留下一行：`Ingestor._record_filtered()` 往 `deliveries` 写 `status=skipped`、
`error=FILTERED: <原因>`，整帖命中时只写封面图那一行，相册被裁剪时每个被丢的条目各写一行
（`_enqueue_post` / `_enqueue_messages`）。这条规矩和广告过滤（`AD: <标签>`）一致：没有行，运维就
分不清「规则没在跑」和「规则在跑、把一切都拒了」——1080p 门槛在一条路由上两天拒了 173 个帖子，
而表里一行都没有，日志一滚动就什么都不剩。

门槛还会在**发送前复核一次**（`DeliveryWorker._process`）：队列里可能压着几个小时前入队的内容，
而规则是随时可以改严的。整帖命中时**整组**标成 `skipped`（不只是命中的那一行），
`error` 写 `FILTERED: 视频短边 720px 低于 1080px`，日志写
`route N: M queued message(s) belong to a post with no video above the quality floor (...)`；
只有「帖子里有视频过关」时才逐行丢弃（`route N: M queued video(s) below the quality floor were not sent`）。
所以「设了 1080p 却收到 720p」只可能是这条内容在门槛生效前就已经发出去了。

预演同样按帖子判断：`pipeline/preview.py` 的 `_post_of()` 按 `grouped_id` 取回同一相册（±9 个 id，一次
历史请求，带缓存），封面图那一行会显示 `视频短边 720px 低于 1080px（整帖跳过）` 而不是 `send`。
相册读取失败（限流、网络抖动）会**重试一次**，仍然失败时这条记 `action="unknown"`、
`reason="无法读取整帖（相册读取失败），无法判断"` —— 一次失败的读取绝不能冒充「这帖只有一张图」，
否则封面图会被报成 `send`，正好把预演最该答对的问题答错。

界面在规则编辑的「内容过滤」页签：「视频质量下限」两个输入框，外加 480p / 720p / 1080p 与
5 / 10 / 20 MB 的快捷值；设了门槛的规则卡片上会显示「视频 短边 720px 起」徽章。
校验在 `validate_filter()` 里：短边超过 4320 或体积超过 20 GiB 会被接口拒绝。

### 3.2.4 流量上限（每个视频、每个帖子）

门槛只说了「不要小的」，没管「不要太大的」。实际账单来自后者：一条开启了评论区转发的规则，
一个帖子的评论区就可能有 219 条 1080p 视频、合计 **226 GB**；而评论所在的讨论群常常是
`noforwards=True` 的受保护群，转发和复制都会被 Telegram 拒绝，只能下载再上传——同样的字节付两遍。
于是有了两个上限：

| 键 | 单位 | 范围 | 含义 |
| --- | --- | --- | --- |
| `filter_json.max_video_bytes` | bytes | 0–20 GiB | 单个视频超过它整条跳过（连同它的正文） |
| `filter_json.max_thread_bytes` | bytes | 0–2 TiB | 一个帖子累计镜像到这么多字节后，剩下的部分不再转发 |

`max_video_bytes` 由 `video_cap_reason()` 判定，逐条生效，帖子与评论区**都**会用它过滤，但整帖判断
（`post_video_reason()`）不看它：超上限的那一条被丢掉，帖子的照片、正文和其余视频照发。

它是唯一一个跟钱有关的开关，而只有再上传才花钱——转发是把字节在 Telegram 自己的机房之间挪，
不落盘、不计流量。所以这个上限**只在这条规则确实会再上传时生效**：`mode != "forward"`，或者来源
`noforwards=True` 让转发必然失败（判据是 `transform.mirrors_media(route, refuses_forwarding)`，
它既接受 Route 行也接受裸的 mode 字符串）。入队（`Ingestor`）、发送前复核（`worker._process`）、
发送线程（`deliver.send_thread`，含评论区）和规则预演（`preview_route`，由 `routes_routes` 查出
`Source.noforwards` 传进来）四处问的是同一个问题，否则预演会说「丢弃」而实际发得出去。反过来，
一条 3 GB 的电影在转发规则上不该因为「超过 2 GB」被丢掉——它一分钱都不花。

`max_thread_bytes` 由 `deliver.send_thread()` 记账：

- 只累加**真正走过网络**的字节——`self.last_strategy == "reupload"` 的那一批才计入
  （`sum(media_size(message) for message in part)`）。能直接转发的部分零成本，不占额度；
  但预算见底时下一批会被放弃，即使它本可以免费转发——上限因此也是内容上限。
  这是为了让流量确定有界（受保护讨论群里转发必然失败，那里两者是同一件事）；
- 每次发送前检查 `spent >= budget`，命中就把余下的批次全部跳过，并**推进游标**（`on_chunk`）：
  被放弃的部分是一个决定，不能留给下一次「补看」又偷偷发出去；
- 预算在**发送前**逐条核算：一批装不下时用 `_fit_budget()` 把它裁到「还剩多少就装多少」，
  而不是整批放弃。只在发送后记账会超发一个批次——上线首日实测 30 GB 的额度发出 34.7 GB 与
  35.1 GB，因为一个 10 条 × 2 GB 的相册是在花完额度之后才结账的；反过来整批放弃又会浪费余额
  （剩 3 GB、每条 2 GB 的相册，旧逻辑一条都不发）。`spent` 为 0 时 `allow_one` 至少保留一条，
  否则一个比上限还大的相册会让整帖一条都发不出去；
- 判断「这一批会不会花钱」要小心：`mode=forward` 且来源没被拒过转发时，一批可能零成本，
  按体积裁剪只会把相册无谓地切开（甚至丢掉装不下的部分）。所以 `chargeable` = 已经花过字节
  （`spent > 0`）或 `mode != "forward"` 或 `source.noforwards` 或该 peer 已在
  `Sender._protected_peers` 里；只有 `chargeable` 时才裁；
- 额度跟着游标走：已用字节存在 `thread_json.bytes`（worker 的 `remember()` 写回），
  重试、重启、看门狗重跑都不会再发一份额度——否则一条 226 GB 的帖子重试四次就等于四倍流量；
- 但 `thread_json.bytes` 只记得**成功发出**的部分：一次 4 GB 下载中途 FloodWait、重来时这 4 GB
  不计入。所以 `DeliveryWorker._process_thread()` 用投递行自己的 `down_bytes`（`_finish`/`_fail`/
  `_release` 三条路径都会累加）与 `thread_json.bytes` 取较大值当起点。实证：thread 3116 记着
  14.55 GB，而 `down_bytes` 是 19.89 GB（27% 的字节没进预算）；
- 记账粒度是「条」（裁剪后的一批）：上限因此是**上界**而不是近似值，最后一批能填满就填满；
- 收尾日志 `thread N: stopped after X GB of media (the rule caps a post at Y GB; N item(s) left out)`；
  一条都没发出去时抛 `SendFailure("FILTERED")`，投递行记 `skipped` 而不是「已投递」；
- 预演不模拟额度（它只判断单条是否合格），所以预演里看到 `send` 不代表一定发得出去。

这两个键是唯一能压低镜像流量的旋钮：`min_video_bytes` 只能把「小」的挡掉，
而账单几乎全部来自「大」的那些。

### 3.3 补历史（手动）

界面上「补历史」按钮 → `POST /api/routes/{id}/backfill`：取该规则来源最近 N 条，
以 `origin="backfill"` 入队。**不移动游标**，所以不会影响正常增量。

它按来源逐个读，每个来源读之前走 `_pace()`（与 catch-up 共用的历史节奏）：一个文件夹五十个
来源全速读下去就是账号级 `FLOOD_WAIT`。单个来源被限流时只把读路径停到窗口结束、等完再重试
这个来源（最多三次），不再像以前那样让整个任务 `failed` 并把剩下没读的来源全部丢掉。

## 4. 投递策略

**被拒绝过的对端会被记住**。Telegram 判的是「这条消息属于哪个 peer」，不是源频道那一行：
一条来自开放频道的帖子，只要它的评论区在受保护的讨论群里，`forward` 与 `copy` 都会被
`CHAT_FORWARDS_RESTRICTED` 拒绝。所以 `Sender` 在第一次吃到这个错误时把 peer id 记进
`_protected_peers`（进程内、按账号），之后同一个 peer 直接按受保护处理（有媒体且允许重传就
`reupload`，否则 `copy`），不再每批都先白试一遍。8 小时生产样本里这类白试是 138 次请求
（`strategy forward failed` 69 + `strategy copy failed` 69），每条评论批次两次。

`Sender.send()` 按 `[mode]` 依次尝试，只有失败码在可降级集合内才继续：

```
forward  ──ChatForwardsRestricted/MediaEmpty──▶ copy ──失败──▶ reupload
copy     ──失败（且 auto_reupload）──────────────▶ reupload
reupload ──直接下载重传
```

- `forward`：`client.forward_messages(dst, ids, from_peer=src)`，零带宽；Telethon 1.45 会按 `grouped_id` 自动成组，
  `as_album` 参数已弃用（传了只会刷 `UserWarning`，已移除）。
- `copy`：`client.send_file(dst, message.media, caption=..., formatting_entities=...)`。
  Telethon 内部把 `MessageMedia` 转成 `InputMediaDocument(id, access_hash, file_reference)`，
  **服务端复用文件，不上传**；相册用 `send_file(dst, [m1, m2, ...])` 一次发整组。
- `reupload`：`download_media` 到临时目录 → `send_file(path, attributes=document.attributes, ...)`，
  保留文件名/时长/语音标记，发完即删。大于 2 GB 的文件直接判定 `TOO_BIG`（fatal），不做无意义的下载。
  - **并行下载**：单条约 1.3 MB/s（每 512 KB 一个往返）在高延迟链路上太慢，大于 8 MB 的文件按
    `download_streams_for(size)`（每 16 MB 一路，上限 `DOWNLOAD_STREAMS`，默认 8）切成
    `iter_download(offset=i*512KB)` 多条流并发拉取，各自 `seek` 写入同一文件句柄，最后校验大小。
    实测 4 流 5.5 MB/s、8 流约 12 MB/s（本机链路上限实测 13.4 MB/s）。
    每取完一个分片都要 `await iterator.close()` 把借来的 sender 还给 Telethon（统一走
    `deliver.fetch_range`）：字节范围读取是提前跳出 `iter_download` 的，不关闭的话这条 DC 连接
    永远不会被回收，Telegram 空闲断开后客户端又自动重连，日志里就会每 90 秒刷一条
    `Server closed the connection`。
  - **限流闸门**：非会员账号同时开太多 `getFile` 会被 Telegram 以 `FLOOD_PREMIUM_WAIT` 拒绝
    （`FloodPremiumWaitError`：只等 3 秒，但它继承的是 `FloodError` 而不是 `FloodWaitError`，
    不特殊处理就会被当成未知错误、白等一轮退避）。因此整个账号共用一个 `DOWNLOAD_GATE`
    （默认 4）信号量，同一时刻最多 4 个分片请求；单个分片遇到任何 `FloodError` 就地睡
    `seconds + 0.5` 后重取同一段，连续 5 次失败才把错误交回队列。
    默认值来自实测：同一个 168 MB 视频，闸门 4 与 6 都在 3.4–4.5 MB/s 之间来回（同一台机器
    两次测试的排序会翻转，属于噪声），8 不会更快。吞吐既然被 Telegram 封死，就取小一点：
    同样速度下请求越少，越不容易吃到 3–9 秒的 `FLOOD_PREMIUM_WAIT`。
  - **所有下载都走同一个闸门**：8 MB 以下的小文件与照片原先直接走 `client.download_media`，
    既不过闸门、也不过 pacer、也不看账号级退避窗口。评论图集里几十张小图能在一秒内把账号
    顶过 `getFile` 预算，而挨罚的却是走 pacer 的大文件：实测会员账号的速率因此从 27 次/秒
    塌到地板 2 次/秒（约 1 MB/s），12 分钟里 19 次暂停有 14 次集中在同一个 14.5 MB 的文件上。
    现在 `_download` 对小文件也按 `DOWNLOAD_CHUNK` 分片走 `_chunk`，只有拿不到文件大小的极少数媒体
    （例如 `PhotoCachedSize`）才退回 `download_media`，且同样先过闸门与 pacer。
  - **流数按在飞文件数分摊**：`_stream_budget()` 取 `闸门 ÷ 同时在下载的文件数` 作为单文件
    的流数上限。五条评论帖同时恢复时，每条原本各开 16 条流，80 个任务挤 16 个槽位，
    排队本身不产生任何带宽；现在每条只开 3 条，正好把闸门占满（单文件独占时仍是满额）。
  - **分片保持 512 KB**：一度把 `DOWNLOAD_CHUNK` 提到 1 MB（Telegram 按请求数计费，想用同样的
    请求预算搬两倍字节），结果 Telethon 会把它静默夹回 512 KB，只是把迭代器换成 generic 版，
    在非对齐偏移上重取时被 `GetFileRequest` 判 `LimitInvalidError`，三条评论帖因此失败。
    真正有效的是下面的闸门宽度，不是分片大小。
  - **GetFile 的 `limit` 只能是 4 KB 的 2 的幂次倍**：Telegram 只接受 4096、8192、16384、
    32768、65536、131072、262144、524288，48 KB、96 KB、200 KB 这些同样是 4096 倍数的长度
    一律回 `LIMIT_INVALID`。分片下载本身是对齐的，但小文件曾经按剩余字节数请求尾片（一张
    57321 字节的照片尾片是 53248），于是凡体积不是 4 KB 整数倍的图片全部失败，
    `_download_album()` 里一张图失败就整组失败 —— route 6 因此积压 84 条、route 7 积压 59 条。
    现在尾部也按整片 `DOWNLOAD_CHUNK` 请求（Telegram 自己截到文件末尾），`fetch_range()` 另外
    用 `chunk_length()` 把任意长度向下取到合法的 2 的幂次倍，供 `/api/debug/fetch` 这类按需读使用；
    被拒的片会先记一行 `download <msg> chunk at <offset> (<length> bytes) failed: ...`。
  - **会员账号的闸门给到 32**：请求数不再是瓶颈之后，卡住的是"同时在飞多少片"。11 个文件
    在飞时闸门 16 只够每个文件 1 条流，实测 5.9 MB/s；闸门 32（每个文件 2 条流）稳定在
    **15.7–17 MB/s 下载、15.5–16.4 MB/s 上传**，3 分钟里只有 4 次限流、pacer 仍在 47–64 次/秒
    之间自适应。非会员保持 4，惩罚对它不是速度问题。
  - **每条流保持 2 个请求在飞（流水线深度）**：深度 1 时一条流的吞吐就是「512 KB ÷ 往返时延」，
    这台机器实测约 0.9 MB/s —— 一半以上的墙钟花在等回包上。公开实现也把并发拆成两档：
    TDLib 给会员开 8 条下载连接（普通 2 条），mtflute 实测最快的是「4 连接 × 每条 4 个在飞请求」，
    ferogram 明确分成「每文件连接数 Y」与「每连接流水线深度 X」，并指出 RTT 高时靠 X。
    现在 `DOWNLOAD_PIPELINE_DEPTH`（默认 2）让每条流在写上一片的同时把下一片发出去，socket 数量不变；
    `GET /api/debug/speed?account_id=&channel_id=&msg_id=&streams=&depth=&seconds=` 在同一个文件上
    背靠背测两组参数，报 MB/s、请求数、失败数与 pacer 前后速率。
    空账号实测（245 MB 文件、闸门 32、pacer 上限 64）：16 个请求在飞 + 深度 1 = 10.5 MB/s，
    同样 16 个在飞 + 深度 2 = 12.5 MB/s（多 19%，socket 数不变），32 个在飞 = 12.9 MB/s
    ——再往上就没有收益了，闸门 32 已是这台机器的拐点。
  - **惩罚按机房记，不按账号记**：账号级退避是对的，但前提是“惩罚来自账号整体”。
     实测一个 14.5 MB 的评论附件在 4 分钟里被罚 20 次，每次都把账号窗口往后推 3.5–9.5 秒，
     同期 869 MB 的视频只能跑到 2 MB/s —— 一个坏文件吃掉了账号四成的下载时间。
     更隐蔽的是“自激罚睡”：16 条流各睡 1.5–2.5 秒，同时醒来再一起挨罚，
     一条 976 MB 的 DC4 文件因此把 5510 秒花在罚睡上（汇总行的 `self-wait`），真正传输只有 405 秒。
     现在 `_pause_for_flood()` 把惩罚记在**机房**上（`_dc_penalised[dc][message.id]`，
     `FILE_FLOOD_WINDOW=120` 秒内统计被罚的文件数）：
     - 同一个机房有**多个文件**被罚 → 是这个机房的预算问题，只压该机房的 pacer，谁都不睡；
     - 只有一个文件被罚、账号上还有别的文件在下载（`_active_files > 1`）、
       且它 120 秒内已超 `FILE_FLOOD_BUDGET=3` 次 → 这才是真的坏文件，它自己睡；
     - 只有一个文件在飞时惩罚算机房的（那就是这个机房真的超了）。
     罚睡也不再由协程“睡着等”：`RequestPacer.hold(seconds)` 把发车时刻往后推，
     没有任何协程持着 `download_gate` 许可睡觉——原先 32 个许可被几条流睡死，
     别的文件在闸门外排队 1703 秒，改完之后是 2 秒。
  - **同一个分片被拒的次数要少、间隔要长**：`FLOOD_CHUNK_RETRIES=8`（原 20）。20 次重试配
    2.6 秒的 `FLOOD_PREMIUM_WAIT` 意味着 50 秒内朝同一段 range 敲 20 次——这正是 Telegram
    会加长惩罚的形状。2026-11-01 两例 dc5 实证：一个 380.8 MB 的 1080p 评论附件已经下到 95%
    （5.7 MB/s）后连吃 20 次惩罚，另一个 60.5 MB 的一次都没成过就耗尽预算，两条 WARNING 相隔
    27 分钟；同一 DC 的其它文件当时完全正常，说明是账号 getFile 预算被打满（当时 3 条评论帖
    并发，per-destination 锁还没上线）按文件开罚。现在每次被拒的等待翻倍
    （`_flood_backoff()`：3.5 → 7 → 14 → 28 → 30 秒封顶），8 次机会约两分半；仍被拒就抛
    `FILE_STUCK` 让这条投递退避，而不是继续敲。每次被拒只通知**该机房**的 pacer
    （`_pacer_for(dc_id).on_throttled()`，它自己的 5 秒突发窗口决定要不要降档）；
    账号级 pacer 只在**两个不同机房** 5 秒内都被拒时才降档（`on_throttled(dc_id)`）。
    11-01 18:21 的实证：一个 212 MB 的 DC4 文件在 30 秒里被拒 6 次，旧代码每次都通知账号 pacer，
    64 → 54.4 → 46.2 → 39.3 → 33.4 → 29.7 → 26.7，一个文件的第一分钟就把整个账号砍掉 58%，
    之后继续被 dc4 拖到 6.5 次/秒；同期 DC5 一张罚单都没有，却被账号 pacer 卡在 3.4 MB/s
    （它单跑能到 15.8 MB/s）。现在一个机房再吵也只压它自己。11-01 19:32 部署后实测：
    同一个 415.2 MB 的 DC5 文件从 4.09 MB/s 变成 11.73 MB/s，此后稳定在 15.5 MB/s
    （31 次请求/秒，`dc rate 64.0`、`self-wait 0s`），19:32 之后 0 条 `pacing backed off`；
    被 dc4 拖到 6.5 次/秒的账号 pacer 在 3 分钟里翻倍回到 31 次/秒。
  - **相册不会因为一个附件报废**：分片限流预算耗尽（`FLOOD_CHUNK_RETRIES=8`）时抛 `FILE_STUCK`，
    `_download_album()` 把这一项置空、记一条 WARNING（`album item 5147 will not download (...),
    sending the rest without it`）并继续发其余项；全部项都拿不到才算失败。
    以前一个附件下不动会让整个相册、进而整条评论帖反复重试（route 7 的一条帖因此积压 15 小时）。
  - **相册也不会因为一项被服务端拒收而报废**：`send_file(list)` 是一个 MultiMedia 请求，
    其中一项不合格（`MediaInvalidError` / `MediaEmptyError` / `PhotoInvalidError` /
    `VideoFileInvalidError` / `DocumentInvalidError` / `FileEmtpyError`）会让整组一个都不发，
    于是投递永远重试。`_reupload` 现在遇到这类错误就逐项重发，坏的那一项记
    WARNING（album item 1695 will not upload (MediaInvalidError), sending the rest without it）
    并丢弃，其余照常送达；一项都发不出去才判 `MEDIA_EMPTY`。
    空文件是这类错误的常见来源：`download_media` 拿不到字节时也会把路径交回来，
    现在 `_download_unmetered` 发现磁盘上 0 字节就直接抛 `MEDIA_EMPTY`，不再上传空文件。
  - **账号级退避（不是单流退避）**：`Sender._throttle_until` 是整账号共享的一个时间戳。
    任何一条流被限流，就把"暂停到某时刻"写进去，其余流在发请求前都先 `_throttle_wait()`。
    只让挨罚的那条流睡是错的：8 条流各自重试，会把 3 秒的惩罚叠成 10 秒
    （实测日志 `waiting 3.5s → 6.5s → 7.5s → 10.5s`）。共享窗口期间账号一个 `getFile` 都不发，
    惩罚才会衰减。窗口只延长、不缩短（另一条流拿到更短的惩罚不会提前放开）。
  - **请求节奏（AIMD，比闸门更关键）**：闸门只限制"同时有几个请求"，管不住"一秒钟来多少个"。
    16 条流在退避窗口到期的那一刻同时醒来，一秒内向 Telegram 抛出十几个 `getFile`，被判成滥用，
    于是再吃一次 1.5–2.5 秒的 `FLOOD_PREMIUM_WAIT` —— 这就是"停-冲"循环：实测 17 分钟 307 次限流，
    间隔中位数 3.21 秒，其中 2.5 秒在暂停，**账号只有 22% 的时间在真正下载**，
    123–189 MB 的视频只能跑到 2.7–3.4 MB/s，而同样链路干净时的瞬时速率是 14 MB/s。
    现在 `RequestPacer` 给每个分片请求排一个发车时刻（漏桶，闲下来不攒额度），
    速率按 AIMD 调整，但降档只在**确认过载**时发生：
    - 降档要**窗口内至少两次惩罚**（`PACER_SHRINK_WINDOW=5` 秒、`PACER_SHRINK_EVENTS=2`），
      一次孤立的惩罚不动速率——单个卡住的文件可以每分钟挨一次罚而其余流量干干净净，
      为它降档会把整账号钉在地板上。窗口内仍只乘一次 `PACER_SHRINK=0.85`
      （`PACER_SHRINK_COOLDOWN=1` 秒内同一个突发只算一次，否则 16 条流会各乘一次直接归零）。
    - 升档：连续 `PACER_GROW_AFTER=16` 个请求没挨罚就抬一档。步长按**墙下余量**算：
      `max(PACER_GROW_STEP=0.15, (cap - 当前速率) × PACER_WALL_FILL=0.5)`，其中 `cap = 墙 × 0.9`；
      还没被拒过（没有墙）时按**自身的一半**长（`PACER_GROW_FRACTION=0.5`，12 → 18 → 27 → 40.5 → 60.75 → 64）。
      翻倍曾经看起来更好——三步 45 秒就回满速——但 11-01 21:47 的重启证明它冲得太远：
      83 秒里 12 → 24 → 48 → 64，然后 `64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8 -> 8.0`，
      90 秒内挨了 7 次罚，而那个机房的墙一动没动；按一半长，第一次探过 12 的速率是 18，
      只付一次罚单就知道墙在 16 附近。按"到 ceiling 的差距"算步长是错的：DC4 在 9.4 次/秒时
      步长是 (64-9.4)×0.05 = 2.7，一步就跳进刚被拒的速率里，所以它永远学不会停在墙下，
      只能每 30 秒撞一次墙（10-31 一天 97 次 `download dc4 pacing backed off`）。
      步长再大也越不过墙——`min(cap, ...)` 兜着，所以可以放心取一半的余量：
      被砸到 10.7 时三步就回到 13.7，而不是每档 0.15 地爬五分钟。
    - 下限 `MIN_DOWNLOAD_RATE=2` 次/秒（约 1 MB/s），上限 = 闸门 × `DOWNLOAD_RATE_PER_SLOT`（2）。
    账号档位、机房、时段都会改变这个上限，所以不定死数字，让它自己收敛。
    当前速率通过 `/api/accounts` 的 `transfer.download_rate` 暴露，界面账号卡上显示"下载上限 N 次/秒"。
  - **每个机房一条节奏**：同一账号在不同 DC 上的待遇能差十倍——实测 DC1 的文件跑 23 MB/s
     （46 次请求/秒），DC4 的文件在 13 次/秒附近就被反复罚（日志每 35 秒一行
     `download dc4 pacing backed off: 15.6 -> 10.9 req/s`），DC5 居中。拿账号级 pacer 管全部机房，
     DC4 的惩罚会把 DC1 一起拖慢。现在 `Sender._pacer_for(dc_id)` 给每个机房一个 `RequestPacer`
     （`_dc_of()` 读 `document.dc_id` / `photo.dc_id`）：上限 = 闸门 × 2、下限 `DC_PACER_FLOOR=8` 次/秒、
     降档 `DC_PACER_SHRINK=0.7`、升档要静默 `DC_PACER_GROW_SECONDS=15` 秒（账号级是 5 秒，
     机房级慢一点才不会被一次突发骗着猛涨）。机房 pacer 从 `DC_PACER_START=12` 次/秒开局，
     而不是从账号上限 64：每次重启后第一条 DC4 文件都以 64 次/秒开局，30 秒内被拒 6 次
     （`64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8 -> 8.0`），10-31 18:33 与 11-01 02:51
     两次重启都是这个形状，那 6 个突发还各把账号 pacer 砍一刀。12 次/秒已经够 DC4 的带宽上限
     （512 KB × 12 ≈ 6 MB/s），DC1/DC5 靠"没墙就按自身一半长"五步（12 → 18 → 27 → 40.5 → 60.75 → 64，
     约 75 秒）回满速。
     11-01 19:53 部署后第一条 DC4 文件（那时还是翻倍）正是这个形状：12 开局，2 秒翻倍到 24 被拒，16.8 再被拒落到 11.8，
     爬回 13.4 又被拒落到 9.4，然后停在 11.9 次/秒——100.7 秒搬完 549.7 MB（5.46 MB/s，`self-wait` 只有 10 秒，
     旧代码同一个机房（19:05 那个 185.8 MB 文件）是 412 秒）。三次降档全在头 27 秒里，
     此后 20 分钟一条都没有，账号 pacer 一次没动。
     账号级 pacer 退化成共享天花板，只统计干净请求，
     不再被单个机房的惩罚拉低。它还记住**被拒那一刻的速率**（`RequestPacer._wall`，
     `PACER_WALL_MARGIN=0.9`）：升档只到它的 90% 就停，静默 `PACER_WALL_RELAX_SECONDS=600` 秒
     才往上抬 10%。没有这堵墙时，2026-11-01 一天里 DC4 退档 88 次、每次都是 10.7 → 13.4 → 15.3
     两步就爬回刚被拒的速率——一分钟内两次惩罚才算一次退档，88 次意味着至少 176 次白挨的拒绝。
     有墙之后它停在 13.8 次/秒，只在十分钟一次的探针上试更高。实测 DC4 稳定收敛在 9–15 次/秒（三个文件合计约 5.5 MB/s），
     这是 Telegram 给的机房预算，不是我们的配置——探针绕过 pacer 直取同一文件，
     4 个 worker 能到 3.97 MB/s、13 次请求每秒且 0 错误，6 个 worker 就有七成请求被 429 顶回来。
    这堵墙只按"真的在跑"的时间放松：`_cap()` 只从 `on_clean()` 调用，所以一次调用就证明 pacer
    此刻在发请求，而它背后那段空档可能是一整夜没有这个机房的文件。旧写法是
    `while now - _wall_at > 600: _wall *= 1.1; _wall_at += 600`，把每个空闲的十分钟都算成一次
    "它变快了"的证据：11-02 夜里 DC4 的墙从 12.7 乘到 27.3，早上第一个文件以 27 次/秒开局、
    付了四张罚单（03:16:26 27.3 -> 19.1，接着 19.1 -> 13.4 -> 9.4 -> 8.0），10:13 那次是 37.4 开局、
    五张（37.4 -> 26.2 -> 18.3 -> 12.8 -> 10.3 -> 9.1）。现在一次调用最多放松一步、
    `_wall_at = now` 重新计时：持续传输时的节奏和以前一样（每十分钟干净流量抬 10%），
    空闲几小时则只抬一步。
  - **流水线（边下边传）**：大于 32 MB 的文档不再落盘——下载 chunk 与上传 part 都是 512 KB，
    每个到达的 chunk 直接进队列由上传流发走（`_stream_upload`），墙钟时间从 download + upload
    变成约 `max(download, upload)`。队列长度 `upload_streams * 2`，内存占用可忽略。
    相册里的视频同样走这条路：先流式上传拿到 `InputFileBig`，再 `messages.UploadMediaRequest`
    连同封面换成 `InputMediaDocument` 参与组包；同时并行下载相册里的小图，
    大视频不再"先下完整个文件再开始上传"。
  - **并行上传**：Telethon 的 `upload_file` 严格逐片串行（每片 512 KB 一个往返），1.6 GB 视频要 25 分钟。
    `app/telegram/upload.py` 对大于 10 MB 的文件自己发 `upload.saveBigFilePart`（这个尺寸以上 Telegram
    不要求 MD5），用 `UPLOAD_STREAMS`（默认 8）条流并发、`os.pread` 按偏移读盘，最后返回
    `InputFileBig` 交给 `send_file` 或 `UploadMediaRequest`（已是句柄，不会再上传一次）。120 MB 实测：
    1 流 0.61 MB/s、4 流 2.82、8 流 5.01、12 流 6.02（之后饱和）。
    重试分两类：网络类错误（`RPCError`/连接/超时）单片最多 3 次；**限流类单独计预算**
    （`FLOOD_RETRIES=20`）。非会员账号并发上传会被 Telegram 回 `FloodPremiumWaitError`
    （“A wait of 3 seconds is required in non-premium accounts”），它同样继承 `FloodError`
    而不是 `FloodWaitError` —— 只按 `FloodWaitError` 捕获就会落进网络分支，睡 1 秒再来、
    再挨一次罚（实测两小时刷了 588 条 warning）。现在按 `getattr(exc, "seconds", 0)` 睡满
    规定时间后重试同一片，并且每个文件只写一行汇总
    `uploaded x.mp4 (742.8 MB) in 1486 parts (12 flood waits)`，而不是每挨一次罚刷一条。
    边下边传的路径同样计数，日志是
    `streamed p473.mp4 (262.2 MB) straight to the server (4 flood waits)`。
  - **账号级上传闸门（upload_gate）**：每个文件开 UPLOAD_STREAMS 条上传流，而
    THREAD_CONCURRENCY 让多条评论帖并行——四条线程各流一个大视频时，账号同时在飞的
    saveBigFilePart 是 4 × 16 = 64 个。单个文件实测能跑 16.31 MB/s（8 流）/ 20.43（16 流），
    但四条并行时整体只有 5.2 MB/s 上传、上下行一起塌（大于 32 MB 的文件是边下边传，
    上传堵住就反压下载）。现在 Sender.upload_gate 是**账号级** Semaphore(upload_streams)：
    一个文件独占时拿满 16 条流，四个文件并行时各分到 4 条，账号总量恒定；小文件走 Telethon
    的那条路径同样要过闸门。这不是限速，只是不让并发请求把每次往返拖长。
  - **上传节奏器（`UploadGovernor`）**：上传侧原先只修了「捕获哪个异常」，没修「谁来控制节奏」——
    每条流各自 `sleep(seconds + 1)` 后重试，8 条流同时醒来再一起挨罚，正是下载侧早已修掉的
    thundering herd。26 小时日志给出了代价：非会员账号（8 流上传）69 个文件里累计
    **4152 次 flood wait**，单个 1 GB 文件 328 次、709 秒才搬完（1.44 MB/s）；同一份代码的
    会员账号 136 个文件 **0 次**，中位 12.91 MB/s —— 瓶颈始终是账号配额，不是代码路径。
    现在 `app/telegram/pacing.py` 把下载侧的 `RequestPacer` 抽出来共用，
    `UploadGovernor` 在此之上加一个**整账号的上传退避窗口**（`until`）：任何一片被罚，
    `save_part` 不再自己睡，而是在下一次尝试前 `governor.wait()`——先等窗口走完，
    再向 pacer 要一个发车时刻。窗口同样只延长不缩短。`/api/accounts` 的
    `transfer.upload_rate` 暴露当前上传节奏，账号卡上显示「上传上限 N 次/秒」。
  - **按账号等级分档**：非会员被 Telegram 卡在 1–2 MB/s（实测 50 MB：gate 4 = 1.37 MB/s，
    12 次 `FLOOD_PREMIUM_WAIT`；把分片改成 1 MB 或把流数降到 2 都更慢），会员的上限高得多
    （同一个文件 16 流下载 12.98 MB/s、0 次限流；上传 16 流 21.74 MB/s），但**不是无限**：
    短时间测出来的"0 次限流"撑不过长时间满载，连续跑几分钟后同样会被 `FLOOD_PREMIUM_WAIT` 拦住，
    这也是上面那条 AIMD 节奏存在的原因。所以流数与闸门由
    `Settings.transfer_profile(premium)` 给出两套：普通档 `UPLOAD_STREAMS=8` / `DOWNLOAD_STREAMS=8` /
    `DOWNLOAD_GATE=4`，会员档 `PREMIUM_*` 默认 16/16/16。会员标记来自 `get_me().premium`，
    心跳每 10 分钟刷新一次，变化时 `Sender.apply_profile()` 热切换，不用重启。
  - **进度日志**：下载/上传写 `download 13081: 30% of 1.6 GB`，方便判断是不是卡住。日志与
    前端进度卡是**两个节奏**（`PROGRESS_LOG_SECONDS=20` / `PROGRESS_EVENT_SECONDS=5`）：
    事件照旧 5 秒推给界面，日志降到 20 秒一条、百分比没变就不写、100% 一定写；
    同一个百分比卡住超过 2 分钟，每 2 分钟补一条 `download 7: still 40% of 1.6 GB`
    ——否则「卡死」在日志里就是一片空白，和「跑完了」分不开。
    实测六小时 2694 行里 2322 行（86%）是进度行，其中一条 4 GB 的传输约 28 行；
    对一个只在卡住时才需要看的信号来说太吵，而且它会挤掉真正重要的行。
  - **封面**：Telegram 不会给上传的视频抽帧，封面必须由客户端提供。单条发送时把源文件的
    最大静态缩略图（`document.thumbs`）下载后作为 `thumb=` 一起上传；相册没有 `thumb` 参数
    （`_send_album` 只接受文件列表），所以相册里的文档先 `messages.UploadMediaRequest`
    连同封面预上传，再用返回的 `InputMediaDocument` 参与组包。
  - **临时文件**：只有小于 32 MB 的文档和图片会落盘到 `/data/media`，`send_file` 返回后由
    `_discard` 立即删除并写一行 `temp cleaned: 2 file(s), 96.4 MB freed`（失败、被取消同样走
    `finally`）。进程被 `kill -9` 或断电留下的残留在下次启动时由 `_clean_temp` 清空，
    日志是 `removed N leftover temp files`。

降级是**逐条规则**的，失败原因会写进 `deliveries.error` 与界面。

### 4.1 来源标注

`forward` 天然带着“转发自 X”，所以不需要额外处理；`copy` / `reupload` 会把原帖变成自己的内容，
因此在末尾追加一行署名，**频道名本身是链接，点开直达原帖**：

```
📎 来源：频道名        # 频道名可点击 → https://t.me/username/<msg_id>
📎 来源：频道名        # 私有频道（无 username）→ https://t.me/c/<channel_id>/<msg_id>
```

实现：`pipeline/deliver.py` 的 `attribution_footer(source, message)` 返回
`Footer(text, url, label)`；`message_link()` 按有无 username 选择 `t.me/<username>/<id>` 或
`t.me/c/<channel_id>/<id>`（后者对频道成员有效，运行转发的账号就是成员）。
`Sender._credit()` 把 footer 文本与链接塞进本条消息的 `Transform`，由
`pipeline/transform.py:apply()` 以空行分隔追加，并追加一个 `MessageEntityTextUrl`
让频道名可点击。

**相册只写一行署名**：Telegram 的一条相册只有一个 caption 区块，如果给相册里每一张图都
加上署名，客户端会把它当成整条相册的 caption，反而把真正的正文挤掉（表现就是“视频没有文字”）。
所以 `Sender._album_credit()` 只在**已经有文字的那一条**上加署名（整组都没文字时加在第一条），
其余条目 caption 留空——和源频道自己的排版一致。每条自己的正文永远保留，不会被删。

⚠️ **实体偏移单位是 UTF-16 code unit**（emoji 占 2），所以偏移一律走 `transform.py:utf16_len()`，
不能用 `len(str)`。开关是 `routes.attribution`（默认开），在界面上是规则卡片里的
「标注来源」小徽标 + 新建规则时的 Toggle。

caption 上限是 1024 字符，正文已经写满时署名会被**跳过**（日志记一条 warning），
而不是让整条投递因为多出的署名行失败。

### 4.1.1 文案模板：前缀、后缀与视频标注

规则的 `transform_json` 里可以写 `prefix` / `suffix`，渲染在正文最前面与最后面（界面是规则对话框里
的两个多行输入框）。可用占位符：`{source}` 频道名、`{source_username}` 用户名、`{date}`、`{time}`、
`{msg_id}`、`{msg_link}`，以及三个视频字段：

| 占位符 | 值 | 例子 |
| --- | --- | --- |
| `{size}` | `document.size`，人类可读 | `448.9 MB` |
| `{duration}` | `DocumentAttributeVideo.duration` | `20:22`（超一小时是 `1:02:03`） |
| `{resolution}` | `DocumentAttributeVideo.w`×`h` | `1920×1080` |

于是 `suffix = "\n\n📦 {size} · ⏱ {duration}"` 会在片子上打一行 `📦 448.9 MB · ⏱ 20:22`。

**标签描述的是「这一帖里的那个视频」，不是这一条消息。** Telegram 一条帖子只有一块 caption，
它通常落在封面照片上，而正片是相册的下一条（`_album_credit` 把整组传给 `render_template(post=…)`，
再交给 `post_video()` 找那唯一的视频）。整组里没有视频、或有两个以上视频时三个占位符都为空——
两个视频没法用一行字描述。

**空占位符会把整行带走。** 渲染后一行里没有任何字母或数字（模板里本来就空白的行不算），这一行就
被删掉，所以照片帖不会多出一行 `📦  · ⏱ `；整段只剩空白时返回空串，caption 保持原样。

**写了文案的规则改用 copy。** `messages.forwardMessages` 没有 caption 参数，`_forward()` 只透传
`silent`——转发带不走前缀后缀。所以 `send()` 在 `mode == "forward"` 且模板非空时把首选策略换成
`copy`（服务端复制 file_reference，零带宽，见 §4.1），并且在换之前先问 `Sender._adds_caption()`：
这一帖模板渲染出来是空的（照片帖配 `{size}` 模板）就照旧转发，白得一个“转发自”角标。
这也修掉了一个既有缺陷——以前在 forward 规则上填前缀/后缀是**静默丢弃**。

**落款不能覆盖渲染结果。** 相册的 caption 只挂在「带文字的那一条」上（`_album_credit()` 的 `carrier`），
落款也是加到那一条。2026-11-03 09:43 的第一条线上实证暴露了这里的顺序错误：`_album_credit()` 先为每条渲染
transform，加落款时却从**原始** transform 出发，把 carrier 覆盖回未渲染的版本——一条 16 张图的帖子（没有
视频，模板整行本该被删掉）带着字面的 `📦 {size} · ⏱ {duration}` 发到了 Rack-2。单条消息走 `_credit()`，
它先把 transform 重新赋值再落款，所以单视频的单元测试一直是绿的。现在 carrier 从它自己的渲染结果出发
（提交 34d67e3）。

上限仍是媒体 1024 / 纯文本 4096 字符（`_fit()`），超长的部分截断而不是让投递失败。

### 4.2 连同评论区一起转发

有些频道只把预告（几张图 + 一句说明）发在主频道，真正的整组图集在**评论区**里
（主频道的帖子挂着 discussion group）。这类频道开「连同评论区一起转发」
（`routes.include_comments`）后，规则的行为变成：

1. 入队：`pipeline/ingest.py:_posts()` 先按 `grouped_id` 把消息归成「帖子」，
   每个帖子只建**一条** delivery，`thread_json = {"root": <带文字那条>, "album": [id...], "done": 0}`。
   不再逐条建行——否则一条 9 张图的预告会变成 9 条互相独立的投递。
   这条 delivery 的 `next_attempt_at` 是**帖子发布时间 + `THREAD_DELAY_SECONDS`**（默认 1200s），
   不是 `now()`：评论区里的图集通常在发帖后 2–9 分钟才陆续出现（远端实测帖 758 是 +3分48秒~+8分46秒，
   帖 915 是 +2分16秒），抢在那一刻去抓只能拿到正文，后面到的评论永远不会被回读。
   补历史（backfill）的老帖子发布时间早已过去，立刻到期，不会被这条延迟拖慢。
2. 发送：`Sender.send_thread()` 现场解析评论区（评论会持续增长，不能在入队时快照）：
   - `messages.GetDiscussionMessage(peer=频道, msg_id=帖子 id)` 拿到讨论群（`chats[0]`）。
   - `messages.GetReplies(peer=**频道**, msg_id=**频道里的帖子 id**, offset_id=..., min_id=游标)`
     分页拉评论：每页 100 条，从 `thread_json.upto`（已发出的最后一个评论 id）往上读，单次最多扫
     `THREAD_SCAN`（2000）条。⚠️ 这里 peer 必须是主频道、msg_id 必须是主频道的帖子 id；
     换成「讨论群 + 群里的 root id」会报 `MsgIdInvalidError`，`get_messages(chat, reply_to=...)` 同样不行。
   - 按 `photo:<id>` / `doc:<id>` 去重：主频道预告里的照片通常也出现在评论区前几个相册里，
     不去重会重复发一遍。
   - **只发评论里的媒体**：纯文字回复（以及只有链接预览的回复）一律丢弃——评论区里的文字
     基本都是刷屏广告，混进目标频道只会污染内容。帖子本体不受此限制，纯文字帖子照常发出。
3. 顺序与断点：先发帖子本体（带正文与署名），再按 id 升序把评论每 10 条组成一个相册依次发出。
   断点写回 `deliveries.thread_json`：`posted`（帖子本体发过没有）、`upto`（最后发出去的评论消息 id）、
   `done`（已发批次数，只用于看门狗判断有没有前进）。重试或补看时只发 `id > upto` 的评论，
   不会把整帖重发一遍。**不能拿批次数当断点**：评论列表是持续增长的，25 条评论按 10 条一批发了 3 批，
   再来 5 条之后第 4 批就变成 id 20–29——恰好是已经发过的那些，计数会把这 5 条新评论悄悄跳过。
   消息 id 单调递增，所以「最后一个发出去的 id」是唯一不会错的游标。署名只加在**第一个** chunk（帖子本体）上——评论相册里那一整片图集
   不需要每张都带来源。
4. 时序保证：一条 delivery 覆盖「帖子 + 全部评论」，**帖内**永远按 id 升序一批批发完，
   重试与补看也只续发没发过的部分，所以同一帖的相册不会乱序、不会重复。
   **同一个目标频道同一时刻只允许一条评论帖在发**：`AccountRuntime.thread_turn(channel_id)`
   按目标频道懒建一把 `asyncio.Lock`，worker 在看门狗启动**之前**拿到它、`finally` 释放。
   一条评论帖不是一次发送，而是「帖子 + 每十条评论一个相册」的一串发送；三条并行时它们会
   互相插进对方中间——远端实测最近 300 条评论帖里 **43 条（14%）** 的 id 区间夹着别的帖子
   （row 2185 的 4480–4643 里夹着 row 2187 的 4511–4518），目标频道上就成了
   「帖 A 正文、帖 B 正文、帖 A 评论」。锁按目标频道分，所以不同规则/不同目标仍然并行
   （`THREAD_CONCURRENCY` 决定一个账号同时能跑几条帖，跨频道才有意义）；需要严格全局顺序时
   把它设成 1。等锁发生在看门狗启动之前——等锁不产生传输进度，否则排队的帖会被误判成卡死。
   同一条规则里「没有评论区」的普通投递（`include_comments` 的规则也会有这种帖子）走同一把锁，
   否则它会插进正在发送的那条帖中间。补看（第 6 条）另有一条前置条件：`AccountRuntime.last_sent`
   记着本进程写进每个频道的最新 id，当 `checks>=1` 且这个 id 已经大于本帖自己的最大
   `dst_msg_id` 时，`_process_thread` 直接记 sent 跳过——晚到的评论此刻再补，只会落在别人的帖子
   后面（丢几条晚到评论，换顺序不乱）。等锁的行是**已认领**的（`status=sending`），每分钟写一次
   `updated_at`（`DeliveryWorker._wait_turn`/`TURN_HEARTBEAT`），否则一条跑几小时的帖会把排在
   后面的行变成审计里的「sending for over 30 minutes」；账号重启时 `start()` 清空
   `thread_turns`，被取消的发送留下的锁不会把后面的帖子永远挡住。
5. 容错：单个文件超过 2 GB（非 Premium 的上传上限）时，`Sender._send_part()` 捕获
   `TOO_BIG`，把超限文件从这一批里剔除后重试一次——不会因为评论区里一个 2.3 GB 的视频
   丢掉整片图集；只有整帖每个文件都超限才按失败上报。帖子与评论在上游被删光时
   `send_thread()` 抛 `EMPTY`，worker 把这条投递记为 **skipped** 而不是 failed，
   否则会无限重试一个永远不可能成功的帖子。
6. 补看一次：整帖发完后 worker 把**同一条** delivery 重新排进队列（`thread_json.checks` 记到 1，
   `next_attempt_at = now() + THREAD_RECHECK_SECONDS`，默认 900s），再走一遍 `send_thread()`。
   第二遍按上面的 `posted`/`upto` 游标续传，所以只会补发**晚到**的评论媒体，已经发过的不会重复。
   补看没有新内容时 `send_thread()` 抛 `EMPTY`（没有可发的批次），worker 认出「第一次已经发过」
   就直接收工，
   不往目标频道发空消息、也不发 `delivered` 事件；补看时帖子已被删（`EMPTY`）仍然算已发送，
   不会翻成失败——第一次已经发出去的内容不该因为上游事后删除而被判成错误。
   行 id 不变，所以补看排在更年轻的帖子之前，4.2.4 的时序保证依然成立。
   补看只在「图集还在长」时才排：`send_thread()` 读到最新一条评论的年龄超过
   `THREAD_SETTLE_SECONDS`（600s）、或者整条帖**一条评论都没有**时，把
   `thread["settled"] = True` 交给 worker，worker 见到它就不排补看。评论在发帖后 2–9 分钟
   出现，而 worker 等 20 分钟才读，所以绝大多数帖第一次读到时就已经静止——远端 64 次补看里
   **62 次什么都没找到**，而真找到晚到评论的那两次，评论必然落在别的帖子之后，正好是
   4.2.4 要修的对齐问题。真正排上补看（最新评论不到 10 分钟）的那一次，还要过第二道关：
   等它 15 分钟后被认领时，如果 `AccountRuntime.last_sent` 记的频道尾部已经比本帖自己的
   `dst_msg_id` 更大（中间发过别人的帖子），就直接记 sent 跳过——宁可丢几条晚到评论，
   也不让它们落到别人帖子后面。
   三个值都可以关掉：`THREAD_DELAY_SECONDS=0` 回到「立刻转发」，`THREAD_RECHECK_SECONDS=0` 不补看。

代价：一条帖子可能对应几十个相册、上百 MB 流量，投递耗时按分钟计，慢的时候一小时也发不完。
所以 thread **没有固定的总超时**：worker 每 15 秒检查一次它到底有没有在动（`done` 往前推，
或者**这条投递自己**的下载/上传还有字节在走——worker 用 `THREAD_OWNER` 上下文变量给任务打上
delivery id，发送器的进度回调据此写 `AccountRuntime.thread_progress`；账号被别的规则占用不算），
连续 `THREAD_STALL_TIMEOUT`（默认 1800s）毫无动静才取消。用总时长做预算会出事：
一条 4 GB 的评论帖每 3600s 被掐一次、从 `done` 续传、再被掐，永远发不完，
还把 `attempts` 耗到上限变成永久失败（远端 route 4 踩过这个活锁，
见 `docs/troubleshooting.md` 的「评论区帖子一直卡在 sending」）。

### 4.3 目标频道对账

目标频道只有本项目往里写（用户确认过的前提），所以「频道里有、账上没有」与「账上有、频道里没有」
都只可能是程序自己的问题，值得单独查一遍：

- **账上有、频道里没有**（`missing`）：行记了 `sent` 和 `dst_msg_ids`，但消息已不在频道里。要么有人
  手动删了，要么发送其实没落地、行却在崩溃前被标成了已发送。
- **频道里有、账上没有**（`foreign`）：消息存在但没有任何投递行认领。典型原因是发出去之后、写库之前
  进程被杀——`send` 成功与 `dst_msg_ids` 落库之间有一段窗口（评论帖按批写回，见下）。

`backend/app/telegram/reconcile.py` 读频道最近 `AUDIT_SCAN=100` 条消息（**一次** `GetMessages`），
再和账上所有 `dst_msg_ids` 非空的行的 id 比对（**不设日期窗口**——账本本身就是权威，安静频道的
老消息会在频道里停留几周，按时间过滤会把它们判成「未记账」并每小时报一次；**也不看 `status`**——
id 是每批落地就写的，重启把一条评论帖退回 `pending` 之后，它已经发出去的那 17 条仍然算账上有）。
两条判定都被刻意收窄，否则会满屏误报：

- `missing` 只认「不小于本次扫描最旧 id」的记录。比它更老的早已滑出窗口，看不到不等于被删；
  没有上界——记了 `sent` 的消息如果是频道最后一条且已被删，正是最该发现的一种。
- `foreign` 只认「大于 `max(上次对账的 newest, baseline)`」的 id：`baseline` 是第一次对账时频道的最新
  id（只写一次），更低的是本项目开工前的历史消息。只判「上次对账以来新出现、且无人认领」的消息，
  否则被 `deliveries` 保留策略删掉行之后留下的老消息会永远挂在「未记账」上。

`AccountRuntime._audit_loop` 每 `DESTINATION_AUDIT_INTERVAL`（默认 3600s）跑一次，只查**启用的规则**
指向的目标（没有规则写它的频道不会漂移），每个目标一次请求，83 个目标约 83 次/小时，占请求预算不到 1%。
**正在发送的目标这一轮只查删除**：评论帖每发完一批就把这一批的 id 追加进 `dst_msg_ids`（`remember()`
回调），但一批之内仍有「已发出、未写回」的窗口；同一目标上还可能有多条评论帖并发发送（`thread_concurrency`），
一个线程的 part 完全可能落在另一个线程已经记账的 id 下面 —— 没有任何「水位线」能把「还在路上」和「丢了账」
分开。所以 `busy` 的这一轮 `foreign` 一律留空，只判 `missing`（删除是既成事实，与是否在发无关）；
下一轮空闲时再判未记账。结果里带 `busy: true`，界面提示「有一批发在途中，最新几条留到下次再看」。

评论帖的 `dst_msg_ids` 是**按批累加**的：`send_thread` 把每批发出去的 id 交给 `on_chunk`，worker 的
`remember()` 并进行里，`_finish()` 结算时再取并集（单条投递仍是直接覆盖）。评论帖被打断后从 `upto`
续发、绝不重发已经出去的批次，所以只在整帖结束时记账会把之前每一批的 id 永久丢掉——2026-10-31 的一次
部署就在 Rack-2 上留下 15 条「频道里有、账上没有」的消息。
结果写回 `destinations.audit_json`（`{scanned, oldest, newest, baseline, missing[], missing_count,
foreign[], foreign_count, at}`）与 `last_audit_at`，目标频道卡片上显示「一致 / N 条已删 / N 条未记账」
徽章，也可以点「对账」当场跑一次（`POST /api/destinations/{id}/audit`，遇 FloodWait 返回 429）。

对账用的是 `GetMessages`，被限流时走 `note_history_flood()`——只停历史读取，不停传输。

## 5. 队列与限速

- **每条规则一个 worker**：普通投递在规则内部严格串行（保证消息与消息的先后顺序），
  评论帖之间允许 `THREAD_CONCURRENCY`（默认 3）条并发、帖内仍然严格有序——一条 4 GB 的评论帖
  不会把同一规则的后续帖子、也不会把另一条轻量规则堵在后面。
  整个账号同时进行的发送数仍受该账号自己信号量的限制——普通账号 `WORKER_CONCURRENCY`（默认 3）、
  会员账号 `PREMIUM_WORKER_CONCURRENCY`（默认 5），评论帖条数同理（`THREAD_CONCURRENCY` /
  `PREMIUM_THREAD_CONCURRENCY`）。并发是**按账号**的：Telegram 分别计量每个账号的 FloodWait，
  所以把会员账号调宽不会给普通账号多派一次请求；两个账号各自有信号量、限速器、下载闸门与媒体目录。
  目标级限速也仍然生效，两条规则打到同一目标时只会交替发送，不会超过 Telegram 的节奏。
- **停用一条规则 = 停掉它的 worker**：`PATCH /api/routes/{id}` 把 `enabled` 改成 false 时会
  `runtime.drop_worker()`，队列里已到期的行原地留在 `pending`（列表里显示成「已冻结」），
  重新启用时 worker 从同一位置继续。以前停用只会改数据库标志、worker 照旧把队列排空，
  所以在界面上「停用」要等到进程重启才真的停下来。新建时就关掉的规则也不会起 worker。
- **不允许自己转自己**：建规则（`POST /api/routes`）或改来源/目标（`PATCH`）时，如果目标频道本身
  就在这条规则读取的分组里、或者就是那条单频道来源，接口返回 400 拒绝。复制品落进目标频道后会被
  同一个分组读回来再转一次——一条规则会变成自己输出的无限循环，而且越转越多（每轮都复制上一轮的
  复制品）。`_reject_echo()` 只在范围变化时校验，所以已经存在的老规则照样能改别的字段。
  现网两条规则都不触发（Rack-2 在分组「Channel」，`Ra-comments` 读的是分组 19），这条是预防性的。
- **claim**：`SELECT ... WHERE route_id=? AND status='pending' AND next_attempt_at<=now ORDER BY <档位>, id LIMIT 1`，
  同 `grouped_id` 的兄弟消息一并 claim（相册不拆）。
  排序不是纯 FIFO：`origin='backfill'` 的行排到最后（`worker._BACKFILL_RANK`，一个 `CASE`，不动表结构），
  实时与补偿留在同一档。补历史一次写几百行，纯 id 序会把之后到达的实时帖子全压在后面——
  一条 500 条的补历史能让实时延迟一小时；反过来把补偿也降档则会让实时帖跳过刚入队的漏消息，
  目标频道里的顺序就乱了。补历史是唯一「等一等不丢东西」的工作，所以它按设计会被饿着，
  实时流一停就自然排空。`_head_is_thread()` 用同一个 `_queue_order()`，否则 peek 和 claim 会打架。
- **限速**：目标级默认 0.5 req/s；账号级 20 条/60s 滑动窗口。
- **退避**：`1s → 5s → 30s → 2m → 10m → 30m → 1h → 1h`，最多 8 次（`MAX_ATTEMPTS`）。
  `attempts` 记的是**失败次数**，不是 claim 次数：容器重启会把在飞的投递放回队列，那次不算失败
  （以前算，几次部署就能把一条从没出错的评论帖推到上限）；评论帖每发出一批就把计数清零——
  能往前推就说明它是健康的，不该被历史上的偶发错误倒计时。
  例外是 `DOWNLOAD_THROTTLED`（`worker.ENDLESS_RETRY_CODES`）：那是账号被限流、不是内容坏了，
  不消耗 `attempts`，一直按最长退避重试到账号有空为止——宁可慢，也不把能发的消息判成失败。
  反过来，`MEDIA_EMPTY` 拿到的是**更短**的预算（`worker.SHORT_ATTEMPTS`，3 次）：媒体对象本身
  空了，重试必然失败，而每次重试都从零重下。生产里两条这样的行分别花了 8 次（764 MB）和
  10 次（0 字节）才放弃。`FILE_STUCK` 故意**不**在此列：它的意思是「这个文件在账号繁忙时
  一直吃罚」，等一等确实会好转，短预算会丢掉本来一小时后就送得出去的内容。
  下载分片自己也有两个独立预算：连接类错误 `CHUNK_RETRIES`(5)，限流 `FLOOD_CHUNK_RETRIES`(8)；
  限流预算耗尽抛 `FILE_STUCK`（相册里只丢这一项，单条投递按普通失败退避重试到 `MAX_ATTEMPTS`），
  每次被拒的等待按 `_flood_backoff()` 翻倍、最长 30 秒。
- **断点续传**：失败重试不再从字节零开始。临时文件按 `(delivery, channel, message)` 命名
  （`d<delivery>_<channel>_<msg>.<ext>`），旁边的 `.map` 位图记着哪些分片已经写进磁盘：
  - 小于 8 MB 的文件（`_download_small`）把文件长度取整到分片边界后接着写，撕开的那一片重取；
  - 大文件（`_download_parallel`）按 `.map` 只请求缺的分片，每写一片就 `pwrite` 一位；
  - 走流水线的大文件（`_stream_upload`，>32 MB 不落盘）在磁盘有余量时也把已下载的分片留在
    `data/media/<账号>`，重试时 `pread` 出来直接交给上传，不再花 GetFile；
  - 下载完整后写一个空的 `.done` 标记：上传阶段失败重试时整份复用，连下载都不做。
  只有**可重试**的失败（`SendFailure.retryable`：网络、限流、`FILE_STUCK`）才保留文件，
  `MEDIA_EMPTY`/`TOO_BIG`/`PROTECTED` 这类判死的错误直接删。磁盘余量不足
  `size × RESUME_FREE_FACTOR`(3) 时不写续传状态（`_room_for`，三条下载路径共用），退化成原来的行为，
  同时把上一轮留下的残片删掉腾地方。发送成功后 `_discard` 连同 `.map`/`.parts`/`.done` 一起删，
  否则每成功一条就留一个空的 `.done` 给年龄清扫去捡。
  实测 157 行评论帖的 `down_bytes` 比 `thread_json.bytes` 多出 446 GB，正是这些重下。
- **暂停规则**（`PAUSE_CODES`）：只有权限类错误（`CHAT_WRITE_FORBIDDEN`、`CHAT_ADMIN_REQUIRED`、
  `CHANNEL_PRIVATE`）会把整条规则停掉——不是只写个原因：`route.enabled` 置 0、`paused_reason` 记下
  Telegram 的原话、worker 立刻停下（`DeliveryWorker._halt`），剩下的行全部留在 `pending`。
  以前只写原因不停规则，界面显示「暂停：…」而 worker 照旧逐条认领，每条都要撞八次同一个墙才判失败。
  用户补好权限后在界面上重新启用即可：`update_route` 会清空 `paused_reason`，`ensure_worker` 重新起
  worker 并从原来那一行继续。单个文件太大（`TOO_BIG`）只让那一条投递失败，不会阻塞同规则后面的消息。
- **超时**：普通投递包在 `asyncio.wait_for(..., SEND_TIMEOUT)` 里（默认 1800s）；
  连同评论区的 thread 用上面 4.2 的「无进度才取消」看门狗，不看总时长。
  两者超时都按 `TIMEOUT` 可重试失败处理，不会让该目标的队列永久停摆。
  比这更靠下的一层是**单个请求的期限**。Telethon 的 `timeout` 只管 socket 收发，不管等应答：
  2026-11-01 21:21 一个 DC4 文件在 90% 处撞上半死会话（服务器刚要求重发一条消息，
  `WARNING telethon.network.mtprotostate: Server resent the older message ...`，之后三个连接
  不再回任何应答，TCP 仍是 ESTAB、对端还在 ACK 写入，`is_connected()` 依旧 True），
  16 条下载流加 16 条上传流一起挂在永远不会 resolve 的 future 上，20 分钟一条日志都没有——
  看门狗按 30 分钟才动手。现在 `PacedClient._call` 给每个请求 60 秒期限
  （`REQUEST_DEADLINE`，健康的 GetFile 3 秒内必有回音，限流是报错而不是沉默），
  超时按 `TimeoutError` 交给现有的分片重试，同时按分钟一次（`REBUILD_COOLDOWN`）
  请求 Telethon 重建会话：`_start_reconnect` 会关掉旧 socket、把仍在等待的请求塞回发送队列，
  在新会话上补发。这是唯一能清掉死会话的办法，因为活着的 socket 永远不会报错。
- **FloodWait**：账号级冷却到 `flood_until`，期间所有目标暂停；`SlowModeWait` 只影响该目标。
  worker 在 claim 之前会等 `AccountRuntime.throttled_for()` 归零，补偿循环也会跳过冷却期；
  冷却由 `_flood_loop` 每 5 秒检查，到期把账号恢复 `online`（除非它已经被置为 `need_login`）。
- **幂等**：靠 `deliveries` 表的 `UNIQUE(route_id, src_channel_id, src_msg_id)` 挡重复行，靠线程游标
  （`thread_json.posted` / `upto`，每发完一个批次才落库）挡重复批次。Telegram 端**没有**消息级去重：
  `random_id` 由 Telethon 的 TL 类型自己用 `os.urandom(8)` 生成（`tl/functions/messages.py`），代码里没传。
  所以「消息已发出、游标还没落库」这个窗口里进程被杀，重启后那一批会再发一遍；窗口只有一次 SQLite 写，
  实测 11-01 21:51 重启时相册还没发出去（文件传完但整批没发），所以没有重复。
- **清空冻结的队列**：`POST /api/routes/{id}/queue/purge` 删掉该规则所有 `pending`/`sending` 行，
  返回 `{"removed": n}`；规则仍在启用时返回 409（那是在跑的活，不该被清）。界面上停用规则后
  规则详情页会出现「清空队列（N）」按钮。停用保留队列是为了「暂停后原地续跑」，但一条永远不会再
  启用的规则会把这些行永久留在表里——实测 route 4 停用两天后仍有 24 行（2026-10-27），
  把 `tgcopy_queue_oldest_seconds` 顶到 54 小时。`sent`/`failed`/`skipped` 的历史不动。
- **历史清理**：`db/maintenance.py` 每 `MAINTENANCE_INTERVAL`（默认 6 小时，启动时先跑一次）删掉
  过期去重指纹、结束超过 30 天的补历史任务、**没有对应规则的孤儿投递**，以及超过
  `DELIVERY_RETENTION_DAYS`（默认 180 天）的已结束投递。结果记在 `RuntimeManager.maintenance`，
  「设置 → 系统与备份」显示上次清理时间与删除条数。
  同一循环还会清掉 `MEDIA_KEEP_HOURS`（默认 24 小时）内没人碰过的续传临时文件
  （`sweep_temp`）——启动时的那次清理也按这个窗口，不再无条件删光，否则重启就等于把断点续传的
  进度全丢了。
- **延迟指标**：`/api/stats` 同时返回 `avg/median/p95`。仪表盘用**中位数**和 p95 —— 几条重试数小时
  的消息就能把算术平均拉到分钟级（实测 708 秒 vs 中位数 0.75 秒），平均值会误导人。

## 6. 会话与安全

- 管理员密码 argon2id；会话 Cookie 用 `itsdangerous` 签名，HttpOnly + SameSite=Lax。
- 所有写操作要求 `X-CSRF-Token`（双提交 Cookie 模式）。
- **会话可撤销**：Cookie 的签名载荷是 `{uid, v}`，`v` 对应 `admin_users.session_version`。退出登录、
  开启/关闭 TOTP 都会把版本 +1，旧 Cookie 立即失效（`deps.py` 比对失败返回 401 `SESSION_REVOKED`）；
  `/ws/events` 建连后每 60 秒复查一次，失效就 `close(4401)`。
- **响应头**：所有响应带 `nosniff` / `X-Frame-Options: DENY` / `Referrer-Policy: same-origin` /
  `Permissions-Policy` 与严格 CSP（`script-src 'self'`、`object-src 'none'`、`frame-ancestors 'none'`）。
  主题引导脚本是 `frontend/public/theme-init.js`（阻塞加载，首屏不闪），所以不需要 `unsafe-inline`；
  `style-src` 保留它是因为 React 会写 style 属性。Swagger 的 `/docs`、`/redoc`、`/openapi.json` 豁免。
- Telegram session 用 Fernet 加密后落库；密钥来自 `SECRET_KEY`，未设置时自动生成
  `data/secret.key`（权限 600）。**换密钥 = 所有会话失效，需要重新登录。**
- 账号会话失效（`AUTH_KEY_UNREGISTERED` 等）时，账号状态置 `need_login`，worker 停止，界面提示重新登录。
- **控制台两步验证（TOTP）**：`security/totp.py` 手写 RFC 6238（HMAC-SHA1、6 位、30 秒、±1 步容错），
  密钥用同一个 Fernet 加密存 `admin_users.totp_secret_enc`，另发 8 个一次性恢复码（只存 sha256）。
  开启后登录缺码返回 401 且 detail 里 `code` 为 `TOTP_REQUIRED`，前端据此显示验证码输入框。
- **登录锁定**：`security/limits.py` 的 `LoginThrottle` 按用户名计数（进程内，单实例足够）：15 分钟内第 5 次
  失败起锁 60 秒，之后每失败一次翻倍、封顶 15 分钟；密码对但 TOTP 错算失败，密码对但缺验证码不算。
  锁定期间 `/api/auth/login` 直接 429（带 `Retry-After` 与 `detail.retry_after`），**连正确密码也不放行**，
  成功登录清空计数。按用户名而非客户端 IP 计数，是因为容器只经反向代理可达，`request.client.host` 永远是代理地址。
- **单实例锁**：启动时对 `data/.instance.lock` 做 `flock(LOCK_EX|LOCK_NB)`，抢不到直接退出，
  避免两份进程消费同一个队列把消息发两遍（`ALLOW_MULTI_INSTANCE=1` 可关闭）。

### 6.1 多账号隔离

同一个实例可以登录多个 Telegram 账号，每个账号有独立的会话、限速与工作线程。隔离点：

| 维度 | 做法 |
| --- | --- |
| 会话 | 每行 `accounts.session_enc`，独立 client 与 home DC；一个账号失效（`need_login`）只停它自己的 worker |
| 线程 | 每个账号一个 `AccountRuntime`（事件接收、补偿轮询、账号级 flood 冷却、看门狗）；规则级 worker 用 `DeliveryWorker.route_id` 限定自己那条规则的行 |
| 队列 | `claim` 与相册聚合都按 `route_id` 过滤；启动时 `reset_stuck(db, account_id)` 只把自己账号的 `sending` 打回 `pending`，不会打断另一个账号正在发的消息 |
| 限速 | 每账号独立 `RateLimiter`（每目标 0.5 条/秒 + 每账号 20 条/60 秒）与 `send_semaphore` |
| 临时文件 | `data/media/{account_id}/`，启动清目录只清自己那一个，不会删掉别的账号正在上传的文件；删除账号时整个目录一起删 |
| 界面与统计 | `/api/deliveries`、`/api/deliveries.csv`、`/api/stats` 都接受 `account_id`；来源/目标标题用 `(account_id, channel_id)` 作键，两个账号订阅同一频道也不会串标题 |
| 上传上限 | `accounts.is_premium` 决定单文件上限（普通 2 GB / Premium 4 GB）；`_refresh_profile()` 每次心跳 `get_me()` 会刷新它，升级成 Premium 后无需重启 |
| 跨账号越权 | 所有按频道号或主键取数的接口都校验归属：`POST /api/routes` 的来源/目标必须属于该账号，`GET /api/sources?folder_id=` 拿到别的账号的分组时按「分组不存在」返回空列表，`/api/backfills` 与取消任务按规则归属过滤（别人的任务 id 一律 404），`GET /api/destinations` 的规则数/24 小时投递数/最近投递时间都 join `routes` 后按账号过滤 |
| 事件流 | `queued`/`delivered`/`failed` 事件都带 `account_id`；前端概览页只渲染当前选中账号的传输进度与实时事件，`/api/debug/tasks` 的 worker 键是 `账号:规则` |

登录同一个 Telegram 用户（相同 `tg_user_id`）换个手机号再登录会被拒绝（409）：
两份会话会让同一条消息被发两遍。添加账号前请确认目标账号当前没有其它会话在跑同一个数据目录。

## 7. Web 前端

单页应用，构建产物由后端直接托管（`frontend/dist`），不引入任何 UI 框架依赖。

- **设计令牌**：`src/index.css` 用 HSL 变量定义两套配色（`--bg` `--surface` `--fg` `--primary` `--success` …），
  `frontend/index.html` 在首屏渲染前加载 `/theme-init.js`（外置脚本，满足 CSP `script-src 'self'`），
  读 `localStorage["tgcopy.theme"]` 决定是否加 `dark` 类，避免主题闪烁。
  文字对比度按 4.5:1、控件边界与焦点按 3:1 取令牌，`backend/tests/test_theme_contrast.py` 逐对断言。
- **组件库** `src/components/ui/*`：Button / Input / Select / Field / Switch / Badge / StatusDot /
  Card / Table / Tabs / Dialog / Drawer / ConfirmDialog / Dropdown / Tooltip / EmptyState / Skeleton /
  ProgressBar / StatCard / PageHeader / CopyButton / Avatar。列表页统一 skeleton → empty → error 三态。
  交互原语（Dialog / DropdownMenu / Tooltip / Tabs / Switch）建在 Radix 之上：
  焦点陷阱、`aria-*`、键盘导航、portal、滚动锁都由它保证，外观仍由我们的令牌控制。
  详细清单见 `docs/ui.md`。
- **图表** `src/components/charts/*`：AreaChart（24 小时收发，悬停十字线）、Donut（中心数值 + 图例）、
  Sparkline 都是手写 SVG，不引入 recharts 之类的重型依赖；`colors.ts` 是共享的图表配色常量。流量统计页的曲线用 `AreaChart` 的
  `format` 回调把字节渲染成 `12.3 GB`，同一份组件既能画「条」也能画字节。
- **外壳** `src/components/layout/app-layout.tsx`：宽屏为可折叠侧栏（248 ↔ 76px，记忆在 localStorage）+
  顶栏（页面标题、账号选择、WS 状态点、实时速度、队列徽标、主题切换、Ctrl+K 命令面板）；
  窄屏（< 768px）改为抽屉导航。
- **数据层** `src/data/queries.ts` 集中所有 `useQuery` / `useInfiniteQuery`；
  `providers/account-provider.tsx` 管当前账号（`tgcopy.account`），
  `providers/event-stream.tsx` 维持唯一一条 `/ws/events` 连接（断线指数退避重连），
  收到事件后 400ms 批量失效相关查询，并把 `progress` 事件聚合成实时速度与 ETA；
  `providers/theme-provider.tsx` 管亮/暗/跟随系统。
- **页面**：登录/首启、概览、投递记录、**流量统计**、账号、频道分组、目标频道、转发规则、**规则详情**、设置、诊断，共 11 个。
  窄屏（< 768px）把侧栏收成抽屉、底部固定四项导航，投递记录与频道列表换成卡片列表，
  表格的次要列在中等宽度就逐步收起，避免横向滚动。
- **类型契约**：`scripts/openapi.py` 导出 `frontend/openapi.json`，`pnpm gen:api` 用 openapi-typescript 生成
  `src/types.gen.ts`；`types.ts` 里的 `Delivery`/`Stats`/`Route` 等是生成类型的别名，只有 UI 专用类型是手写的。
  `backend/tests/test_openapi_snapshot.py::test_frontend_schema_is_current` 会在快照落后时直接失败；
  CI 的 `make gen-api-check` 还会重新生成 `openapi.json` 与 `types.gen.ts` 后 `git diff --exit-code`，
  防止生成类型悄悄漂移。
- **请求层**：`api()` 默认 30 秒超时，预演/字节比对 120 秒；接受 `AbortSignal` 并与 React Query 的
  `signal` 串起来。超时映射为 `ApiError(0, "请求超时，请检查网络后重试")`，调用方主动取消保持
  `AbortError`，不会被当成失败重试。
- **可访问性**：壳层有「跳到主内容」与 `<main tabIndex={-1}>`；`StatusBar` 连接状态是
  `role="status" aria-live="polite"`，登录错误与 `ErrorState` 是 `role="alert"`；
  `AreaChart`/`Donut` 是 `role="img"` 并带摘要，`Sparkline` 是装饰性 `aria-hidden`。
- **防回归**：ESLint 打开 `react-hooks/rules-of-hooks`（error）。曾经因为把 `useMemo` 写在提前 return 之后，
  账号数据到达时 hook 数量变化，React 抛 #310 卸载整棵树 → 纯白页面。`make lint` 同时跑 ruff、eslint 与
  `tsc --noEmit`，`make check` 再加 pytest。

### 7.1 规则详情与预演

`GET /api/routes/{id}` 一次给出这条规则的全貌：规则本体、它覆盖的频道及其健康度（游标、落后、
`unreadable`、Telegram 给出的封禁理由）、24 小时逐小时收发、实际用到的投递策略计数、
最近 12 条投递与当前失败项。前端据此渲染 `/routes/:id`，不用把七八个接口拼在一起。
越权访问（规则属于别的账号）一律 404，不泄露存在性。

`GET /api/routes/{id}/preview?limit=30` 是「试跑」：取这条规则最近已经发送过的投递，
用运行中的 client 重新读回源消息，然后**按真实管线的顺序**判定一遍 ——
广告评分（`pipeline/spam.py`）→ `transform.matches()` 的内容过滤 → 文案模板渲染，
返回每条会「发送 / 被过滤 / 被当广告拦下」以及原因和分数（相册读不到时是第四种 `unknown`，
见 §3.2.3）。它只读、不发消息，用来回答「我刚加的屏蔽词会不会误杀」。抽样成本约 0.2 秒一条，
30 条约 10 秒；带相册的帖子多一次历史请求。

排查单条消息与它的整帖时用 `GET /api/debug/album?account_id=&channel_id=&msg_id=&floor=1080`：
它跑的就是预演用的 `_post_of()`，返回 `resolved`、整帖 id 列表、每条的 `video_skip_reason`
和整帖的 `post_reason`，用来确认「这张封面图为什么被判整帖跳过」。

### 7.2 投递缩略图

`GET /api/deliveries/{id}/thumb` 返回该条投递源消息的缩略图（JPEG）。
未命中缓存时用运行中的 client 取消息并 `download_media(..., thumb=-1)`，
落盘在 `{data_dir}/thumbs/{account_id}/{channel_id}/{msg_id}.jpg`，
每个账号一个信号量（同一时刻只抓一张），并且走下载节流器，不会因为翻列表把账号送进 FloodWait。
响应带 `Cache-Control: private, max-age=604800`；`prune` 随维护循环删除超过
`THUMB_RETENTION_DAYS`（默认 30 天）的缓存。消息已删、账号离线、Telegram 限流分别对应 404 / 409 / 429。

### 7.3 账号暂停

`POST /api/accounts/{id}/pause` 写 `accounts.paused` 并同步到运行时：
该账号的 worker 每 2 秒检查一次、暂停期间不 claim 新投递，补偿循环直接跳过，
但会话、规则、队列都原样保留；`/resume` 后立刻唤醒 worker 接着跑。
和「限流」不同，暂停是用户的决定，界面上显示为「已暂停」而不是错误。

### 7.4 失败原因聚合与单条处置

投递记录页顶部会把最近 7 天的 `failed` / `skipped` 按**错误码**聚合成一条原因条：
`GET /api/deliveries/reasons` 用 `_reason_code()` 取 `error` 冒号前的大写词
（`FILTERED: 视频短边 540px 低于 1080px` → `FILTERED`，`PROTECTED` → `PROTECTED`），
冒号前不是大写码时退回前 60 个字符，空错误记 `unknown`；同一个码下的不同细节（540px 与 720px）
因此落进一个桶。点击某个码把 `reason=` 加到列表与 CSV 的筛选条件上
（后端用 `Delivery.error.startswith(reason, autoescape=True)`，`%` 与 `_` 不会被当成通配符）。

批量重试 `POST /api/deliveries/retry` 只处理 `failed` 行 —— 被 `FILTERED`/`PROTECTED` 判成
`skipped` 的行不在它的范围内（重试必然再被同一条规则拒掉）。单条处置因此走两个端点：
`POST /api/deliveries/{id}/retry`（已发出或正在发送时 409）把该行改回 `pending`、`attempts=0`、
`next_attempt_at=now()`；`POST /api/deliveries/{id}/skip` 把它标成 `skipped`、`error="SKIPPED: 手动跳过"`，
用来清掉一条永远发不出去的顽固行而不必等 8 次重试。两个端点都只接受单条，
因为它们改的是「这一条」而不是「这一批」。

### 7.5 正文搜索

投递记录页的搜索框原先只匹配来源与目标频道名，能回答「这条从哪来」，回答不了「那条雪山视频是哪一条」。
`deliveries.preview` 在**入队时**存下帖子正文的前 200 个字符（`ingest.preview()`：折叠空白、超长截断加省略号，
纯媒体帖为 NULL），`GET /api/deliveries?q=` 因此是 `来源频道名 OR 目标频道名 OR preview` 的三路 OR。

代价是每行多两百字节，换来的是搜索不必为每次输入向 Telegram 重新读消息（一次 `messages.getMessages`
就是一次真实请求，且会撞 FloodWait）。升级前入队的行没有 preview —— 正文当时没有被保存，事后也无从补齐，
它们仍然可以按频道名搜到；只有升级后入队的行两者都能搜。这是有意的取舍，不是遗漏。

### 7.6 安装到桌面（PWA）

控制台在手机上就是「一个能看队列的页面」，每次都要开浏览器、翻书签。`frontend/public/manifest.webmanifest`
（`display: standalone`、192/512 图标、`theme_color`）加上 `frontend/public/sw.js` 让它可以被装到主屏/桌面，
开起来是一个没有地址栏的窗口。

- **Service worker 只缓存外壳**：`/`（SPA 文档，导航时网络优先、成功即刷新缓存）、`/assets/*`（内容哈希，
  缓存优先）、manifest 与图标（stale-while-revalidate）。`/api/`、`/ws/`、`/rss/`、`/metrics`、`/healthz`
  一律绕过 —— 这个控制台所有数字都来自 API，缓存一个 200 就是在撒谎。断网时导航回落到上一次成功打开的
  外壳，并给出「连不上控制台」的说明页而不是浏览器的恐龙。
- **资产缓存按构建换代**：`ASSETS` 缓存名里带 `__BUILD_ID__`，由 `frontend/vite.config.ts` 的
  `serviceWorkerBuildId()` 在 `closeBundle` 阶段用"产物文件名列表的 sha256 前 10 位"替换；
  `activate` 会删掉白名单之外的缓存，于是每次发版上一版资产整批淘汰。此前缓存名固定为
  `tgcopy-assets-v1`，`/assets/*` 又是缓存优先且从不 prune，每次发版都会给老客户端多留一份约 650 KB 的旧产物。
- **只在生产注册**：`frontend/src/main.tsx` 用 `import.meta.env.PROD` 判断，开发模式注册会把 Vite 的模块图
  也缓存住，与 HMR 打架。
- **缓存头配合**：`main.py` 的 `cache_headers` 给 `/assets/*` 发 `immutable`，其余（含 `/sw.js` 与 `index.html`）
  一律 `no-store` —— worker 脚本必须能立刻更新，否则旧 worker 会一直拿旧外壳。
- **MIME 类型**：Python 的 `mimetypes` 表里没有 `.webmanifest`，SPA catch-all 用 `FileResponse` 发它时会是
  `application/octet-stream`，浏览器因此拒绝安装。`main.py` 在模块导入时 `add_type("application/manifest+json",
  ".webmanifest")`（`backend/tests/test_pwa.py` 守着这一条、`no-store` 与 SPA 深链回落）。
- **前提是 HTTPS**：service worker 只在安全上下文注册；`docs/deploy.md` §5 的反代已经给了证书，直接用域名访问即可。
## 8. 可观测性

`GET /metrics` 输出 Prometheus 文本格式（`tgcopy_up`、`tgcopy_account_online`、
`tgcopy_account_paused`、`tgcopy_account_flood_seconds`、`tgcopy_accounts_online`、
`tgcopy_accounts_total`、`tgcopy_queue{status}`、`tgcopy_queue_oldest_seconds`、
`tgcopy_deliveries_24h{status}`、`tgcopy_sources{state}`、`tgcopy_routes_enabled`、
`tgcopy_traffic_cycle_bytes{direction}`、`tgcopy_host_traffic_cycle_bytes{direction}`、
`tgcopy_traffic_quota_ratio`、`tgcopy_traffic_forecast_ratio`、`tgcopy_traffic_pending_buckets`）。
一次抓取只查一次 SQLite 加内存里的运行时状态，不发任何 Telegram 请求。
`tgcopy_queue{status}` 与 `tgcopy_queue_oldest_seconds` 只统计**启用中**规则的投递：
被停用的规则会把队列原地冻结（界面上显示「已冻结」），这些行不该让队列年龄告警一直响。

`tgcopy_queue_oldest_seconds` 现在只算**到期未跑**的行（`next_attempt_at <= now`），另有一个
`tgcopy_queue_waiting` 数「存在但还没到期」的行。原先它取的是所有 pending 行的最小
`created_at`，于是一条因为退避或评论帖 20 分钟延迟而安分等着的行也会被算成「积压 31 分钟」——
实测出现过 `tgcopy_queue_oldest_seconds` 1902 秒而同一条 SQL 查「已到期」行是 0 条。
两个数字合起来才说明问题：年龄大 = 有活干不动，`waiting` 大而年龄 0 = 只是在等重试时间。
`METRICS_TOKEN` 为空时这个端点**根本不存在**（404），配置后必须带
`Authorization: Bearer <token>`（或 `?token=`），否则 403 —— 指标里含账号数量与队列深度，
不该对公网裸奔。抓取与告警的完整配置见 `docs/deploy.md` 的「监控（Prometheus 抓取）」。

这两个计数（以及面板每 5 秒轮询一次的 `GET /api/stats`）都是对 `deliveries` 的按状态聚合，
所以表上有四条索引：`(status, sent_at)`、`(status, updated_at)` 供 `count(*)` 走 SEARCH，
`(sent_at)`、`(updated_at)` 让 24 小时窗口那个 `OR` 能用 SQLite 的 `MULTI-INDEX OR`。
加之前 2531 行就要全表扫（`SCAN deliveries`，0.7–1.6 ms/次）；数据只增不减，扫描成本会跟着
保留期一起长。新库由 Alembic 初始 revision `0001` 直接建索引；没有版本表的旧 /data 卷
由 adoption 里的 `_add_missing_indexes()` 补建一次（幂等，按名字检查），之后的索引变更走新的 revision。

### 8.1 流量计量

云主机的带宽额度按「进出这台机器多少字节」计费，而一次转发最多会产生四段流量：下载源媒体、
上传到目标、下载缩略图、以及重传时的封面上传。计量因此不放在投递流程的某一步，而是放在
**唯一的字节漏斗**上：`Sender._chunk`（所有分片下载，含并行、小文件、测速）、
`upload.save_part` / `upload_file`（所有上传，含分片与流式）、`thumbs.fetch`（缩略图）。
每段字节都带 `(account_id, route_id)` 记账，`route_id=0` 表示不属于任何规则（缩略图、预览、测速）。

- **归属靠 ContextVar**：`obs/traffic.py` 定义 `CURRENT_ROUTE` / `CURRENT_DELIVERY`，
  worker 在 `_handle` 里设好再发送，`Sender._count` 只读上下文——这样发送器不必知道自己在哪条规则里跑，
  也不会把并发的两条规则记混。
- **内存聚合 + 定时落盘**：字节先进 `TrafficMeter` 的字典（键是账号 + 规则 + 小时），
  每 `TRAFFIC_FLUSH_SECONDS`（默认 30 秒）合并成一次 UPSERT；写库失败把桶放回内存下次重试，
  上限 4096 个桶，溢出丢最旧的并记一条 warning。停机（部署、换代理）时
  `RuntimeManager.stop_all()` 会做最后一次 flush，所以只有被 SIGKILL 才会丢这 30 秒——此前每次 `up -d` 都丢一批，
  一天下来项目口径比投递行少 0.94 GB（`traffic_buckets` 124.26 GB vs `deliveries.down_bytes` 125.20 GB）。
- **投递级数字**：`CURRENT_DELIVERY` 让 `_finish` / `_release` 取走这条投递的字节，
  累加进 `deliveries.down_bytes` / `up_bytes`；评论帖跨多次尝试，数字因此是累加的。
- **计费周期**：`traffic_store.cycle_window` 按 `TRAFFIC_TIMEZONE` 的本地时区切月，
  `reset_day` 支持 1–31（短月夹到月末），默认 1 号 0 点。配额方向可选出站/入站/合计，
  默认出站——多数厂商只对出站计费。
- **宿主机口径**：容器读不到宿主机计数器（procfs/sysfs 的 net 视图按读取者 netns 解析），
  所以由宿主机的 cron 跑 `scripts/host-traffic.sh` 推样本到 `POST /api/traffic/host`
  （Bearer 复用 `METRICS_TOKEN`）。应用只存累计值与相邻差值，重启不丢数，机器重启
  （`boot_id` 变化）时重设基线。配额既可按项目口径（`traffic_buckets`）也可按宿主机口径
  （`host_samples`）算，界面会标出用的是哪个；「项目外流量」= 宿主机**实测**总量 − 本项目总量，
  不含手动校准的偏移量（偏移量代表计量开始前或按厂商面板补的字节，不是别的程序的流量）。
- **校准**：厂商面板的数字比载荷字节大 2–5%（协议头、重传），还含本机其他软件。
  手动校准存的是「偏移量」而不是改样本，只对当前周期有效，跨月自动失效。
- **燃尽预测**：`traffic_store.forecast()` 用「本周期已用 ÷ 已过时间」外推到整个周期，
  回答的是「按这个速度，重置前够不够」，而不是「已经用了多少」——同样的 30%，在周期第 27 天很安全，
  在第 2 天就是告急。预测只在周期跑满 6 小时后给出（更早的数据里一次相册下载就能把日速率拉高十倍），
  同时给出剩余量与「大约几天后见底」；界面上超配额时打一条警告，`/metrics` 暴露
  `tgcopy_traffic_forecast_ratio`（外推值 ÷ 配额，> 1 表示按当前速度会超）。
  预测含校准偏移量：它代表我们对手上数字的最佳估计，而不是某个可以单独剔除的项。

### 8.2 硬盘占用

云主机的系统盘通常只有几十 GB，而这个项目自己会占几类东西：SQLite 主库与 WAL、自动备份的
数据库快照（`data/backups`，见 §8.4）、投递详情里的缩略图缓存、下载过程中的临时媒体文件、
RSS 订阅的对象仓库（`data/rss`，只增不减，原图按天数清理），以及轮转的运行日志（`data/logs`，见 §8.5）。
最后一类（Docker 镜像与构建缓存）不属于本项目，却往往是这块盘上最大的一块，所以界面把它单独列出来。

- **命名卷就是宿主机盘**：`docker-compose.yml` 用命名卷 `tgcopy-data:/data` 挂数据目录，
  所以容器里 `statvfs` 报的就是宿主机根盘的容量，运维看到的剩余空间与 `df` 一致；
  容器读不到 Docker 本身（没有挂 socket），镜像与构建缓存由宿主机脚本上报。
- **一次遍历，七个分类**：`obs/disk.py` 用一次 `os.scandir` 走完数据目录，按顶层名字归类为
  `database`（`tgcopy.db` 及 `-wal`/`-shm`/`-journal`）、`backups`（`data/backups` 下的快照）、`thumbs`、
  `media`、`rss`（内容寻址的订阅对象仓库）、`logs`（轮转的应用日志）、`other`；
  文件数到 `MAX_FILES`（20 万）就停下并把结果标成 `partial`，界面会说明这是下限。
- **在工作线程里跑，并缓存 30 秒**：`/api/traffic` 每 30 秒被前端轮询一次、`/metrics` 又被
  Prometheus 抓取，目录扫描不能占用事件循环；两者共用同一份缓存，阈值是 85%（注意）与 95%（告急）。
- **宿主机上报**：同一个 cron 脚本用 `df -Pk` 取文件系统、用 `docker system df` 取镜像/容器/
  卷/构建缓存，随网卡计数一起 POST；应用把整段 JSON 存进 `host_samples.disk_json`。
  只上报计数的旧脚本不会把已经上报过的磁盘数字抹掉——`host_disk` 会往回找最近一条带 payload 的样本。
- **清理**：缩略图按 `THUMB_RETENTION_DAYS`（30 天）在维护循环里删除；投递记录按
  `DELIVERY_RETENTION_DAYS` 删除，数据库文件随之在下次 VACUUM/重建时收缩。真正能一次回收几 GB 的是
  宿主机的 `docker image prune -af` 与 `docker builder prune -f`，界面只给命令、不代替运维执行。

### 8.3 投递耗时分解

一条投递「慢」有两种完全不同的原因：在队列里等（前面压着大相册、规则被限流），或者自己传得慢。
`deliveries` 因此记三个时间点与一个计时器：

- `received_at`：入队时刻。
- `first_claim_at`：**第一次**被 worker 认领的时刻，只写一次。原来的 `started_at` 每次重试都会
  被覆盖，一条失败三次的行看起来只等了十秒——现在排队耗时（`first_claim_at - received_at`）不再被
  重试洗掉。
- `busy_ms`：`_handle` 在 `_process` 外面掐表，把这一**次**尝试实际花掉的毫秒数累加进行上，
  重试之间的退避不算。`(down_bytes + up_bytes) / busy_ms` 就是这个条目自己的真实吞吐。
- `sent_at`：发完的时刻，端到端延迟 = `sent_at - received_at`。

`GET /api/stats` 的 `queue_median_seconds` / `transfer_median_seconds` 改用这两个新数字：
排队取 `first_claim_at`（老行回落到 `started_at`），传输取 `busy_ms`（老行回落到 `sent_at - started_at`），
均按中位数 + p95 报，均值会被几条重试几小时的行拉爆。投递详情抽屉里显示「排队耗时 / 处理耗时 / 均速」三项，
列表页不显示——同一个页面已经在报 24 小时的中位数，单条要看细节时再打开抽屉。

### 8.4 自动备份

`GET /api/system/backup` 得靠人想起来点，而 SQLite 主库是整个部署里唯一重建不出来的东西
（会话密钥、分组、规则、投递历史、RSS 条目都在里面）。`obs/backup.py` 因此每 `BACKUP_INTERVAL`
（默认 86400 秒）自己写一份到 `{DATA_DIR}/backups`。

- **在线复制**：用 `sqlite3` 的 backup API（`file:...?mode=ro` 打开源库），WAL 模式下不用停机、
  也读不到半个事务；先写 `tgcopy-*.db.tmp` 再 `os.replace`，所以轮转与下载永远看不到半份文件。
- **轮转只认自己的名字**：`NAME_RE = ^tgcopy-\d{8}-\d{6}\.db$`，按名字倒序保留最近 `BACKUP_KEEP`
  （默认 14）份，其余删除；手动放进目录的其它文件（比如 `tgcopy-manual.db`）一律不动，且至少留一份。
- **启动时机**：`_backup_loop` 先 `sleep(min(300, interval/4))`，别和启动扫描抢请求；失败只写
  `RuntimeManager.backups.last_error` 并记一条 exception，下个周期再来，不会把循环打死。
- **Postgres**：`database_url` 不是 SQLite 时 `backup_once()` 直接返回 None（`POST /api/system/backups`
  回 500 带原因），备份交给 `pg_dump`——不要去猜别人的连接串。
- **界面**：设置页「自动备份」卡显示上次时间、占用、份数，可以立即备份、下载、删除；
  `data/backups` 在硬盘分类里单独统计（§8.2）。「上次备份」在进程内状态为空时回落到目录里最新那份的时间
  ——每次重启后内存状态都是空的，界面不该对着六份快照说「尚未运行」。回落写在
  `api/routes_system._backup_state()` 一处，设置页的 `/api/system/backups` 和诊断页的
  `/api/system/info` 都走它：两个页面读同一份事实，才不会一个说「今天备份过」、另一个说「从未运行」。
- **恢复**：停容器 → 把选中的快照放回 `/data/tgcopy.db`（先删掉同目录的 `-wal`/`-shm`）→ 启动。

### 8.5 运行日志落盘

容器每次 `docker compose up -d` 都会重建，`docker logs` 里只剩当前这次运行：昨天出过的错在审计时已经
看不到，只能凭猜测。`obs/logfile.py` 因此把日志同时写到 `{DATA_DIR}/logs/tgcopy.log`。

- **体积可控**：`RotatingFileHandler`，2 MB 一份、保留 5 份（共 12 MB），写满就轮转成 `tgcopy.log.1`…；
  写不进去（只读卷、权限）时只记一条 warning，绝不影响启动。
- **同一进程只挂一个**：`install()` 记住自己挂的那份，路径不变就复用、变了先摘掉旧的再挂新的
  （测试里每个 app 一份数据目录，不会累积成几百个 handler）。
- **界面上看得见**：`data/logs` 在硬盘分类里是独立的 `logs` 一行（§8.2），不会混进「其它文件」。
- **噪声不占 WARNING**：`obs/logfilter.py` 挂在控制台、环形缓冲、文件三个 handler 上，只拦 telethon
  传输层那两种已知无害的告警（`Server closed the connection…`、`Disconnected`）——客户端一秒后自己
  重连，管线完全不受影响。被拦下的行不写盘，但会计数：维护循环每次 `take()` 一次，非零就记一行
  `transport: N socket warning(s) suppressed since the last pass`，同时写进 `maintenance.quiet`。
  24 小时日志里 3 条这样的行曾是 WARNING 总数的三分之一，删掉它们之后「有 WARNING」就等于「有缺陷」。
- **健康检查不写访问日志**：uvicorn 的 access logger 有自己的 handler，`configure_logging` 会调用
  `logfilter.install_access()`，把 `HealthCheckNoise` 挂到 `uvicorn.access`：只丢弃路径恰好为
  `/healthz`（含查询串）的记录，`/metrics` 与其它访问日志保留；不计入 transport 的 `take()` 计数。
  容器 30 秒一次探针，6 小时约 707 条，删掉后访问日志只剩真实请求。
- **看日志**：`docker exec tg-copy tail -n 200 /data/logs/tgcopy.log`，或者直接读宿主机卷里的同一路径。

## 9. RSS 订阅

一个订阅就是一组频道：在「RSS 订阅」页勾选账号关注的若干频道，生成一个只读地址，任何阅读器都能订阅，
不需要登录本系统。**订阅与转发规则完全解耦**——没有规则也能订阅，一条规则可以没有订阅，删掉规则也不影响订阅；
条目按发布时间混排，与投递是两条独立路径（**订阅只读取，不写目标频道**）。

### 9.1 数据与地址

- `rss_feeds`：`token`（32 位十六进制，本身就是凭据）、`account_id`、`enabled`、
  `title/description/language`、`max_items`、`include_media`、`media_max_bytes`、`block_ads`、
  `fetch_count`、`last_fetched_at`、`seeded_at`。旧的 `route_id` 列仍在表里（历史数据），新订阅一律写
  `NULL`，代码不再读它。
- `rss_feed_sources`：订阅与频道的多对多（`feed_id + source_id` 唯一）。频道用 `sources.id` 引用，
  所以「同一条频道被两个账号分别关注」是两条独立的来源，各自订阅互不影响。
- `rss_items`：`(feed_id, src_channel_id, src_msg_id)` 唯一，保存标题、正文、HTML、媒体清单、发布时间与
  `edited_at`。**`max_items` 只是「订阅默认显示多少条」，不是删除条件**：条目按
  `RSS_ITEM_RETENTION_DAYS`（默认 30 天）保留，滚出窗口的旧条目仍可用 `?before=` 取回。
- `rss_media`：媒体仓库的索引（`feed_id/item_id/idx/variant/sha1/ext/mime/size/expires_at`），
  **故意没有外键**——条目被清理之后这一行仍要存活，否则几个月前收藏的图片地址会失效。
- 地址 `/rss/<token>.xml`。令牌可旋转（换新即吊销旧的），订阅停用后该地址直接 404。
  条目的 `guid` 用「频道 + 消息 ID」而不是地址，所以换令牌不会让阅读器把旧条目当新的重放。

### 9.2 条目从哪来

- **实时与补偿**：`Ingestor.enqueue` 在**同一个事务**里，给**该来源所属的每个订阅**各写一条
  （`rss_store.feeds_for_source`），所以一个频道被多个订阅覆盖时各写各的、互不影响。
  订阅没有规则可以继承过滤条件，因此它**只丢弃服务动作消息（入群/置顶之类）和自己拦下的广告**
  （`rss_feeds.block_ads`，默认开）——视频质量下限、规则的 `filter_json` 都是「投递」的取舍，
  不会让订阅缺条目。这带来一个有意为之的差异：订阅里可能有目标频道里没有的低清视频。
- **自动补齐历史（seed）**：新订阅建立时一条条目也没有，阅读器会看到空文档。订阅**第一次被打开或被阅读器
  抓取**时（`rss_feeds.seeded_at` 为空）系统自动补齐一次：逐个频道读最近的历史
  （`get_messages(peer, limit=...)`，读的消息数是想要帖子数的三倍——相册一条帖子最多十条消息，
  按帖子数读消息会只拿到十分之一的窗口；每个频道读之前先向账号的历史节奏器要一个名额，
  拿不到节奏器时才退回固定间隔 0.4 秒），按发布时间倒序写到
  `min(RSS_SEED_LIMIT, max_items)` 条为止。单个频道读失败只记 warning，不中断整个补齐。
  每个频道都从**本订阅已存条目的最旧消息再往前读**（`max_id`）：重复读最新的消息只会把已经存过的帖子再找一遍，
  窗口永远填不满。
  窗口已满时**不发任何历史请求**，直接标记完成。也可以手动 `POST /api/rss/feeds/{id}/seed`。
  判断「窗口已满」只看**本订阅频道内**的条目数（`count_items(channels=...)`）：别的频道、或者上一个被删订阅
  留下的行，都不能冒充本订阅的历史，否则补齐会被跳过，订阅永远只有实时写入的那几条。
- **取消勾选一个频道**：它的条目**不会被删**（旧链接要能继续用），但立刻从文档、计数和「窗口是否已满」里
  消失（`items(..., channels=...)`）；重新勾上就都回来。反过来，从别的订阅继承来的行永远不会出现。
- **补历史（backfill）不入订阅**：那件事的语义是「把几个月前的帖子重新投递」，读者不需要跟着回放。
- **编辑**：同一个 `(feed, channel, message)` 再次被记录且正文或标题真的变了，会原地更新并置 `edited_at`
  （`guid` 不变，`pubDate` 保持首发时间），feed 里多一个 `atom:updated`。HTML 与媒体清单每遍都会重建，
  它们变化不算编辑。
- **什么算附件**：只有真正的 `MessageMediaPhoto` / `MessageMediaDocument` 才算（`transform.attachment()`）。
  Telethon 的 `Message.photo` 对**链接预览**里的图片也会给值，按属性判断会把一条纯文字帖子记成「带一张图」：
  feed 于是发布一个永远只能 404 的 `media:content`，阅读器显示破图；投递侧 `require_media` 也会放行这条
  纯文字帖。历史条目用 `POST /api/rss/feeds/{id}/repair` 重读消息、删掉假附件（可重复执行，
  索引不再存在的媒体行一并删掉，好让对象被回收）。

### 9.3 媒体：三层对象

| 层 | 地址 | 存哪 | 生命周期 |
| --- | --- | --- | --- |
| 小图（480px） | `/rss/<token>/thumb/<item>/<idx>` | 本机对象仓库 | **条目还在就永久**（条目按 `RSS_ITEM_RETENTION_DAYS` 删时一起走） |
| 原图 | `/rss/<token>/media/<item>/<idx>` | 本机对象仓库 | `RSS_ORIGINAL_DAYS`（默认 15 天） |
| 视频/音频/文件 | `/rss/<token>/media/<item>/<idx>` | 不落盘，按需从 Telegram 流式读 | 消息还在就能取 |

- **为什么必须落盘**：Telegram 没有可长期引用的直链——下载走 MTProto 加密块、`file_reference` 会过期、
  `upload.getWebFile` 不返回 URL；频道消息本身也可能被删除。想让图片「一直能显示」，只能自己留副本。
- **一次下载、两份产物**：`rss/capture.py` 把原图读一遍，同时写原图与 480px 小图（Pillow，LANCZOS +
  progressive JPEG；本来就小于 480px 的图直接复用字节，避免二次压缩掉画质）。
- **入库时就预热**：`rss/warm.py` 的 `Warmer`（2 个 worker）在条目写入后立即抓取——消息一旦被删就再也拿不到
  字节，等读者来要就晚了。它走账号的同一个 `download_gate`/pacer，属于后台杂务；被 FloodWait 就退避重试两次。
  **预热与「是否保留原图」无关**：小图才是永久承诺。
- **非图片附件**：`kind` 不是 photo、mime 也不是 `image/*` 的附件（PDF、压缩包、音频）没有像素可缩，小图取 Telegram
  自己的预览（`document.thumbs`，与视频封面同一条路径）；对象仓库里的扩展名与内容类型按文件名后缀决定——曾经一律
  按 `jpg` 落盘，一个 2.7 KB 的 7z 成了 `<sha1>.jpg`，还让 Pillow 每次抓取都报 `cannot identify image file`。
- **内容寻址**：文件放 `<DATA_DIR>/rss/objects/<sha1 前两位>/<sha1>.<ext>`，同一张图跨订阅只存一份；
  面板上的「N 个文件 / X MB」是**按 `(sha1, ext)` 去重后的磁盘事实**，不是行数——一张图被十个条目引用仍算一个文件
  （按行统计会把 59 MB 的仓库报成 109 MB）；
  规范地址 `/rss/<token>/f/<sha1>.<ext>`（带令牌前缀，不新增无鉴权路径）。
- **原图过期后 301 → 小图**（不是 404）：`/media/` 找不到原图时跳转到 `/thumb/`，阅读器里的旧链接继续显示
  小图。彻底没有（消息被删且从未落盘）才 410。
- **流式兜底**：视频与超过 `RSS_ORIGINAL_MAX_BYTES_PER_FILE` 的附件不落盘，`/media/` 用 `Sender.read_range`
  从 Telegram 现取，复用账号闸门、pacer、限流窗口与流量计量（订阅没有规则，流量记在 `route_id=0` 的「未归属」
  桶，仍计入账号总量）；支持 `Range`（206 +
  `Content-Range`，越界 416）。
- **并发与上限**：每个账号同时进行的订阅下载数由 `RSS_MEDIA_CONCURRENCY`（默认 2）限制；附件大小受订阅自己的
  `media_max_bytes` 与全局 `RSS_MEDIA_MAX_BYTES` 双重限制（生效值取较小者），超限直接 404 而不是先开始传输
  再中断。界面上的上限输入框以服务器上限为最大值——把订阅设得比服务器还大不会生效，所以接口在响应里带
  `media_max_bytes_limit` 让前端夹住。

### 9.4 保留与清理

四条规则，顺序固定（`rss/retention.py` 的 `prune_once`，由 `RuntimeManager._rss_prune_loop` 每
`RSS_PRUNE_INTERVAL`（默认 900 秒，下限 300）执行一次）：

1. **条目要两个日期都过期**：`published_at`（帖子发布时间）与 `created_at`（入库时间）都早于
   `RSS_ITEM_RETENTION_DAYS` 的 `rss_items` 才删除。只看帖子日期会清空「关注了一个一年没更新的频道」：
   自动补齐读进来的 50 条历史全都早于窗口，下一轮扫描就把它们全删了，读者拿到一个永远空着的订阅。
2. **跟着条目走的媒体行**：`drop_orphan_rows` 删掉 `rss_media` 里已经找不到对应条目的行。条目的 URL 一旦消失
   就再也解析不出来，留着这些行只会让文件永远「有人引用」而删不掉（`rss_media` 故意没有外键，级联指望不上）。
3. **原图按年龄再按预算**：先删 `expires_at` 已过的原图，再在总量超过 `RSS_ORIGINAL_MAX_BYTES` 时从最旧的删起。
   小图不参与这一步——**小图的寿命等于它的条目**：条目还在，图片就永远在；条目被第 1 条删掉，行和文件一起走。
4. **无人引用的文件**：`sha1` 已无 `rss_media` 行引用的对象才 `unlink`（跨订阅共享，删之前必须查引用）；
   另有 `sweep_orphans` 清掉「写完对象、事务没提交」的残骸（只碰 1 小时前的文件）。

订阅里 `?limit` 的窗口与保留期完全解耦：窗口只决定默认显示多少条，保留期决定历史能回溯多久。

删订阅走 `rss_store.drop_feed`：显式删条目、删媒体行、再删订阅本身。SQLite 的外键级联不能当唯一保障——
`rss_feeds` 重建表时要在事务里切 `PRAGMA foreign_keys`，而 pragma 在事务内是空操作，连接会带着「外键关闭」
回池（`Database.migrate()` 的 adoption 路径因此结尾 `engine.dispose()`）；更糟的是 SQLite 会复用最大的行 id，残留条目会被
下一个订阅原样继承。

### 9.5 HTTP 语义

- `GET|HEAD /rss/<token>.xml`：
  - `?limit=N`（默认 `max_items`，上限 `RSS_FEED_LIMIT_MAX`=500）、`?before=<item id 或消息 id>`、
    `?since=<unix 秒>`、`?order=asc|desc`。下游停机一天后可以用 `?limit=200&before=...` 往回补，不需要重新订阅。
  - 条件请求：`If-None-Match` 优先，其次 `If-Modified-Since`（两者都 304）。`Last-Modified` 取
    `max(published_at, edited_at)`。
  - `HEAD` 返回与 `GET` 相同的头（含准确的 `Content-Length`）但空体。FastAPI 的 `APIRoute` 不会自动补 HEAD，
    所以路由上显式声明了 `methods=["GET", "HEAD"]`。
- `/rss/<token>/thumb/...`、`/f/...`：`Cache-Control: public, max-age=31536000, immutable` + `ETag` +
  `Last-Modified`（内容寻址，文件永不改写）。
- `/rss/<token>/media/...`：原图命中同样的强缓存；流式分支 `private, max-age=3600`。
- `/rss/<token>/health`：条目数、最后入库时间、媒体文件数与字节、最老媒体日期、保留天数，`no-store`。
- **管理接口**（需要登录 + CSRF）：`GET|POST /api/rss/feeds`（列表按 `account_id` 过滤，创建要传
  `source_ids`，1–500 个）、`GET|PATCH|DELETE /api/rss/feeds/{id}`、`POST /api/rss/feeds/{id}/rotate`、
  `POST /api/rss/feeds/{id}/seed`、`GET /api/rss/channels?account_id=&q=`（频道选择器，附带每个频道
  已被哪些订阅收录）。`PATCH` 用 `model_fields_set` 区分「没传」和「传 null」；改频道走 `source_ids`，
  全量替换。
- **条目预览**：`GET /api/rss/feeds/{id}/preview?limit=8` 返回阅读器会收到的最近若干条（标题、来源频道、
  媒体类型、描述、t.me 深链）。订阅地址本身只吐 XML，浏览器打开是一坨标记，看不出订阅是空的还是被保留策略
  清空了；这个接口把「读者看到什么」搬到界面上。它只读 `rss_items`，不发 Telegram 请求。
- **不完整的路径一律 404 JSON**（`/rss/...` 末尾有 catch-all）：以前 `/rss/<token>/media/203` 会落到 SPA 兜底，
  返回 200 + `index.html`，`<img>` 于是显示一张破图。
- **缩略图缺图时给一张空白像素**（1×1 透明 PNG，200，`Cache-Control: public, max-age=3600`）：
  读者会把媒体地址缓存很久，条目丢了附件（链接预览被误记成照片、消息被频道删除）之后，
  那个地址还在它的缓存里；404 在页面上是一张永久破图，空白像素不是。短 max-age 是为了让
  稍后真的抓到的小图在一小时内替换掉它。**令牌无效仍是 404**（那是吊销，不是丢图），
  对象行存在但文件没了仍是 410。
- `/rss/favicon.ico` 返回 204：阅读器会顺手要一个，以前它落进 catch-all 变成 404 噪音。

### 9.6 缓存与反代

- `/rss/` 前缀被排除在 `cache_headers` 的 `no-store` 之外，否则 ETag/304 与阅读器缓存全部失效。
- ETag 只随**内容**变化（条目数、最新条目 ID、标题/描述/语言/条数上限/编辑状态的指纹），**不含 `updated_at`**：
  每次抓取都会 `fetch_count + 1` 并顺带刷新 `updated_at`，用它算 ETag 会让每次轮询都像「有新内容」，304 永远
  不会发生。
- 地址里的域名来自 `PUBLIC_BASE_URL`：uvicorn 默认只信任来自 127.0.0.1 的 `X-Forwarded-*`，反代在容器外时
  不显式设置会生成容器内部地址（见 `docs/deploy.md` §5）。
- 反代要关掉缓冲（`proxy_buffering off`）才能让 `Range` 与大文件流式生效。

### 9.7 迁移与回滚

- **schema 版本由 Alembic 管理**：初始 revision `0001`（`backend/app/db/migrations/versions/0001_initial_schema.py`）
  建 17 张表。启动时 `Database.migrate()` 分三路：空库 `upgrade head`；已有业务表但没有 `alembic_version`
  的老库先做一次性 adoption（`Base.metadata.create_all` 补缺表 → `legacy.adopt_legacy_schema` 补列/索引、
  重建 `rss_feeds`、回填来源 → `stamp 0001`）；已有版本号的库只 `upgrade head`。
  adoption 之后 `engine.dispose()`：`rss_feeds` 重建时 `PRAGMA foreign_keys=OFF` 会留在池化连接上。
- **从「每条规则一个订阅」升级过来**：旧库由 adoption 里的 `_relax_rss_feed_route` 完成——把
  `rss_feeds.route_id` 重建成可空（SQLite 不能就地删 NOT NULL，只能建新表、拷数据、改名、重建索引；
  重建期间关掉外键，否则 `DROP TABLE` 会级联清空条目），`_backfill_rss_feed_sources` 再给每个还挂着规则的
  旧订阅补上 `rss_feed_sources`（来源规则的 `source_id`，或分组里的全部频道）。两者都是幂等的。
  新库由 `0001` 直接建可空列，不再需要重建。旧地址与旧条目完全不受影响。
- **CLI**：`alembic -c backend/alembic.ini current|history|upgrade head|downgrade base`；容器内要带
  `DATA_DIR=/data`（或 `DATABASE_URL`），否则 `env.py` 会落到默认的 `data/tgcopy.db`。
  升级前先备份数据库，见 `docs/deploy.md`。
- `scripts/rss-migrate-media.py` 把旧的投递缩略图缓存（`data/thumbs/<account>/<channel>/<msg>.jpg`）迁进对象
  仓库：按 `(channel, message)` 匹配 `rss_items`，只认该条目的媒体槽；可重入（按 `sha1` 写对象、槽唯一），
  `--dry-run` 只统计不写。用法：`docker exec -i tg-copy python scripts/rss-migrate-media.py --dry-run`。
- **回滚**：镜像用 rollback 标签回滚，旧代码忽略新增的列/表即可；**不要在生产库上跑
  `downgrade base`**——`0001` 的 downgrade 会删掉全部 17 张表，只适用于空库或测试。
## 10. 媒体库

媒体库复用同一条 Telegram 会话，但和「转发规则」是两条独立管线：规则读频道、投递到频道；
媒体库读宿主目录、写指定频道，再由 WebDAV 读回。

- **索引**：`libraries` / `library_watch_sources` / `library_files` / `library_parts` /
  `library_jobs` / `library_traffic`。目录树不是 Telegram 的文件夹，而是 `rel_path` 的前缀；
  分片顺序是 `parts_json.idx`。
- **扫描**：`library/scanner.py` 只读宿主目录，拒绝符号链接逃逸、隐藏段和 `..`；
  单次扫描有文件数上限。`scan_source()` 支持库外监听根、`media`/`all` 范围，并过滤
  `.part`、`.!qB` 等下载器临时文件。
- **自动上传源**：`library_watch_sources` 允许一个库绑定多个 qBittorrent/刮削器目录；
  `LibraryWorker` 按源稳定判断后入队，`library_files.source_path` 记录真实源文件，
  校验通过后删除源文件并保留源根。
- **分片**：默认非 Premium 1900 MiB、Premium 3900 MiB，对应 Telegram 的 4000/8000 part 上限；
  每个 part 是独立 document，caption 带 `#tgcopy k=<sha16> p=<i>/<n> s=<bytes>`，用于重启认领。
- **上传**：`LibraryWorker` 单任务串行、文件级并发；`Sender.upload_library_range()` 复用账号的
  `upload_governor` / `upload_gate` / 流量计量；`send_library_document()` 只发 document，不再走
  规则的媒体类型推断。
- **校验**：`size` / `sample`（首中尾 1 MiB）/ `full`（逐 part SHA-256）；校验通过才把文件标为
  `done`，失败不删本地文件。
- **读取**：`LibraryStreamer` 按 `parts_json` 定位 part，`ChunkCache` 以 4 MiB 块做单飞和 LRU；
  缓存未命中时用 `Sender.read_range()` 从 Telegram 读，复用下载闸门与限速。
- **协议**：`library/webdav.py` 暴露 `/dav/` 总挂载（库名子文件夹）和 `/dav/{library_id}/...` 单库地址，支持 Range、PROPFIND、ETag、写入（按库开关）和
  Basic/Bearer token；写方法按全局开关与库 `writable` 放行。
- **消费端**：OpenList 用 WebDAV 存储直接读写 `/dav/`；Jellyfin 用 stock rclone 只读挂载 `/dav/`。
  不引入 Teldrive、PostgreSQL 或第二套 Telegram 会话。

## 11. 关键文件

| 文件 | 职责 |
| --- | --- |
| `backend/app/main.py` | 应用装配、lifespan、静态托管、CSRF 中间件 |
| `backend/app/telegram/login.py` | 登录状态机（发码/验证码/2FA/邮箱码/冷却） |
| `backend/app/telegram/folders.py` | 分组枚举、频道同步、发帖权限判定 |
| `backend/app/telegram/runtime.py` | 账号运行时：事件、相册缓冲、补偿、worker 管理 |
| `backend/app/pipeline/ingest.py` | 路由匹配、过滤、去重、入队、游标推进 |
| `backend/app/pipeline/deliver.py` | 三种投递方式与降级 |
| `backend/app/queue/worker.py` | 队列消费、退避、暂停、FloodWait |
| `backend/app/pipeline/preview.py` | 规则试跑：重读源消息、按管线顺序判定 |
| `backend/app/rss/store.py` | 订阅与条目的读写、窗口查询、按天裁剪、深链与计数 |
| `backend/app/rss/render.py` | RSS 2.0 + content/media/atom 命名空间的 XML 渲染、ETag 与 Last-Modified |
| `backend/app/rss/media.py` | 订阅媒体的 Range 解析、消息解析缓存、流式读取与并发闸门 |
| `backend/app/rss/assets.py` | 内容寻址对象仓库：写入/读取、480px 缩放、按年龄与预算清理 |
| `backend/app/rss/capture.py` | 一次下载产出原图 + 小图，短读与超限判定 |
| `backend/app/rss/warm.py` | 入库即预热的后台队列（2 worker，FloodWait 退避重试） |
| `backend/app/rss/retention.py` | 条目保留、原图过期、无引用文件清理的编排 |
| `backend/app/api/rss/public.py` | 公开面：`/rss/<token>.xml`、`/thumb`、`/media`、`/f`、`/health`、favicon 与 404 兜底 |
| `backend/app/api/rss/admin.py` | 管理面：`/api/rss/*` 订阅 CRUD、token 轮换、预览、立即补历史、频道候选 |
| `backend/app/api/rss/common.py` | 两面共用：缓存常量与 304 判定、对象服务、token 查表、序列化、缩略图抓取 |
| `backend/app/api/rss/seeding.py` | 首次抓取的后台种子编排：去重、重试、窗口计算 |
| `backend/tests/test_api_contract.py` | 出站契约：时间戳必须带 `Z`、401 错误体结构 |
| `backend/app/rss/seed.py` | 订阅首次抓取时按频道补齐最近历史 |
| `scripts/rss-migrate-media.py` | 旧缩略图缓存迁入对象仓库（可重入、支持 `--dry-run`） |
| `backend/app/telegram/thumbs.py` | 投递缩略图的抓取、缓存与清理 |
| `backend/app/obs/metrics.py` | `/metrics` 的指标渲染 |
| `backend/app/obs/traffic.py` | 流量计量器：ContextVar 归属、内存聚合、定时落盘 |
| `backend/app/traffic_store.py` | 计费周期、配额与校准、宿主机样本（含磁盘快照） |
| `backend/app/api/routes_traffic.py` | 流量总览、配额设置、校准、宿主机上报 |
| `backend/app/obs/disk.py` | 数据卷容量与项目占用分类（一次遍历、30 秒缓存） |
| `backend/app/obs/backup.py` | 数据库快照：在线复制、名字校验、按份数轮转 |
| `frontend/public/sw.js` | PWA service worker：只缓存外壳与哈希资源，缓存名按构建哈希换代，断网回落说明页 |
| `frontend/public/manifest.webmanifest` | 安装清单（名称、图标、standalone） |
| `scripts/host-traffic.sh` | 宿主机 cron 采集网卡计数、文件系统与 Docker 占用并上报 |
| `backend/app/queue/ratelimit.py` | 目标级/账号级限速 |
| `backend/app/pipeline/dedupe.py` | 内容指纹 |
| `backend/app/telegram/upload.py` | 分片并发上传（SaveBigFilePart）、FloodWait 重试 |
| `backend/app/settings_store.py` | 运行时配置读写、代理校验与加密 |
| `backend/app/api/routes_settings.py` | 代理测速、保存与回滚 |
| `backend/app/security/totp.py` | TOTP 生成/校验、恢复码、otpauth URI |
| `backend/app/obs/logbuffer.py` | 500 条环形日志缓冲，诊断页数据源 |
| `backend/app/obs/logfile.py` | 轮转的运行日志（`data/logs`，2 MB × 5） |
| `backend/app/db/maintenance.py` | 定期清理去重表/旧投递/旧任务，重置被重启打断的任务 |
| `backend/app/system/lock.py` | 单实例 flock |
| `backend/app/api/routes_system.py` | 系统信息、SQLite 在线备份下载 |
| `backend/app/api/routes_backfills.py` | 补历史任务列表与取消 |
| `frontend/src/data/queries.ts` | 全部数据查询与游标分页 |
| `frontend/src/providers/event-stream.tsx` | 单条 WS 连接、事件批量失效、传输进度聚合 |
| `backend/app/library/scanner.py` | 宿主目录浏览、路径安全、媒体扩展名过滤、监听源扫描 |
| `backend/app/library/uploader.py` | 分片大小、SHA-256、caption 与 manifest 命名 |
| `backend/app/library/jobs.py` | 媒体库 worker：多源监听、上传、校验、重试、认领、源删除 |
| `backend/app/library/cache.py` | 4 MiB 稀疏区间缓存、单飞、LRU、消息 LRU |
| `backend/app/library/stream.py` | 按分片映射从 Telegram 读 Range |
| `backend/app/library/webdav.py` | WebDAV（PROPFIND/GET/HEAD/Range/token；PUT/DELETE/MOVE 按库开关） |
| `backend/app/api/routes_library.py` | `/api/library/*`：根目录、库、任务、条目、token |
| `frontend/src/pages/Library.tsx` | 「媒体库」页：上传、内容、接入、任务四视图 |
| `frontend/src/pages/Rss.tsx` | 「RSS 订阅」页：订阅列表、新建订阅（频道多选）、订阅设置 |
| `frontend/src/components/rss-feed-panel.tsx` | 订阅设置面板（地址/令牌/频道/条目上限/媒体/补齐/删除） |
| `frontend/src/components/backfill-status.tsx` | 补历史任务进度条与取消（规则卡片内） |
| `frontend/src/components/route-preview-dialog.tsx` | 发送前预演对话框（四类计数 + 逐条理由） |
| `frontend/src/components/routes/{shared,route-card,route-form}.tsx` | 规则页的常量/换算、列表卡片、编辑表单（Routes 拆分） |
| `frontend/src/lib/use-url-state.ts` | 筛选条件与 URL query 双向绑定（默认值不写进 URL） |
| `frontend/public/theme-init.js` | 首屏主题引导（外置脚本，CSP 不允许内联） |
