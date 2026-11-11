# 故障排查

## 快速自检

```bash
docker compose ps                 # healthy?
curl -s localhost:8000/healthz    # {"ok":true,...}
docker compose logs --tail=100    # 最近的异常
```

界面「概览」页能看到队列积压、失败数、实时事件流；「投递记录」页能看到每条失败消息的具体错误。

---

## 登录相关

### 控制台登录提示「登录尝试过于频繁」

15 分钟内连续 5 次密码或验证码错误会锁 60 秒，之后每错一次翻倍、最多 15 分钟。
锁定期间返回 429 且带 `Retry-After`，**输对密码也要等**。等提示的秒数过去即可；
急着重置可以 `docker compose restart`（计数在进程内存里，重启即清零）。

### 收不到验证码

- 确认手机号是国际格式（`+8613800138000`），不要带空格或横线。
- Telegram 有时把验证码发到**已登录的其他设备**（App 内的聊天），而不是短信。
  界面会显示 `code_type`：`app` 表示发到了 Telegram 客户端，`sms` 才是短信。
- 连续点击会触发冷却（30 秒）与 `FLOOD_WAIT`。等提示的秒数过去再试。
- 如果一直失败，用手机号在官方客户端登录一次，确认号码本身可用。

### 提示需要两步验证密码

正常流程。界面会显示 Telegram 给出的密码提示（`hint`）。忘记密码只能走官方
「忘记密码」流程重置，重置后通常要等 7 天才能重新登录第三方客户端。

### `SESSION_REVOKED` / 账号突然变成「需要重新登录」

原因：在官方客户端的「设备」里终止了该会话、修改了密码、或 Telegram 判定异常。
处理：「账号」页点「重新登录」，走一遍手机号流程即可，历史队列不会丢。

### 账号变成「需要重新登录」，错误写着「会话在另一台主机上同时使用，已被 Telegram 作废」

`AuthKeyDuplicatedError`：同一个会话（`data/tgcopy.db` 里的 `session_enc`）在两台机器上同时连了
Telegram，服务端会**永久作废**这个 auth key，重新连接没有意义。

1. 确认只有一台机器在跑本项目：`docker ps` 看是否还有另一个 tg-copy 容器，或者宿主机上遗留的
   `uvicorn app.main:app` 进程（`ps aux | grep uvicorn`）。
2. 把另一份副本彻底停掉，并清空它的会话，避免下次开机又抢回去：
   ```bash
   docker compose down
   docker run --rm -v tg-copy_tgcopy-data:/data tg-copy:latest python -c "
   import sqlite3; db = sqlite3.connect('/data/tgcopy.db')
   db.execute(\"update accounts set session_enc='', status='need_login'\"); db.commit()"
   ```
3. 在保留的那台机器上，到「账号」页点「重新登录」（二维码或手机号 + 两步验证）。

复制 `data/` 到新机器做迁移时，**先停掉旧机器**再启动新机器，否则一定会撞上这个错误。

### `PHONE_NUMBER_BANNED`

该号码被 Telegram 封禁，与本项目无关，只能申诉。

### 扫码登录一直停在「等待扫码」

- 二维码约 30 秒自动换一张，页面会自己刷新，不用手动点。
- 手机端路径：Telegram → 设置 → 设备 → 扫描二维码。
- 扫完立刻就要两步验证密码时，页面会自动切到密码输入框（提示语来自 Telegram）。
- 二维码登录同样受「新设备 24 小时」限制：刚改过密码的账号可能要到第二天才能登录。
- 如果手机和服务器时间差超过 30 秒，扫码会失败，先校准 NTP。

---

## 网络与代理

### 一直「连接中」/ 账号反复掉线

先在「设置 → 网络代理」点「测试连接」：

- 返回「连通正常，往返 xx ms」说明代理可用，问题在别处（看日志里的 `ConnectionError`）。
- 返回错误说明代理不通，检查地址、端口、用户名密码，以及代理是否允许该服务器的 IP。
- 保存代理前会先探测一次；探测失败会**保留原配置**并提示，不会把正在跑的账号弄下线。

命令行排查（容器内）：

```bash
docker compose exec tg-copy python - <<'PY'
import asyncio
from app.config import get_settings
from app.telegram.client import build_client
from app.settings_store import get_proxy
from app.db.session import Database
from app.security.crypto import SecretBox

async def main():
    settings = get_settings()
    db = Database(settings.db_url)
    proxy = await get_proxy(db, SecretBox(settings.resolve_secret()))
    client = build_client(settings.telegram_api_id, settings.telegram_api_hash, proxy=proxy)
    await client.connect()
    print("connected", client.session.dc_id)
    await client.disconnect()

asyncio.run(main())
PY
```

### 代理填错了想改回去

「设置 → 网络代理」把类型改回「不使用代理」→「保存并应用」即可。若连界面都打不开，
可以清掉数据库里的配置：`docker compose exec tg-copy python -c "import sqlite3;c=sqlite3.connect('/data/tgcopy.db');c.execute(\"delete from app_settings where key='proxy'\");c.commit()"`
然后重启容器，此时 `TELEGRAM_PROXY` 环境变量（如果设了）会接管。

---

## 频道与分组

### 同步分组后列表是空的

- 该账号在 Telegram 里确实没有创建分组（Folder）。
- 分组里只有已归档的聊天，且分组设置了「排除已归档」。
- 会话刚登录还没同步完 dialog 列表：等几秒再点一次「同步分组」。

### 日志里出现 `RpcCallFailError ... (caused by GetDialogsRequest)` / 新频道迟迟不出现

那是 Telegram 在翻对话框列表时抽风（`Telegram is having internal issues`），不是本程序的 bug。
一次分页失败会让整轮「发现目标频道」的扫描作废，所以现在的处理是：失败就记一条 WARNING
（`destination scan failed for account 2: ...`），并在 120 秒后重试，而不是等满 600 秒的间隔。
在别的设备上刚建的频道、刚拿到的管理员权限，正常情况下 10 分钟内会自己出现；等不及就点一次
目标频道页的「同步」。

### 频道显示「未加入」

私有频道必须先加入才能读历史。点「加入」即可（会以你的账号身份加入）。
如果加入失败并提示 `CHANNEL_PRIVATE`，说明邀请链接已失效或需要审批。

### 目标频道显示「无发帖权限」

账号必须是该频道的**管理员**且勾选「发布消息」，或者频道是公开频道且允许发言（后者不适用于频道广播）。
用官方客户端确认权限后，回到「目标频道」点刷新/重新添加。

### 新建规则提示「目标频道在这个分组里」

这是回声保护：目标频道本身就在这条规则读取的分组里（或就是那条单频道来源）。复制品落进目标频道后
会被同一个分组读回来、再转一次，一条规则就变成了自己输出的无限循环。换一个目标，或者把规则改成
单频道来源。改规则的其它字段（模式、过滤、署名）不受影响——校验只在来源/目标变化时跑。
### 某个频道的新消息比别的频道晚几分钟才补上

