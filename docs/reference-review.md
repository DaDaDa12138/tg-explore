# 七个 Telegram 开源项目代码审阅报告

> 目的：在动手实现 tg-copy 之前，先把社区里已有的「转发 / 下载 / 归档 / 多账号」类项目读一遍，
> 弄清它们各自怎么用 Telegram API、为什么那样设计、哪些坑已经被踩过。
> 下文所有结论均来自对源码的实际阅读（浅克隆到本地后逐文件读），并标注了关键文件与行号。
> 审阅时间：2026-10；审阅对象为各仓库当时的 master/main 分支。

## 总览

| 项目 | 语言/框架 | Telegram 接入方式 | 与本项目的关系 |
| --- | --- | --- | --- |
| [RRHTY/tg-channel-sync](https://github.com/RRHTY/tg-channel-sync) | Python · Pyrofork + aiogram + FastAPI | 用户会话（MTProto） | 最接近：登录态机、相册聚合、轮询式同步 |
| [fish2018/TGForwarder](https://github.com/fish2018/TGForwarder) | Python · Telethon（单文件） | 用户会话（StringSession） | 最接近的“转发器”，但无队列/无断点 |
| [iyear/tdl](https://github.com/iyear/tdl) | Go · gotd | 用户会话（MTProto） | 投递策略的教科书：forward/copy/reupload 降级 |
| [jarvis2f/telegram-files](https://github.com/jarvis2f/telegram-files) | Java · TDLib + Next.js | 用户会话（TDLib） | 登录状态机建模参考；TDLib 原生依赖不适合本项目 |
| [botnick/telegram-media-downloader](https://github.com/botnick/telegram-media-downloader) | Go · gotd | 用户会话 + Bot | 工程化参考：DB 即队列、加密会话、WS 进度 |
| [hicocos/tg-vault](https://github.com/hicocos/tg-vault) | TypeScript · GramJS + Postgres | 用户会话（多账号） | 2FA 判定与账号健康态建模参考 |
| [aahl/tgnas](https://github.com/aahl/tgnas) | Go | **Bot API（HTTP）** | 反例：Bot API 拿不到用户会话与私有频道历史 |

**共性结论（决定了本项目的技术选型）**

1. 除 tgnas 外，全部使用 **用户会话（MTProto）**，因为 Bot API 无法读取任意频道历史、也无法以用户身份转发。
2. 所有“转发/同步”类项目（tg-channel-sync、TGForwarder）都是 **定时轮询** `get_chat_history(limit=0)` 或“取最近 N 条”，
   **没有一个用 MTProto updates 事件驱动 + 差量补偿**。这是它们“实时性差、会漏消息”的根因，也是 tg-copy 的核心差异点。
3. 成熟项目（tdl、telegram-media-downloader、tg-vault）都把 **会话持久化 + 账号健康态 + 限流冷却** 当作一等公民，
   而不是“登录一次就一直用”。

---

## 1. RRHTY/tg-channel-sync —— 最接近的参照物

**技术栈**：Pyrofork（Pyrogram 的 fork）+ aiogram + FastAPI + aiosqlite，单进程 asyncio。

**登录状态机**（`bot_engine.py`）：用 `user_auth_state` 字典保存每个手机号的中间态，
`client.send_code` → `sign_in` → 捕获 `SessionPasswordNeeded` → `check_password`，
并通过 `get_password_hint()` 把两步验证的提示回显给用户；发码有 30 秒冷却，防止用户狂点导致 `FLOOD_WAIT`。
→ **采用**：三态状态机 + 冷却 + 密码提示回显（tg-copy 的 `telegram/login.py` 即此模型）。

**“实时”同步**（`sync_worker/realtime/public_poller.py`）：每 15 秒对每个源频道调
`get_chat_history(limit=0)` 拿最新一条，与 `last_polled_message_id` 比较，只支持公开频道。
→ **不采用**：轮询既做不到秒级，又会在频道短时间刷屏（>1 条/15s）时丢中间消息；且完全不处理编辑/删除。
→ **采用其思想**：为每个“源→目标”维护独立游标 `last_msg_id`，但由事件驱动、由差量补偿兜底。

**相册**（`sync_worker/senders/groups.py`）：手工把 `grouped_id` 相同的消息拼成 media group 再发送。
→ **采用**：按 `grouped_id` 聚合后再投递（Telegram 的相册必须整组发送，否则会被拆成多条）。

**去重**：用 `hash_perturb` 修改文件哈希来规避 Telegram 的跨频道去重。
→ **不采用**：这是为了“重复发同一条”而做的对抗性手段；本项目反而需要 **跨频道内容去重**（同一内容只投一次）。

**其他**：全局 `is_syncing` 单飞锁，任务串行、失败即整轮中断。
→ **不采用**：改为每个目标频道一个独立 worker（保序但不互相阻塞）+ DB 级任务状态。

---

## 2. fish2018/TGForwarder —— 单文件转发器的典型写法

**技术栈**：Python + Telethon，单文件 `TGForwarder.py`，用 `StringSession` 持久化登录。

**抓取**（`TGForwarder.py:605` 附近）：`forward_messages` 前先 `get_messages(limit=N)` 抓“最近 N 条”，
在内存里做关键词/网盘链接正则过滤，再按“链接 + 文件大小”去重。
→ **不采用**：①“最近 N 条”没有游标，重启即丢窗口；② 用链接/大小当去重键会误杀（同一直链不同文件）或漏杀（同一文件不同链接）。

**投递**（`TGForwarder.py:581` `copy_and_send_message`）：`send_message(file=message.media)` 重新上传，
并在发送前检查 `chat.noforwards`。
→ **采用**：`noforwards` 预检 + 失败降级重传的思路；但 tg-copy 默认走 `forward_messages`（服务端转发、零带宽），
只有受保护内容或用户显式选择时才重传。

**结论**：这是“能用但不可靠”的代表：无队列、无断点、无重试、无速率控制。它恰好证明了本项目需要一套真正的投递队列。

---

## 3. iyear/tdl —— 投递策略的教科书

**技术栈**：Go + gotd，模块化（`core/forwarder`、`core/dcpool`、`core/storage`）。

**核心逻辑**（`core/forwarder/forwarder.go:150` 附近）：

```go
if (!protectedDialog && !protectedMessage) || !photoOrDocument {
    // 服务端复用 file reference，直接 forward / 复用 InputMedia
} else {
    // 受保护内容才下载 → 重新上传
}
```

即：**能用服务端能力就用服务端能力，只有“禁止转发/受保护”的内容才付出下载+上传的代价**。
→ **采用**：tg-copy 的三级策略 `forward → copy → reupload`，且降级只发生在明确的错误码上
（`CHAT_FORWARDS_RESTRICTED`、`MEDIA_EMPTY` 等），不做无脑重传。

**其他可借鉴点**：`core/dcpool` 多数据中心连接池；`core/storage` 把 session、peer 缓存、下载状态都持久化
（peer 缓存能避免每次 `get_entity` 触发 `ResolveUsername` 限流）。
→ **采用**：源/目标频道的 `access_hash` 与 `channel_id` 一并落库（tg-copy 的 `sources`/`destinations` 表）。

---

## 4. jarvis2f/telegram-files —— 登录状态建模参考

**技术栈**：Java + TDLib（`libtdjni`）+ Verticle + Next.js；每个账号一个独立的 TDLib 实例。

**授权状态机**：`WaitPhoneNumber → WaitCode → WaitPassword → Ready`，由 TDLib 的 `AuthorizationState` 驱动。
→ **采用**：把“授权”建模成显式状态机而不是布尔值；tg-copy 用 `code_sent / password_required / authorized` 三态 + `accounts.status` 落库。

**不采用**：TDLib 原生库（`libtdjni`）需要为每个平台编译，Docker 镜像体积大、升级痛苦；
Telethon 是纯 Python，配合 `cryptg` 性能足够，部署简单得多。

---

## 5. botnick/telegram-media-downloader —— 工程化最佳实践

**技术栈**：Go + gotd，单进程，内嵌 dashboard + WebSocket。

值得直接抄的工程决策：

- **DB 即队列**：SQLite 表里存任务（claim / retry / cancel 状态机），进程重启后从表里继续，不依赖内存队列。
  → **采用**：tg-copy 的 `deliveries` 表就是队列，`status` + `next_attempt_at` + `attempts` 驱动重试。
- **加密会话**：session 落库前加密。→ **采用**：Fernet（`security/crypto.py`）。
- **migration-before-ready**：启动时先建表/迁移，再对外服务。→ **采用**：`lifespan` 里 `Database.migrate()`
  （Alembic，含老库 adoption）先于启动 runtime。
- **单写者锁**：SQLite 写入串行化，避免 `database is locked`。→ **采用**：`Database.write()` 内部 `asyncio.Lock` + WAL + `busy_timeout`。
- **WebSocket 进度**：→ **采用**：`/ws/events` + 仪表盘实时事件流。

---

## 6. hicocos/tg-vault —— 多账号与健康态

**技术栈**：TypeScript + GramJS 2.26 + Express + Postgres。

- `telegramMultiAccountLogin.ts`：`sendCode` / `signInCode`（判断 `SESSION_PASSWORD_NEEDED`）/ `signInWithPassword`。
  → 与本项目的 `LoginManager` 三态一致；印证了“2FA 是独立一步、不是参数”的判断。
- `telegramUserClientPool.ts`：每个账号跑在 worker 线程里隔离，维护 `healthState`（`session_expired` / `degraded`），
  并对 `FloodWait` 做冷却。
  → **采用**：账号健康态（`online/offline/need_login/flood/banned`）+ FloodWait 全局冷却；
  → **不采用**：worker 线程隔离（Python asyncio 单进程 + 每账号独立 client 已足够，省内存）。

---

## 7. aahl/tgnas —— 一个有用的反例

**技术栈**：Go，但走的是 **Bot API HTTP**（`telegram/client.go` 的 `Upload` / `Download` + `IsRateLimitError` / `retryAfter` 封装）。

它对 `429 Too Many Requests` 的处理（读 `retry_after` 再退避）值得借鉴，但整体路线不适用：

- Bot API 无法以“用户身份”读取任意频道历史，也无法访问私有频道；
- Bot 必须先被加入目标频道且拥有发帖权限，且 `forwardMessage` 不支持 `from_chat_id` 的任意组合；
- 无法拿到用户的 dialog 列表，也就无法实现“按 Folder 分组”的产品需求。

→ **结论**：本项目必须走 MTProto 用户会话。tnnas 只贡献了“限流退避”这一条经验。

---

## 从审阅到设计：关键取舍

| 问题 | 社区做法 | tg-copy 的选择 | 理由 |
| --- | --- | --- | --- |
| 如何“实时” | 15s / N 秒轮询 | `events.NewMessage` 事件驱动 + 60s 差量补偿 + `UpdateChannelTooLong` 即时补偿 | 轮询有窗口期，刷屏必丢；事件+补偿才能做到“不遗漏” |
| 如何不重复 | 链接/大小/哈希扰动 | 内容指纹（photo id / document id / 文件元数据 / 文本 hash）+ 唯一索引 | 幂等键必须与内容绑定，且要能跨频道识别 |
| 如何投递 | 一律重传 | forward → copy → reupload 三级降级 | 省带宽、保留署名；只有受限内容才付重传代价 |
| 队列 | 内存队列 / 单飞锁 | DB 队列 + 每目标串行 worker + 跨目标并发 | 重启可恢复、保序、互不阻塞 |
| 会话 | 明文 / 环境变量 | Fernet 加密落库 + 密钥文件 | 自托管场景下数据库可能被备份/拷走 |
| 限流 | 捕获 FloodWait 睡 | 目标级 0.5 req/s + 账号级 20/min + FloodWait 冷却 + SlowMode 单独退避 | 主动限速比被动挨罚更稳 |

## 附：本次审阅对实现的直接影响清单

- `backend/app/telegram/login.py`：三态登录 + 密码提示 + 发码冷却（来自 tg-channel-sync / tg-vault）。
- `backend/app/telegram/runtime.py`：事件监听 + 相册缓冲 + 定时补偿 + `UpdateChannelTooLong`（来自对“轮询必丢”的判断）。
- `backend/app/pipeline/deliver.py`：forward/copy/reupload 降级（来自 tdl 的 `forwarder.go`）。
- `backend/app/pipeline/dedupe.py`：内容指纹（替代 TGForwarder 的链接/大小去重）。
- `backend/app/queue/worker.py`：DB 队列 + 退避 + 暂停码（来自 telegram-media-downloader 的队列设计）。
- `backend/app/db/session.py`：WAL + 单写者锁（来自 telegram-media-downloader 的 SQLite 经验）。
---

## 第二轮审阅：可以搬进 tg-copy 的增强功能

第一轮解决的是「怎样不漏消息」，第二轮看的是「同类项目在体验与运维上做对了什么」。
逐个仓库翻 UI 与配置层后，挑出六项能直接落地的增强：

| 增强 | 出处 | 具体做法 | 本项目的实现 |
| --- | --- | --- | --- |
| 代理配置 + 连通性测速 | jarvis2f/telegram-files、iyear/tdl | 前端填写 SOCKS5/HTTP/MTProxy，保存前先连一次，失败不落盘 | 「设置」页支持四种代理，`POST /api/settings/proxy/test` 用临时客户端连 `help.GetNearestDc`，返回毫秒延迟与 DC；保存失败自动回滚旧配置 |
| 二维码登录 | hicocos/tg-vault、telegram-files | 手机端扫码代替输验证码，2FA 仍走密码 | `client.qr_login()` 状态机：waiting → password_required → authorized，过期自动换码；前端用 `qrcode.react` 渲染 |
| 富内容过滤 | iyear/tdl、RRHTY/tg-channel-sync | 关键词之外还能按媒体类型、大小、时间窗、正则筛选 | `filter_json` 扩展为 keywords / blocked_keywords / media_types / min_bytes / max_bytes / since / until / regex / require_media，保存时校验正则与日期 |
| 文案模板 | fish2018/TGForwarder | 前缀后缀、变量替换 | `transform_json.prefix/suffix` 支持 `{source}` `{source_username}` `{date}` `{time}` `{msg_id}` `{msg_link}`，在投递时按消息渲染 |
| 投递记录筛选与批量重试 | botnick/telegram-media-downloader | 状态筛选、游标分页、批量操作 | `GET /api/deliveries` 支持 status/route/destination/origin/q/before_id，返回 `{items, has_more}`；前端多选后批量重试 |
| 诊断面板 | telegram-media-downloader 的内嵌 dashboard | 直接看消息、任务栈、日志 | 「诊断」页：消息查看器、字节比对（源/目标抽样 sha256）、运行中任务栈、日志 tail |

被明确否掉的方向：i18n 多语言（单用户自托管场景收益低）、Bot 通知（需要额外 bot token 与公网回调）、
跨重启的断点续传（Telegram 的 file reference 会过期，重传比续传更可靠）。

## 第三轮审阅：仍然不集成的功能（2026-11-05）

这一轮把「看起来能直接搬」的能力重新对了一遍，结论是：下载与队列层已经追平，剩下的差异大多是产品定位或需要改表结构，本轮不为了「功能更多」而引入。

| 能力 | 出处 | 为什么看起来合适 | 结论 |
| --- | --- | --- | --- |
| Takeout 批量导出 | iyear/tdl #96、core.telegram.org/api/takeout | takeout 会话的部分调用 flood 限额更低，适合一次导出大量历史 | **不集成**。Hydrogram 文档明确 `takeout=True` 隐含 `no_updates=True`，只能导出、不能接实时更新；本项目是常驻实时转发器，另开临时会话还要处理 file reference 过期与双会话限流 |
| 单条 Route 多目标 fan-out | viperadnan/telegram-forwarder-bot、WZML-X | 一个源配多个目标，每个目标独立过滤/文案，少建几条重复规则 | **本轮不实现**。现有模型用同一 source 建多条 Route 已能表达，缺点是配置重复；真正 fan-out 要改 `routes.destination_id`、队列归属与失败隔离，属产品级 schema 改动 |
| 文件浏览器 / HTTP Range 流式预览 | jarvis2f/telegram-files | 自托管下载管理，可在浏览器里预览/断点下载大文件 | **不集成**。本项目定位是频道复制，已有缩略图与 t.me 深链；加 Range 流要新增鉴权、缓存、并发与滥用面，超出当前边界 |
| 每目标移除按钮 / 独立 protected 开关 | viperadnan/telegram-forwarder-bot、GentlemanHu/TelegramForwarder | forward 会保留源频道按钮，copy 不保留；有些目标希望去掉按钮 | **待实验**。当前 `auto_reupload` 与 `source.noforwards` 已覆盖「禁转发时重传」；按钮行为取决于 forward/copy 策略，未做现网 A/B 前不改 |
| FastTelethon 多连接下载 | vinodkr494/telegram-media-downloader、aiofasttelethonhelper | 4–8 条连接 × 512 KB 分片，大文件提速明显 | **已具备，不引入库**。`deliver.py` 已有 8 流、512 KB 分片、`.map` 位图续传、60 秒无应答重试、取消/进度/ETA；外部实现没有超出这套的机制 |

结论：本轮只把边界写清，不新增依赖、不改 schema。下一次如果要动 fan-out，先做「同一 source 多条 Route」与「单 Route 多目标」的请求量/失败隔离对比，再决定是否值得改表。

## 第四轮审阅：r20 可以搬进 tg-copy 的增强功能（2026-11-05）

这一轮把范围从「下载与队列」扩到「过滤、相册、评论、失败降级」，逐仓库看实现而不是只看 README。
结论仍然是：没有一个开源项目同时做对相册、评论区、去重、多账号；但有几个单点做得比我们细。

| 能力 | 出处 | 具体做法 | 本轮结论 |
| --- | --- | --- | --- |
| 插件式过滤链 | aahnik/tgcf | `modify(tm)` + `__ainit__` 的插件协议，filter/replace/caption/ocr 可插拔，配置驱动 | **部分吸收**。我们已有 `filter_json` / `transform_json`，但规则是硬编码函数；本轮把广告规则拆成稳定 rule id，暂不引入动态插件加载 |
| 相册窗口回捞 | Heavrnl/TelegramForwarder | `PROCESSED_GROUPS` 按 `chat_id:grouped_id` 缓存，`sleep(1)` 后 `iter_messages(min_id=id-10, max_id=id+10)` 回捞，再一次性转发 | **已有更稳的实现**。runtime 的 `album_window=1.2s` 缓冲 + `_flush_album` 按 `grouped_id` 聚合，不依赖窗口扫描，不会漏边界 |
| forward→clone 降级 | iyear/tdl | 先 `MessagesForwardMessagesRequest`，失败或 `protected` 再 `UploadMedia + SendMultiMedia`，`sent map` 跳过已发成员 | **已有骨架**。`Sender.send` 的 `["forward","copy","reupload"]` 降级链 + `_protected_peers` 记忆；缺的是显式 `random_id` 幂等键，Telethon 高层 API 不暴露，留作已知限制 |
| 多账号上传池 | RRHTY/tg-channel-sync | 按文件大小路由 bot/user，配额滚动窗口轮询，`hash_perturb` 防秒传 | **不集成**。本项目是单账号/双账号镜像，不是公开文件分发；`hash_perturb` 会改变归档文件哈希，明确不用 |
| 持久化消息映射 | Alexander-Kz/telegram-forwarder、tgcf | `(src_chat,src_msg) → (dst_chat,dst_msg)` 存 SQLite，用于回复重映射、编辑/删除同步 | **待做**。当前 `Delivery.dst_msg_ids` 只是每行 JSON，重启后无法按源消息反查目标；这是下一轮最值得加的表 |
| 论坛话题映射 | MrMissx/Telegram_Forwarder、Alexander-Kz | 目标写成 `-100xxx#topic`，自动 `CreateForumTopic` 并 `reply_to` | **不集成**。当前产品是「分组→单目标频道」，没有话题层级；加话题要改 Destination 模型与发送路径 |
| 内容哈希去重 | MaksBloxX/Telegram-Media-Vault | 流式 SHA-256 命中后复用 file_id，不重传 | **已有近似**。`dedupe.py` 的 `doc:{id}` + `file:{sha256(size,mime,name,duration)}` 已覆盖跨频道同文件；不额外做全文件哈希，避免大文件 IO |
| 断点游标 | Dineshkarthik/telegram_media_downloader | `last_read_message_id` + 并发/延迟配置 | **已有**。`Source.last_msg_id` + `catchup_*` 参数 + `backfill` 作业；本轮只补了每页 pacer |
| 评论区直达按钮 | Heavrnl/TelegramForwarder | 转发后附「查看评论」按钮 | **不集成**。我们的 `include_comments` 直接把评论媒体发到目标频道，按钮是另一种产品形态；两者同时用会重复 |

**本轮真正落地的三件事**：广告规则 id 化 + 四类新形态、发送前重算过滤、规则范围变更时清理越界队列。
其余能力要么已有更稳实现，要么需要改 schema/产品定位，不在本轮为了「功能更多」而引入。