补偿轮询按**这个频道有多值得问**分三档：最近一小时内产出过待发行的频道（热）每分钟一轮；
被启用规则/订阅读着但已经安静的频道（冷）按 `CATCHUP_COLD_INTERVAL`（默认 15 分钟）；没有任何
启用规则/订阅在读的频道按 `CATCHUP_IDLE_INTERVAL`（默认 60 分钟）。所以一个「关注了但没有规则/
订阅在读」的频道，漏掉的消息最多要一小时才被发现——实时事件仍然是秒级，这只影响断线期间漏掉的那
部分。想让它更快，就把它放进一条规则或一个订阅；增删改规则/订阅时运行时会立刻重算这个集合。

---

## 投递相关

### 规则显示「已暂停」并带原因

| 原因 | 含义 | 处理 |
| --- | --- | --- |
| `CHAT_WRITE_FORBIDDEN` | 没有发帖权限 | 授予权限后在规则上点「恢复」 |
| `CHAT_ADMIN_REQUIRED` | 需要管理员身份 | 同上 |
| `CHANNEL_PRIVATE` | 目标频道不可访问（被踢/删除） | 重新添加目标频道 |
| `TOO_BIG` | 文件超过 2 GB（非 Premium） | 升级 Premium 或改用 `forward` 模式 |

暂停是为了避免无限重试烧配额，修好权限后点一下「恢复」即可，积压的任务会继续发。

### 消息没有出现在目标频道

按顺序排查：

1. 规则是否「运行中」？有没有 `paused_reason`？
2. 「投递记录」里有没有这条消息？状态是什么？
   - 没有记录 → 源频道不在规则的来源里，或被关键词过滤掉了（检查规则的过滤条件）。
   - `skipped` → 源消息已被删除，或命中了黑名单。
   - `failed` → 看 `error` 字段。
3. 目标频道是否开了**话题（Topics）**？目前只发到默认话题。
4. 账号是否处于 `flood` 冷却？冷却期间队列只积压不发送。

### 视频没有被转发（设了质量下限）

规则里设了「视频质量下限」时，判定单位是**整个帖子**：帖子里的视频全都低于门槛，整帖（连同封面图和正文）
都不转发，所以投递记录里根本没有这条消息——它不算失败，也不留 `skipped` 行。确认顺序：

1. 规则卡片上有没有「视频 短边 720px 起」这样的徽章？编辑规则的「内容过滤」页签里能看到两个门槛；
2. 用规则详情里的试跑（或 `GET /api/routes/{id}/preview?limit=30`）看 `reason`：
   会写成 `视频短边 270px 低于 720px`（单条）或 `视频短边 720px 低于 1080px（整帖跳过）`（挂在封面图上的那一行），
   同时带 `width`/`height`/`size`；
3. 分辨率按**短边**算：竖屏 720×1280 是 720p，别按高度填成 1280；
4. 帖子里只要有一条视频过关，整帖就照发，只有不合格的那几条被丢；
5. 评论区里的视频逐条过滤，不影响帖子本身，日志会写 `thread N: M comment video(s) below the quality floor were skipped`；
6. 门槛在**发送前还会复核一次**，所以入队早于改规则的内容也会被拦下：整组标成 `skipped`，
   `error` 是 `FILTERED: 视频短边 720px 低于 1080px`。看到这条说明规则改严之前它就排上队了，不是 bug。

尺寸或体积 Telegram 没有报出来时一律放行——如果一条视频「明明很小却发出去了」，
大概率是源消息没带 `DocumentAttributeVideo` 的宽高，不是门槛失效。

### 相册被拆成多条

- 把 `ALBUM_WINDOW` 调到 `2.0` 并重启。
- 只有同一次投递里 `grouped_id` 相同的消息才会整组发送；如果相册的一半消息在
  两次不同的补偿轮次里入队，仍可能分两次发（概率很低，重试后一般会合并）。

### 图片、视频显示成「文件」而不是可预览的媒体

重新上传（reupload）时，如果上传参数把文件当成通用文档处理，Telegram 就不会生成
播放器和封面，目标频道里只看到一个附件。0.1.0 的早期构建有这个问题：

- 照片：临时文件没有 `.jpg` 后缀 → 按文件上传。现在照片固定用 `.jpg` 后缀并且
  `force_document=False`；被 Telegram 以尺寸/格式拒绝时，会自动改用文档方式重发一次。
- 视频 / 语音 / GIF：`force_document=True` 会让 Telegram 丢掉
  `DocumentAttributeVideo`，于是没有播放器。现在这类媒体走正常媒体通道，
  属性（时长、分辨率、supports_streaming）原样保留。
- 视频没有封面（黑屏/纯色）：Telegram 只显示客户端上传时带的封面，不会自己抽帧。
  现在单条视频会把源文件最大的静态缩略图作为 `thumb` 一起上传；相册里的视频先带封面预上传
  再组包。历史上已经发出去的视频不会被改写，只能重发。
- 已经发出去的旧消息不会被改写，需要重发：在投递记录里对相关规则点「补历史」，
  或直接把目标频道里的旧消息删掉、等下一次重试。

### 大文件投递看起来「卡住」

1.6 GB 的视频走 reupload 要下载 + 上传，正常也要十几分钟。看日志确认在动：

```bash
docker compose logs -f tg-copy | grep -E 'download |upload '
```

出现 `download 13081: 45% of 1.6 GB` 这类行就说明在推进；完全没输出超过 2 分钟才算异常，
此时用 `GET /api/debug/tasks` 看协程卡在哪一层。

### 日志里反复出现 `FLOOD_PREMIUM_WAIT` / 投递一直失败重试

```
download 13171 is throttled, waiting 3.5s
```

这是 Telegram 对**非会员账号**的下载限速：同时开太多 `getFile` 请求就会被打回
`FLOOD_PREMIUM_WAIT`（只要求等 3 秒）。程序会就地睡几秒后重取同一段，不会丢内容；
如果这条日志很密、吞吐明显下降，把并发调小：

```bash
# .env
DOWNLOAD_GATE=4        # 整个账号同时进行的下载请求数
DOWNLOAD_STREAMS=6     # 单个大文件最多几路
```

反过来，如果带宽还有富余（日志里下载速率稳定、没有 throttled 行），可以适当调大。

上传侧也会吃到同一种限制（`SaveBigFilePartRequest`，错误文本一样是 “A wait of 3 seconds is
required in non-premium accounts”）。旧版本把它当成网络抖动只睡 1 秒就重试，日志会被
`upload part 785/1186 of xxx.mp4 failed (...)` 刷满；现在按 Telegram 给的秒数等待后重试同一片，
每个文件只在结束时写一行 `uploaded x.mp4 (742.8 MB) in 1486 parts (12 flood waits)`。
看到这行说明限流已经被吸收，不影响内容完整性，只是慢一点。

### 投递失败，错误是 `MediaCaptionTooLongError`

源频道的媒体说明超过了 Telegram 的 1024 字符上限（Premium 客户端或编辑过的老帖会这样）。
程序会自动截断到 1024 并保留能放下的格式实体，日志里会出现
`caption of message N is X characters; trimmed to 1024`。若你看到这条错误仍在重试，
说明容器还是旧镜像，重建即可。

### 开了「连同评论区一起转发」但评论没发出去

先看投递记录里那一条的备注，再按顺序排查：

1. **帖子没有讨论区**。只有绑定过 discussion group 的频道才有评论区；日志里会是
   `thread 35038: 3 post item(s) + 0 media comment(s)`——0 条说明这条帖子本来就没有评论。
   评论里的**纯文字回复**是按设计丢弃的（评论区文字多为刷屏广告），日志里那句
   `(12 text dropped)` 就是被丢掉的条数；只有带媒体（图片、视频、文件）的评论会转发。
2. **账号不在讨论群里**。评论要从讨论群读，账号必须已加入该群（大多数频道会自动拉你进群，
   少数只读频道不会）。可以在 Telegram 里手动加入后再重试。
3. **评论被去重掉了**。主频道预告里的照片通常也出现在评论区前几个相册里，程序按
   `photo:<id>` 去重，所以「9 张预告 + 34 条评论」最后是 25 条。日志里的
   `9 post item(s) + 25 media comment(s)` 就是去重后、且只保留媒体的数量。
4. **评论太多**。单次最多扫 2000 条（`THREAD_SCAN`），一次看不完的留到下一次补看——
   评论是按 `thread_json.upto` 游标往上读的，不会跳过中间那些。
5. **中途失败**。每个相册发完都会把进度写进 `deliveries.thread_json.done`，
   重试时从断点继续，不会把整帖重发。想从头再来就把这条投递删掉重新入队。
6. **单个文件超过 2 GB**。非 Premium 账号上传上限是 2 GB，评论里那种上 GB 的视频会被
   **跳过**，其余内容照常发送，日志里是
   `thread 756: 1 file(s) are above the 2 GB upload limit and were skipped`。
   如果整帖的每个文件都超限，这条投递才会失败（错误 `TOO_BIG`）。
7. **投递状态是「已跳过」而不是「失败」**。备注写着 `source post and comments no longer exist`
   表示帖子连同整个评论区在上游被删了，重试也没有意义，程序直接跳过。

### 目标频道里只有正文，评论区的图集没跟过来

评论不是和帖子一起发布的：实测同一个频道的图集在**发帖后 2–9 分钟**才陆续出现
（帖 758 是 +3分48秒 到 +8分46秒，帖 915 是 +2分16秒）。以前程序在发帖后 2–3 分钟就去抓，
正好落进这个空窗，抓到的「评论区」是空的，而发完就再也不会回读，所以永远补不上。

现在两件事兜住它：

- **等一会儿再发**：入队时就把这条投递压到「帖子发布时间 + `THREAD_DELAY_SECONDS`（默认 1200s）」，
  投递记录里的状态显示为**等评论区**（悬停能看到几点几分开始）。补历史的老帖子发布时间早已过去，
  立刻到期，不会被这条延迟拖慢。
- **发完再看一次**：整帖发完后过 `THREAD_RECHECK_SECONDS`（默认 900s）自动**补看一次**，
  只补这期间晚到的评论媒体，已经发过的按消息 id 游标跳过，不会重复。状态显示为**补看评论**。

如果某条帖子确实还缺内容：

1. 看投递记录的悬停提示，确认它是不是还在「等评论区」。
2. 补看那次没有新内容时日志是 `thread N: no new media in the comments`——说明评论确实还没出现。
3. 同一帖只自动补看一次（`thread_json.checks` 记到 1 就不再排），不会无限回读。
   确实还缺内容时，用「补历史」重跑这段来源会**整帖重发一遍**（新投递没有游标），
   目标频道里会出现重复——所以宁可在目标频道里手动补发缺的那几张，也不要盲目重跑。

### 评论区帖子一直卡在 sending

一条帖子连同评论区可能要发几十个相册、上 GB 流量，慢是正常的：状态是 `sending`、
`deliveries.thread_json.done` 在涨，就说明它还在往前走。程序不看总时长，只在**完全没有进展**时取消
（`THREAD_STALL_TIMEOUT`，默认 1800s；`done` 前进、或这条投递自己的 chunk 还在传，都算在动），
取消后按可重试失败处理，下次从 `done` 续传。

判断它是不是真的死了，看三个地方：`done` 有没有变、`updated_at` 有没有变、
日志里有没有 `thread N: chunk K sent` 或传输进度。

如果 `error` 里反复出现 `TIMEOUT: thread exceeded 3600s`，那是旧版本用固定墙钟做预算
（每小时掐一次、从断点续传、再掐，永远发不完，还把 `attempts` 耗成永久失败）。
升级后把这条投递放回队列（`attempts=0`、`status='pending'`、`error=NULL`）即可，
它会从断点继续，已发出的相册不会重发。

### 上传到一半报 refused part / Request was unsuccessful

大文件是几千个 `upload.saveBigFilePart` 往返，其中一两个被拒很正常。单个分片最多重试
6 次（`upload.py` 的 `PART_RETRIES`，退避 2s→30s），只有同一个分片连续 6 次都失败
才让整条投递失败。所以日志里偶尔的
`upload part 282/867 of xxx.mp4 failed (Telegram refused part 281); retrying` 不是错误，
连续 6 行同一条才是。旧版本只重试 3 次、且把 `stored=False` 直接当致命错误，
一个 4 GB 文件传了一小时会因为一次打嗝整条丢掉。

### 投递详情里的缩略图是空白

- **404**：源消息已经被删除（Telegram 不再返回它），或者这条投递是纯文本；
- **409**：账号当前离线，缩略图需要一条真实请求才能生成，先在「账号」页重连；
- **429**：刚好在限流窗口里，等倒计时结束再看。
缓存写在 `{DATA_DIR}/thumbs/{account_id}/{channel_id}/{msg_id}.jpg`，超过
`THUMB_RETENTION_DAYS`（默认 30 天）会被维护循环删掉，删掉后再看会重新抓一次。

### 暂停账号后队列不动了

「接收新消息」关掉（`POST /api/accounts/{id}/pause`）后，该账号的 worker 不再认领投递、
补偿也不再请求 Telegram，队列里的行会原样停在那里，这是预期行为。想恢复就打开同一个开关，
worker 会被立即唤醒。要区分「暂停」和「限流」：限流会显示倒计时，暂停只显示「已暂停」。

### 投递记录里出现「拦截广告」

这不是错误：来源频道发的那条被判定为广告，`status=skipped`、`error` 形如
`AD: 博彩用语 + 多域名`，鼠标悬停能看到命中的规则。规则在
`backend/app/pipeline/spam.py`，四条以上命中才拦。

- **误杀**：把这条规则的内容过滤里「拦截广告营销信息」关掉（或直接
  `PATCH /api/routes/{id}` 写 `filter_json.block_ads=false`），之后同一频道再发的同类帖子就会转发。
  已经被拦下的那条不会自动补发——需要的话用「补历史」重跑那段区间。
- **漏网**：先用 `GET /api/debug/spam?route_id=N&limit=30` 看最近 30 条的打分，
  3 分的通常只差一条规则；确认后把缺的词加进 `spam.py` 对应列表
  （`GAMBLE` / `BRAND` / `MONEY` / `FUNNEL`），或者在这条规则的「屏蔽关键词」里补一个词，
  后者不用改代码。
- **想先看效果再开**：界面上「内容过滤」页签的「用最近 30 条试跑」就是同一接口，
  会把会被拦下的帖子正文和命中规则列出来，30 条约 10 秒（每条间隔 200ms，避免触发限流）。
- **长文里的弱信号不算数**：正文超过 300 字（`AD_LONG_TEXT`）时只有硬信号计分——博彩用语、
  品牌话术、收益承诺、多域名、只有链接；引流话术、招揽话术、表情刷屏都只在短消息里计分。
  所以一条长测评里写「想上车的朋友可以先看看条款」不会被拦，`上车` 本身也只值 1 分。

### 投递记录里出现 DOWNLOAD_THROTTLED

Telegram 限的是**账号的 GetFile 速率**，不是这一条消息。账号同时下几个 GB 时，
某个分片连续被 `FLOOD_PREMIUM_WAIT` 打回来，就报这个错。它不是内容的问题：

- 单个分片现在最多等 20 次限流（`FLOOD_CHUNK_RETRIES`，每次睡 Telegram 给的那个窗口），
  和「连接错误重试 5 次」是两个独立的预算——以前共用一个，五次限流就丢掉一个本来能发的文件；
- 整条投递遇到这个错误**不消耗 attempts**（`worker.ENDLESS_RETRY_CODES`），
  按最长退避（3600s）一直重试，直到账号有空。所以它只会变慢，不会变成 failed。

要让它快一点，减少同时在跑的规则或大文件，或者给该账号升级 Premium（`transfer_profile` 会自动放宽闸门）。

### 投递记录里出现 FILE_STUCK / 相册里少了一个文件

同一个文件连续被限流 8 次（`FLOOD_CHUNK_RETRIES`）说明不是账号整体超预算，而是这个附件
Telegram 就是不肯给。2026-11-01 两例 dc5 实证：一个 380.8 MB 的 1080p 视频已经下到 95%
（5.7 MB/s）后连吃惩罚，另一个 60.5 MB 的一次都没成过；同一机房别的文件当时完全正常。

- 等待是翻倍的：3.5 → 7 → 14 → 28 → 30 秒封顶（`_flood_backoff()`）。原来的预算是 20 次，
  配 2.6 秒的 `FLOOD_PREMIUM_WAIT` 就是 50 秒内朝同一段 range 敲 20 次，那正是 Telegram
  会加长惩罚的形状；现在 8 次机会约两分半，仍被拒就让这条投递退避，而不是继续问。
- 每次被拒都会通知账号级 pacer（`download_pacer.on_throttled()`）；它 5 秒内挨到两次才降档，
  单个文件的一次倒霉不会把整个账号拖慢。
- 账号窗口不再被它无限延长：同一文件超过 3 次惩罚（`FILE_FLOOD_BUDGET`，窗口 120 秒）后
  只自己睡，别的文件照常跑；
- 如果它在相册里，`_download_album()` 会把它去掉、记一条 WARNING，其余项照发：
  `album item 14969 will not download (Telegram kept throttling this file (8 penalties, dc5, 380.8 MB),
  it will not download), sending the rest without it`——dc 和体积直接写在行里；
- 如果整条投递只有它一个文件，就按普通失败退避重试，8 次后变成 failed（界面上看得见），
  不会永远 pending。

日志里的 `download <id> is throttled (FloodPremiumWaitError), pausing the account for 3.5s`
现在带异常类名：`FloodPremiumWaitError` 是并发过高，`FloodWaitError` 通常是同一文件的重复请求。

### 重试是否会把整个文件重新下载一遍

不会了。可重试的失败（网络、限流、`FILE_STUCK`）会把临时文件留在 `{DATA_DIR}/media/<账号>/`，
名字形如 `d<投递 id>_<频道 id>_<消息 id>.mp4`，旁边的同名 `.map` 记着哪些 512 KB 分片已经写好；
下次重试只请求缺的分片。下载完整后会写一个空的 `.done`，上传阶段失败时整份直接复用，
连下载都不做。

- 想看省了多少：日志里的 `download <id>: resuming at 1.2 GB of 1.6 GB`；
- 判死的错误（`MEDIA_EMPTY`、`TOO_BIG`、`PROTECTED`）不留文件——重试必然失败或内容已经不想要了；
- 文件在 `MEDIA_KEEP_HOURS`（默认 24 小时）内没人取，就由维护循环删掉；磁盘剩余空间不足文件
  大小 3 倍时根本不写续传状态，行为与以前一致；
- 想手工清空：停容器后删 `data/media/<账号>/` 下的残留文件，或把 `MEDIA_KEEP_HOURS` 调小。

### 投递记录里出现 MEDIA_EMPTY（三次就判失败）

`MEDIA_EMPTY: 媒体已失效或不可访问` 是媒体对象本身空了：频道删了文件、被版权下架、
或者服务端返回空对象。重试一次就要把这个文件从零重下一遍，所以它的预算是 **3 次**
（`worker.SHORT_ATTEMPTS`），不是默认的 8 次——生产里两条这样的行分别花了 8 次（764 MB）
和 10 次（0 字节）才放弃，全是白下的流量。

- 先确认是真死了还是当时抽风：`GET /api/debug/message?account_id=&channel_id=&msg_id=`
  看 `media_type` 与 `document.size`；
- 消息还在、只是那一阵 Telegram 抽风，可以放回队列：
  `update deliveries set status='pending', attempts=0, error=NULL, started_at=NULL, next_attempt_at=datetime('now') where id=<id>;`
- `FILE_STUCK` 不在此列（仍是 8 次）：它等一等会好转，短预算会丢掉本来送得出去的内容。

### 日志里几乎全是 `download N: 30% of 1.6 GB`

进度行以前和界面进度卡共用一个 5 秒时钟，一条 4 GB 的传输写二十多行，六小时日志里
2694 行有 2322 行（86%）是它。现在两者分开：界面照旧 5 秒推一次，日志降到 20 秒一条
（`PROGRESS_LOG_SECONDS`），百分比没变不写、100% 一定写。想看某个文件到底跑了多久、
时间花在哪，找它结束时的那一行汇总：

```
streamed 1 (1).mp4 (976.7 MB) straight to the server in 549.5s (down 1.78 / up 1.78 MB/s,
downloaders blocked 0s, uploaders idle 8594s, dc 4, 1954 requests at 4.39s (throttle 0s,
gate 0s, pacer 8100s, net 405s, self-wait 22s, dc rate 13.0))
```

### 投递记录里出现 MediaInvalidError / 相册只到了一部分

`RPC_ERROR: MediaInvalidError: Media invalid (caused by SendMultiMediaRequest)` 是目标端拒收整组相册：
Telegram 的相册是一个 MultiMedia 请求，其中一项不合格就整组都不发。现在遇到这类错误会逐项重发——
日志里先出现 `album rejected (MediaInvalidError); sending its 5 item(s) one by one`，
再出现 `album item <id> will not upload (MediaInvalidError), sending the rest without it`，
目标频道里少了那一项、其余照常到。

- 一项都发不出去才判 `MEDIA_EMPTY`（fatal），不再无限重试；
- 常见来源是空文件：`download_media` 拿不到字节时也会返回路径，`_download_unmetered` 现在发现
  0 字节就直接抛 `MEDIA_EMPTY`，不会把空文件传上去；
- 老版本留下的这类失败行可以放回队列：
  `update deliveries set status='pending', attempts=0, error=NULL, started_at=NULL, next_attempt_at=datetime('now') where error like '%MediaInvalidError%';`

### 队列年龄很大，但其实没有该跑的活

先分清两个数：

- `tgcopy_queue_oldest_seconds`：**到期却没跑**的行有多晚（`next_attempt_at <= now`）。这才是积压。
- `tgcopy_queue_waiting`：存在但还没到时间的行（退避重试、评论帖的 20 分钟延迟）。

年龄大 = 有活干不动，去看 worker 日志与账号冷却；`waiting` 大而年龄是 0 = 只是在等重试时间，正常。
旧版本把「最小 created_at」当成年龄，于是一条安分等重试的行也会显示积压半小时。

停用的规则会把队列原地冻结（这是为了「暂停后原地续跑」）。一条永远不会再启用的规则请用
规则详情页的「清空队列（N）」按钮，或 `POST /api/routes/{id}/queue/purge`（规则启用时返回 409），
否则那些行会一直留在表里把年龄顶高。

### 下载速率一直贴在 1–2 MB/s（pacer 在地板上）

先看 `/api/accounts` 的 `transfer.download_rate`：

- **停在 2.0 左右**（`MIN_DOWNLOAD_RATE`）= 账号确实在挨罚，`docker logs` 里
  `download <id> is throttled, pausing the account` 会很密。常见原因是同时在跑太多大文件：
  闸门是所有下载共用的，`_stream_budget()` 会把闸门按在飞文件数分摊，所以文件越多每条流越少，
  总吞吐不会因为多开而变高。减少并发（`THREAD_CONCURRENCY`、停几条规则）才会变快。
- **一次孤立的限流不会降档**：降档要求 5 秒内至少两次惩罚（`PACER_SHRINK_EVENTS`）。
  如果日志里只有每分钟一次的 `download ... is throttled`，速率会留在上限附近——
  这是刻意的，单个卡住的文件不该把整账号拖到地板。
- **速率掉下去后回升很快**：连续 16 个干净请求就抬一档，离上限远时按 5% 的比例回弹，
  被砸到地板后约一分钟回到上限。看到 `pacing backed off` 之后紧跟一串 `pacing recovered`
  是正常的自适应，不是错误。

### 想知道一个具体文件到底能跑多快

`GET /api/debug/speed` 用账号自己的闸门和 pacer 在一个文件上跑固定时长，返回 MB/s、请求数、
失败次数和 pacer 前后速率。两组参数要**背靠背**测同一个文件，隔几分钟再测没有可比性——
队列里同时在下载的文件数会变。

```bash
# 在宿主机上，先取一个登录 cookie（容器内执行）
docker compose exec tg-copy python -c \
  "from pathlib import Path; from app.security.auth import AuthService; \
   print(AuthService(Path('/data/secret.key').read_text().strip()).issue_session(1))"

# 然后连测两组：深度 1 与深度 2，都是 8 条流、15 秒
for depth in 1 2; do
  curl -s -H "Cookie: tgc_session=<上一步的输出>" \
    "http://127.0.0.1:8000/api/debug/speed?account_id=2&channel_id=<频道>&msg_id=<消息>&streams=8&depth=$depth&seconds=15"
  echo
done
```

注意它会真的下载字节（不进磁盘，也不发给目标频道），在账号正忙的时候测会拖慢队列。

### 流量统计页的数字一直是 0 / 只有「项目外流量」在涨

- 数字是**载荷字节**，从计量器接入之后才开始记：升级前跑过的投递不会有历史，旧行的
  `deliveries.down_bytes` / `up_bytes` 都是 0。
- 页面 30 秒刷新一次、内存里的桶 30 秒落一次盘，刚发完的消息要等一拍才出现。
- 「宿主机」那一行显示「未接入」：容器读不到宿主机的网卡计数（procfs/sysfs 的 net 视图按
  读取者 netns 解析），要在宿主机装 `scripts/host-traffic.sh` + cron，见 `docs/deploy.md` 的
  「宿主机流量采集（可选）」。装完要等第二个样本（默认 5 分钟）才出现差值。
- 「项目外流量」比预期大：它等于宿主机**实测**总量减本项目总量，本机其他软件、系统更新、
  以及容器的镜像拉取都会算进去；手动校准填的偏移量不算在这里（那个数字只影响配额进度）。

### 流量统计页的配额进度和厂商面板对不上

- 先看配额卡上的口径标签：**宿主机口径**用的是 `host_samples`，**项目口径**用的是
  `traffic_buckets`；没装采集时只能用项目口径，它天然比面板小（漏掉其他软件）。
- 方向：多数厂商只对**出站**计费，默认就是出站；如果账单按合计算，把方向改成「出入站合计」。
- 周期：按 `TRAFFIC_TIMEZONE`（默认 `Asia/Shanghai`）的本地时区切月，重置日可设 1–31，
  短月会夹到月末。厂商按 UTC 或账单日切的话，把重置日改成对应日期。
- 仍差 2–5% 属正常（协议头与重传）；差得更多就用手动校准填面板数字，校准只对当前周期有效。

### 硬盘卡片里的数字不动 / 宿主机 Docker 一栏不出现

- **「本项目占用」不动**：它在工作线程里走一次目录树并缓存 30 秒，磁盘没有变化时数字当然一样；
  想立刻重算就刷新页面等 30 秒，或者直接进容器看 `du -sh /data/*`。
- **「文件太多，只统计了前 N 个」**：数据目录超过 20 万个文件（通常是 `media` 里堆了残留临时文件），
  遍历到上限就停了，显示的是下限。先确认 `ls /data/media/*/ | wc -l`，正常情况下这里应该接近 0。
- **宿主机 Docker 一栏显示「未上报」**：采集脚本是旧版本（只报网卡计数）或这台机器上没有 docker。
  重新执行一次 `install -m 0755 scripts/host-traffic.sh /usr/local/bin/tgcopy-traffic.sh`，
  再手动跑一次脚本，等 5 分钟内下一次 cron 就会带上镜像/容器/卷/构建缓存的数字。
- **升级后第一次看到的磁盘数字是空的**：磁盘快照只存在最近一条带 payload 的样本里，脚本升级后
  要等一次上报；应用侧的数据卷容量与项目占用不依赖脚本，任何时候都有值。
- **盘满了该删什么**：先看「宿主机 Docker」里的「其中可回收」，通常几 GB 都在镜像与构建缓存上，
  在宿主机执行 `docker image prune -af` 与 `docker builder prune -f`。本项目自己的数据卷一般只有几 MB 到
  几十 MB（数据库 + 缩略图），缩略图会按 `THUMB_RETENTION_DAYS` 自动过期。
### 同一条内容发了两遍

理论上不应该发生（`UNIQUE(route_id, src_channel_id, src_msg_id)` + 内容指纹）。
如果真的出现：

```bash
docker compose exec tg-copy python - <<'PY'
import sqlite3
db = sqlite3.connect("/data/tgcopy.db")
for row in db.execute("""select fingerprint, count(*) c from dedupe
                         group by fingerprint having c > 1 limit 20"""):
    print(row)
PY
```

如果指纹不同（例如同一视频被重新上传过，document id 变了），说明是源侧的两条不同消息，
属于预期行为；可以在规则里加关键词过滤。

### 添加第二个账号提示「这个 Telegram 账号已经添加过了」

同一个 Telegram 用户（相同 `tg_user_id`）只能有一条会话。换个手机号重复添加会让同一条消息
被转发两遍，所以程序直接拒绝（409）。请到「账号」页面继续使用已有那一条。

### 多账号下想确认某个账号到底在做什么

- 顶栏/侧栏的账号选择器决定所有页面（概览、投递记录、规则、目标频道）看的是哪个账号；
  投递记录页的过滤条件与 CSV 导出也会带上它。
- 两个账号订阅了同一个源频道时，各自的目标频道、队列、临时文件目录（`data/media/{id}/`）都是分开的，
  一个账号限流或掉线不影响另一个。
- Premium 与普通账号的单文件上限不同：账号卡上直接写着「单文件上限」，超出上限的文件会被跳过
  （日志 `above the 2 GB / 4 GB upload limit`）。

### 重启后卡在「发送中」

正常启动时会把 `sending` 重置为 `pending` 重投。如果卡住超过一分钟：

```bash
docker compose restart tg-copy
```

仍未恢复则检查是否有另一个容器/进程在用同一个数据卷（单写者模型，不允许双实例）。

### 容器停止后是 `Exited (137)`，日志停在「Waiting for background tasks」

`137` 不是程序崩溃，而是 Docker 在宽限期结束后发了 `SIGKILL`。最常见的原因是浏览器开着仪表盘：`/ws/events` 是一条长连接，uvicorn 停机会等它结束，等不到就拖满 10 秒被强杀。

现在默认已经处理好三层：

- `docker-compose.yml` 的 `stop_grace_period: 30s`，给应用留出收尾时间；
- `Dockerfile` 的 `--timeout-graceful-shutdown 10`，uvicorn 自己限时，超时后取消剩余任务并以 0 退出；
- `app/api/ws.py` 用「发送任务 + 接收任务」两个协程，收到关闭帧立刻退出，不必等超时。

如果你自己改了启动命令或换了别的编排，记得保留这三项，否则每次 `docker compose down` 都可能打断正在上传的大文件（投递会回到 `pending`，重启后重投，不会丢，但会白跑一遍）。

---

## RSS 订阅

### 订阅里有这条帖子，目标频道却没有（或者反过来）

订阅与转发规则是**两条独立路径**：订阅按「频道」记录，投递按「规则」过滤。所以：

- 订阅里可能有低清视频、被规则关键词拦下的帖子——规则的 `filter_json`（含视频质量下限）只管投递。
- 规则转发成功但订阅里没有：检查这个频道是否真的被加进了该订阅（「RSS 订阅 → 频道」），以及订阅的
  「过滤广告帖」是否把它当成广告跳过了（跳过时不写条目，日志里有 `AD:` 记录）。
- 完全没有条目：新订阅要先补齐历史，看订阅详情的条目数与 `/rss/<token>/health` 的 `last_item_at`。

### 订阅里出现别的频道、或很久以前的帖子

症状：刚建好的订阅里混进了不属于它的帖子（常见是另一个频道的旧帖），最新一条的日期远早于订阅创建时间，
页面上看订阅的条目数一建立就是满的。

原因（已修复）：删订阅时条目没被删掉。`rss_feeds` 重建表时要在事务里切 `PRAGMA foreign_keys`，而 pragma 在
事务内是空操作，连接会带着「外键关闭」回池，`ON DELETE CASCADE` 于是不触发；SQLite 又复用最大的行 id，
下一个订阅拿到同一个 id 就原样继承了上一个订阅的条目，`seed_feed` 还会把这些残留当成「窗口已满」跳过补齐。
现在删订阅走 `drop_feed`（显式删条目 + 媒体行），补齐只数本订阅频道内的条目，`Database.migrate()`
的 adoption 路径结尾会 `engine.dispose()` 把被污染的连接全部丢掉。

已经串味的订阅按下面三步修（`<feed_id>` 换成订阅 ID，容器内执行）：

    DELETE FROM rss_items WHERE feed_id = <feed_id>;
    DELETE FROM rss_media WHERE feed_id = <feed_id>;
    UPDATE rss_feeds SET seeded_at = NULL WHERE id = <feed_id>;

然后抓一次 `/rss/<token>.xml`，或在页面上点「补齐历史消息」，订阅会按它自己的频道重新补齐。

### 阅读器里旧条目的图片变成破图（404 / 410）

先看是哪一种：

- **空白图片（1×1 透明像素，200）**：这是有意为之。读者会把媒体地址缓存很久，条目丢了附件之后
  那个地址还在它的缓存里；返回 404 就是一张永久破图，返回空白像素只是看不见。`Cache-Control`
  只有 1 小时，所以稍后真的抓到小图会在一小时内替换掉它。想确认这个槽位到底有没有东西，用
  `GET /rss/<token>/health` 看媒体文件数，或直接查 `rss_media` 表。
- **404 `item not found` / `no such attachment`**：URL 里的条目 ID 不属于这个订阅，常见于手工改过地址。
  （缩略图端点现在对这种情况返回空白像素，只有 `/media/` 与令牌无效才是 404。）
- **410 `the attachment is no longer available`**：消息在 Telegram 上已经被删，而且本地从来没有落过盘。
  这种情况无法恢复——这就是「永久保留」必须靠入库预热的原因。
- **301 到 `/thumb/`**：原图超过 `RSS_ORIGINAL_DAYS`（默认 15 天）被清理了，小图还在。这是**正常行为**，
  阅读器会自动跟随；希望原图留久一点就调大 `RSS_ORIGINAL_DAYS` 或 `RSS_ORIGINAL_MAX_BYTES`。
- **小图也没有**：检查 `<DATA_DIR>/rss/objects` 是否被清空过，以及日志里有没有 `rss: removed ... object(s)`。
- **404 `no preview is available for this attachment`（旧版本行为）**：条目把链接预览
  里的图片当成了附件（Telethon 的 `Message.photo` 对预览图也会给值）。已修复：只有真正的
  `MessageMediaPhoto`/`MessageMediaDocument` 才算附件。历史条目用
  `POST /api/rss/feeds/<feed_id>/repair` 重读一遍消息、把这类假附件删掉（可重复执行），
  也可以用「修复附件」按钮。

### 订阅里的视频只播一小段就断（`An invalid limit was provided`）

日志里有 `rss media 519/0 failed after 589824 of 5256104 bytes: An invalid limit was provided`，
阅读器播到 576 KB 左右就停：视频是**流式代理**（不落盘），第一块预取 64 KB 之后，后续读取的偏移
是 `65536 + n × 512 KB`，不是 512 KB 的整数倍。Telegram 的 `GetFile` 只接受 4 KB 的 2 的幂次倍长度，
Telethon 遇到非对齐偏移时自己算出来的长度非法，于是整个响应在声明了 Content-Length 之后断流。
现在 `rss_media.read_prefix()` / `rss_media.stream()` 每次读取都从 512 KB 边界起、再切掉前面的字节，
`fetch_range()` 对非对齐偏移也会把请求长度缩到能整除偏移为止。升级后重试同一个地址即可。

### 订阅里只有 50 条，想取更早的

窗口由订阅的 `max_items` 决定，但条目本身按 `RSS_ITEM_RETENTION_DAYS`（默认 30 天）保留。下游可以用
`?limit=200&before=<最早一条的 item id>` 往回翻（`limit` 上限 `RSS_FEED_LIMIT_MAX`=500）；停机一天后补齐
同理。`?since=<unix>` 只取某个时间之后的条目。

### 阅读器一直显示旧内容 / 刚发的帖子没有出现

`/rss/<token>.xml` 的缓存头是 `public, max-age=300`，多数阅读器会缓存 5 分钟。强制刷新可以先 `curl -I` 看
`last-modified` 与 `etag`，再用同样的 `If-None-Match` 请求确认真的是 304（内容没变）还是 200（内容变了）。

### 数据卷涨得比预期快

`GET /rss/<token>/health` 会给出条目数、对象数、字节数与最老媒体日期；页面上「媒体仓库」一行也有。
原图（`RSS_KEEP_ORIGINALS=true`）是主要开销，按实测照片平均 113 KB、约 270 张/天算，15 天约 0.45 GB。
要立刻回收：把 `RSS_ORIGINAL_DAYS` 改小（下一轮清理生效），或者临时 `RSS_KEEP_ORIGINALS=false` 只留小图。

### 迁移旧缩略图 / 回滚

`docker exec -i tg-copy python scripts/rss-migrate-media.py --dry-run` 先看统计，去掉 `--dry-run` 才写。
脚本可重入，重复跑不会产生重复对象。回滚只需换回旧镜像并 `rm -rf <DATA_DIR>/rss`，旧缩略图缓存不动。
## 平台与部署

### 页面 503 `frontend bundle not found`

镜像里没打包前端（本地源码运行且没构建）。执行 `make build`，或直接用 Docker 镜像。

### 页面打开是空白 / 一直转圈 / 报「无法打开」

先分清是「服务没起来」还是「前端脚本崩了」：

1. `curl -sI http://<host>:8000/` 应为 200；再取响应里 `/assets/index-XXXX.js` 的地址单独请求，应为 200 且
   `content-type: text/javascript`。若 JS 是 404，说明浏览器还在用**旧的 index.html**（Vite 的文件名带内容哈希，
   重新部署后旧哈希必然 404，页面就是纯白）。强制刷新（Ctrl+Shift+R / Cmd+Shift+R）或开无痕窗口即可。
   服务端现在对 `index.html` 发 `cache-control: no-store`、对 `/assets/*` 发 `immutable`，不会再出现这种错配。
2. 若 JS 是 200 但页面仍然空白，打开浏览器控制台看报错。历史上出现过一类「整页白屏」：
   组件里把 `useMemo`/`useState` 写在 `if (...) return ...` 之后，账号数据到达后 hook 数量变化，
   React 抛 `Minified React error #310`（Rendered more hooks than during the previous render），
   整棵树卸载 → 空白。这类问题 `make lint`（eslint-plugin-react-hooks 的 `rules-of-hooks`）能提前拦住，
   提交前请跑一次。
3. 后端 500 会返回 JSON 错误，不会白屏；`docker logs tg-copy | grep -E ' 5[0-9][0-9] '` 可确认。

### 装到主屏/桌面后打开是旧界面，或一直停在「连不上控制台」

这是 service worker 缓存的外壳（`/`）还没更新。它**只在导航时网络优先**，所以正常的刷新会拿到新外壳；
但如果反代或浏览器把 `/sw.js` 也缓存住了，旧 worker 会继续按旧逻辑跑：

1. 先确认 `curl -sI https://<域名>/sw.js` 的 `cache-control` 含 `no-store`（后端默认就会发）。
2. 浏览器里「应用 → Service Worker → 更新/注销」，或直接硬刷新一次。
3. 手机主屏图标删掉重装即可。

顺带说明：断网时出现「连不上控制台」是**预期行为** —— 控制台的数字全在 `/api` 里，worker 故意不缓存接口响应，
它只保证外壳能打开、能告诉你「网络断了」，而不是拿一份过期数据冒充实时状态。
### 所有写操作返回 403 `csrf token missing or invalid`

浏览器里 `tgc_csrf` Cookie 丢了（换域名、清了 Cookie、或用了两个标签页登录不同实例）。
后端在「有会话 Cookie、没有 CSRF Cookie」时会给下一个响应补发一个新 token，所以通常刷新一次页面就自动恢复；
若刷新后仍报错，退出并重新登录一次。反向代理若改写了 Cookie 域名也会导致此问题（前后端必须同源）。

### 启动即退出，日志写着「另一个实例正在使用 /data」

同一个数据目录已经有进程在跑了（`/data/.instance.lock` 被 `flock` 住）。这是保护机制：
两份进程同时消费队列会把同一条消息发两遍。先 `docker compose ps` / `docker ps` 看看是不是有旧容器没停，
停掉多余的再启动。日志里的 `pid=` 是占锁进程号。

确实需要并行（例如迁移期间只读旧库），给第二份设 `ALLOW_MULTI_INSTANCE=1`。

### 忘记了两步验证码，也丢了恢复码

控制台两步验证只保护 Web 后台，不涉及 Telegram 账号本身。用宿主机上的数据库把开关清掉即可：

```bash
docker compose stop
docker run --rm -v tgcopy-data:/data alpine sh -c \
  'apk add --no-cache sqlite >/dev/null && sqlite3 /data/tgcopy.db \
   "update admin_users set totp_enabled=0, totp_secret_enc=null, totp_recovery=null;"'
docker compose up -d
```

清掉后登录只需要密码，进去以后建议重新开启（设置 → 登录安全）。

### 下载的备份文件打不开 / 账号全部变成「需要重新登录」

备份只含数据库，**不含** `secret.key`。会话是用它加密的，换机器恢复时必须把原来的 `secret.key`
一起放到 `/data`（或在 `.env` 里给出同一个 `SECRET_KEY`），否则会话解不开，只能重新登录。

### 诊断页「运行日志」是空的 / 只有最近的几条

界面里那份日志来自进程内环形缓冲（最近 500 条），进程重启就清空。要看更早的读 `{DATA_DIR}/logs/tgcopy.log`
（2 MB × 5 份轮转，容器重建也不丢）：`docker exec tg-copy tail -n 200 /data/logs/tgcopy.log`。
不要指望 `docker compose logs`——每次 `up -d` 都重建容器，上一轮运行的日志跟着容器一起消失。
如果连文件都没有，说明后端还没打过日志——看容器是否真的 healthy。

### `database is locked`

SQLite 单写者。常见原因：两个容器挂了同一个卷、或外部工具（sqlite3 CLI）长时间持有写锁。
停掉多余实例；备份请用文档里的 `sqlite3.backup` 方式，不要直接 `cp` 正在写的库。

### 时间显示不对

镜像内置 `TZ=Asia/Shanghai`（含 tzdata），容器内 `date` 就是 CST；界面时间按浏览器本地时区渲染。
要换时区，在 compose 里覆盖 `TZ` 环境变量即可。

### 日志里反复出现 `FLOOD_WAIT`

按原因排查：

1. **来源频道太多**。补偿循环每轮会对到期的来源各发一次 history 请求；几百个来源每分钟几百次
   请求，就会换来每分钟一次的 `hit FloodWait for 28s`。现在按热/冷/空闲三档节奏分摊（见上一节），
   仍然嫌多时可以再把每轮上限调小：

   `bash
   # .env
   CATCHUP_SOURCES_PER_ROUND=30
   `

2. **`api_id` 配额被别的程序占用**（本项目已强制要求自建应用，正常不会遇到）。
3. **`PER_ACCOUNT_RATE` 太高**，或同时跑的规则太多。

系统会自动按 Telegram 返回的秒数冷却（账号级，冷却期内所有规则一起停），不需要手工干预，
但要接受延迟。冷却结束会写一行 `account N is out of the flood window` 并自动恢复。

---

### 投递记录里出现 `LimitInvalidError`

`RPC_ERROR: LimitInvalidError: An invalid limit was provided ... (caused by GetFileRequest)`
不是限流，是 `upload.getFile` 的参数不合法：Telegram 只接受 **4 KB 的 2 的幂次倍** 作为 `limit`
（4096、8192、16384、32768、65536、131072、262144、524288），48 KB、96 KB、200 KB 这类
同样是 4096 倍数的长度一律被拒。

2026-10-28 的那一轮是尾部短请求造成的：小文件下载的最后一片按剩余字节数请求，凡是体积不是
4 KB 整数倍的图片（57321 字节的照片尾片是 53248）全部失败，相册里一张图失败就整组失败，
route 6 因此积压 84 条、route 7 积压 59 条。现在尾部也按整片请求，`fetch_range()` 会把任意长度
向下取到合法值，每个被拒的片先写一行 `download <msg> chunk at <offset> (<length> bytes) failed: ...`
再决定重试还是放弃。

看到这个错误先确认版本：

```bash
docker compose exec tg-copy python -c "import app.pipeline.deliver as d; print(d.chunk_length(57321))"
```

应输出 `32768`。旧镜像请先升级，升级后把卡住的行放回队列：

```sql
update deliveries set status='pending', attempts=0, error=NULL, started_at=NULL,
  next_attempt_at=datetime('now') where error like '%LimitInvalidError%';
```

### 投递记录里搜不到旧帖的正文

搜索框匹配「来源频道名 / 目标频道名 / 正文前 200 个字符」。正文是**入队时**存进 `deliveries.preview` 的，
所以升级前入队的行没有这一段，只能按频道名搜到 —— 正文当时没有被保存，事后也无从补齐（补的话得为每条
历史行重新 `messages.getMessages`，那是几万次真实请求，还要撞 FloodWait）。新帖不受影响。

想确认某一行有没有存正文：

```bash
docker compose exec tg-copy python -c "import sqlite3; print(sqlite3.connect('/data/tgcopy.db').execute('select id, preview from deliveries order by id desc limit 5').fetchall())"
```

---

## 错误码对照

| 错误码 | 含义 | 是否自动重试 |
| --- | --- | --- |
| `FLOOD_WAIT` | 触发限流 | 是，按返回秒数冷却 |
| `SLOW_MODE` | 目标频道慢速模式 | 是，仅该目标退避 |
| `CHAT_FORWARDS_RESTRICTED` | 源频道禁止转发 | 自动降级到重传 |
| `MEDIA_EMPTY` | 媒体已失效/为空 | 自动降级到重传 |
| `FILE_REFERENCE_EXPIRED` | 文件引用过期 | 是（重新取消息） |
| `CHAT_WRITE_FORBIDDEN` | 无发帖权限 | 否，暂停规则 |
| `CHAT_ADMIN_REQUIRED` | 需要管理员 | 否，暂停规则 |
| `CHANNEL_PRIVATE` | 频道不可访问 | 否，暂停规则 |
| `TOO_BIG` | 文件超过 2 GB | 否，标记失败 |
| `SESSION_REVOKED` | 会话失效 | 否，账号转「需要重新登录」 |
| `NETWORK` | 网络中断 | 是，指数退避 |

## 收集诊断信息

提 issue 时请附上：

```bash
docker compose ps
docker compose logs --tail=300
curl -s localhost:8000/healthz
```

以及「投递记录」里失败条目的错误码（不要贴手机号、session、api_hash）。
