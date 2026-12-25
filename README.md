- **v0.1.36 恢复 dry-run CLI 与导入身份校验**：新增只读 `scripts/ops/restore_plan.py`，读取 manifest 与 SQLite（`mode=ro`）输出 added/conflicts/墓碑/unknown/missing/unchanged 计划，不写库、不自动远端删除；manifest 拒绝重复远端消息；导入前逐分片校验频道、Document ID、DC、账号、大小与 caption，不匹配即失败；上传开始前同步 staging 版本行的哈希来源，避免候选版本短暂显示为未知来源。无数据库迁移。
- **v0.1.35 清理安全门、不可变版本与可信恢复**：源文件删除不再由“上传完成 + Manifest 已发送”推断；所有 watch/WebDAV 删除入口统一经过 fail-closed gate，要求当前版本 UUID、可信哈希来源、与文件/账号/频道/布局绑定的成功校验、已发送 Manifest 的固定代次与摘要、源 inode/device/size/mtime 快照及完成声明，旧记录缺证据保持保留。新增哈希来源（provenance）与不可变版本表，上传/校验/发布分离，失败候选不覆盖可读版本；Manifest 使用不可变 generation ledger 保存每次发送意图并对 unknown/pending 对账。读取时对旧分片先观察一次真实文档身份并锁定整次读取，禁止空身份缓存混拼。新增恢复 dry-run 计划器（只读显示 added/conflicts/墓碑/unknown/missing）。迁移 0014。
- **v0.1.34 校验 root 修复**：watch-source 文件的显式校验任务改用库根目录作为 `job.root`（不再把外部收件目录当成库根，导致 worker 拒绝任务）；job 在 root/账号校验阶段失败时同步关闭已创建的 queued/running 检查证据，避免留下孤儿检查阻塞后续校验。修复 `job root is not a configured library root`。
- **v0.1.33 远端身份与可恢复证据**：每个分片保存 Telegram 文档身份（频道/消息/文档 ID/大小/账号），读取与校验拒绝同位置不同文档的拼接；源校验使用打开 fd 的大小/mtime/inode 快照；Manifest 先持久化固定字节与发送意图再发布，重试复用同一 random_id；新增迁移 0013。
- **v0.1.32 非对齐范围读取修复**：`fetch_range` 现在将任意起始偏移向下对齐到 4 KiB 读取边界并在返回前裁剪，修复文件中部/尾部 sample 校验和 WebDAV 非对齐范围在 `upload.getFile` 上触发短读的问题；对齐后的 wire 请求仍满足 4 KiB offset/limit 约束。
- **v0.1.31 频道身份、独立校验证据与缓存预算**：统一 Telethon `raw`/`marked` 频道身份（`-100…` 与 raw 严格转换，拒绝 user/group/缺频道），覆盖读取、上传认领、校验、缓存与发送确认，历史 `channel_id=0` 保持未知不猜；`messages.sendMedia` 仅接受唯一 `UpdateMessageID` 映射且频道/文档大小/caption 匹配的确认，否则保持 unknown 与同一持久 `random_id`。显式文件检查改为独立证据表（迁移 0012），区分最近元数据/抽样/完整成功与最新失败，不修改上传生命周期、不擦除历史成功，默认仅元数据、需要本地可信源才可抽样/完整校验；`verify` 请求绑定 file_id/版本/布局并防止重复活跃检查。缓存强制硬/软上限与 Guard reserve 配置、低盘保守旁路、有界索引淘汰且不删临时/外部文件；磁盘与消息缓存纳入账号/频道/访问哈希/文档/版本身份。新增频道身份/发送确认/缓存预算测试与 8 MiB 合成读取基准。数据库迁移 0012。

- **v0.1.30 读取字节正确性、缓存版本化与远端健康检查**：修复 `fetch_range` 对 100B 请求返回 4096B 的过量读取，所有 Range/流读取按请求精确裁剪并拒绝短读；分片缓存 key 纳入库、文件版本、消息/频道/文档与分片布局，无 hash 时禁止跨版本复用，零预算与低磁盘旁路不落盘且校验长度，singleflight 取消不再连累等待者；消息缓存按账号/频道/版本/文档校验，file_reference 刷新带 TTL、身份比对、并发锁与上限。显式远端检查默认只取最新元数据，抽样/完整校验需要本地源并核对版本，校验方式持久化、错误安全分类、旧缓存不能刷新 `verified_at`；上传 claim 搜索失败/截断/歧义不再当作未发送，有界上传窗口与持久 random_id 重试。详情新增内容校验状态、本地源可用性与最近校验 Job，移动端保留 25 条分页。无数据库迁移。
- **v0.1.29 存储健康详情与上传幂等加固**：文件详情新增真实分片覆盖、已记录远端消息数、校验方式（大小/抽样/完整/未知）、Manifest 状态与源清理回执；已发送不等于可读，旧记录不补造方式，列表不逐文件请求 Telegram。上传分片发送前持久化随机 ID 与意图，超时/丢失响应转为未知并先对账，重试复用同一随机 ID，处理重复 ID 与 FloodWait；认领严格核对 caption/大小/频道/唯一性。修复哈希短读、过小分片能力拒绝、已上传句柄二次上传；manifest 去除宿主 root 并改为有界读取；保留旧分片只读证据。新增 Telegram API 审计与存储架构文档。移动端默认 25 条分页。数据库迁移 0011。
- **v0.1.27 内容搜索与文件详情**：媒体库内容页新增 300ms 防抖搜索，按字面匹配 `%`、`_`、反斜杠、中文、编号与扩展名，支持类型/状态筛选、名称/最近上传/大小排序、稳定分页与 URL 状态；新增紧凑只读文件详情（库内路径、类型、大小、状态、时间、分片与真实 Job 链接，缺关系显示未知）。后端查询排除逻辑删除 tombstone、转义 ILIKE、提供单文件只读详情与同库 Job 校验。来源链改为 qB marker 文件身份→Amane 整理 marker 嵌套 origin→watch job 逐文件覆盖；生命周期严格校验 40 位 hash/代次/时间/快照/任务链，manifest `legacy_recorded` 不再当作已发送；归档扫描缓存/并发/取消隔离并有界，历史分页保持稳定锚点。无数据库迁移。
- **v0.1.25 失败媒体归档回执**：媒体库新增默认折叠的“失败媒体归档”只读卡，按来源/类别/时间筛选真实归档任务，展示入队、上传、校验、manifest、清理回执与历史策略未知，支持真实任务深链；本地待归档数量来自 fail 来源的受限扫描，未知不按 0，归档成功不宣称元数据恢复或物理释放。Guard 对未知剩余量的 active 任务保守占槽并阻止额外启动，cleanup 使用任务创建时的策略快照，复核任务链截断/错误整体降级为未知。无数据库迁移。
- **v0.1.24 待复核媒体诊断**：媒体库“待复核媒体”卡新增默认折叠的分类筛选与逐项诊断，展示脱敏目录 ID、来源任务/任务链证据、最新状态、完整性、失败分类、数据时间、恢复条件、预计额外写入（未知不写 0）、已有合法入口与只读回执；只读扫描受全局目录/文件/时间预算约束，Amane 任务链只作为证据而不授权重试/移动/删除。监控对 Guard 准入时间使用同一新鲜度规则，Guard 对未知剩余量不再当成 0，容量最小需求/差额保持未知。无数据库迁移。
- **v0.1.23 容量准入与复核完整性**：Dashboard 的“下载与媒体流转”新增默认折叠的“查看容量与准入”，只读展示守卫最近一次准入判断：下载卷实际空闲、固定预留、准入可用空间、最小候选剩余写入需求与差额、容量可容纳/本次可启动数量及未启动原因；不把容量可容纳当作实际可启动，不执行启动/停靠/删除。复核媒体卡把完整性与新鲜度拆成独立状态，扫描被截断时数量/逻辑大小标为下限并明确未知；Guard 持久化逐任务准入决定，监控只接受同代（hash+added_on）决定，Reaper 候选状态区分已观测/满足条件/预算阻塞/待确认/已确认，修正旧失败任务误分类与符号链接/预算截断。无数据库迁移。

- **v0.1.26 生命周期时间线**：媒体库任务详情新增默认紧凑的生命周期时间线，按 full hash+下载代次+job id 合并 qB 接单/真实探测/下载完成/交接、Amane task_links 整理证据与上传/manifest/清理；证据缺失、过期、歧义或不适用均如实降级，不把短 hash、名称或时间邻近当作同一代。失败媒体归档改为 SQL 条件下推与稳定分页，来源角色使用任务快照，扫描有界并区分完整/下限/未知；无数据库迁移。

- **v0.1.28 移动端媒体管理与来源身份加固**：内容页在窄屏切换为紧凑列表（文件名/类型/大小/状态/详情/校验与删除确认），桌面保留表格；搜索常显，高级筛选折叠并显示已选与清空，筛选/排序/库切换纠正分页。URL 增加库与文件绑定，任务深链优先于文件深链并清除冲突参数；详情按 library_id 校验并只返回脱敏字段（异常类别与校验摘要可用性，不返回完整摘要/原始错误），关闭后恢复滚动位置。来源链严格校验 40 位 hash、数值上界、文件相对路径与身份、重复路径/覆盖一致性，Amane marker 即使没有 qB origin 也保留独立身份，ready 扫描按条目/根/时间限额并为截断/竞态 fail closed。同步生产 handoff 与 Amane marker 脚本并记录源码哈希与回滚路径。无数据库迁移。

- **v0.1.40 隔离文件名长度热修**：清理隔离文件名改为短名（仅 attempt 前缀），避免长 UTF-8 文件名在 rename 时触发 ENAMETOOLONG；异常源文件保持原位并保留可定位 intent，下一轮清理可重试。
- **v0.1.39 归档异常工作台与隔离意图（iteration 056）**：媒体库新增“归档异常”只读工作台，按版本/任务列出未发布 verified 候选、失败候选、源保留/清理异常与历史未知；服务端筛选、排序、分页、库隔离与 URL 直达，详情抽屉展示 current/候选/任务/manifest/检查/清理/隔离证据及只读核查方案，支持脱敏 CSV/JSON 导出。清理流程在 rename 前持久化 `library_quarantine_intents`，异常时保留可定位隔离对象、绝不覆盖新占用者，启动恢复未收尾 intent 且不冒称已删除。迁移 0016。
- **v0.1.38 清理竞态热修（iteration 055）**：修复隔离 rename 后误比较 ctime 导致已校验源被恢复并反复重传；Linux rename 会更新 ctime，移动后只比较 inode/device/size/mtime。另修复活跃上传 job 期间 watch tick 先清空 `LibraryFile.job_id` 再发现 active 的竞态，避免已发送 manifest 的候选无法发布、下一轮再次上传同一文件。新增 ctime/rename 与 active-job 回归测试。
- **v0.1.37 归档安全热修与真正版本隔离（iteration 055）**：清理 gate 现在要求 manifest 代次 ledger 的 sent 回执与 canonical payload 精确匹配、上传时捕获的 cleanup policy/ephemeral 来源，并读取同版本全部检查；较新的 failed/interrupted/rate_limit/queued/running 反证会阻断历史成功，不同版本故障不污染旧版。自动源删除改为“gate → 写入 deleting 回执 → 同目录隔离 rename → 复核被移动对象身份/writer/integrity → unlink”，缺失源记为 `external_missing` 终态而非 `deleted`，重复回执幂等。候选版本使用独立 UUID 与 per-version parts，上传/校验失败保留旧 current 可读；`_publish_file_version` 单事务切 current 指针。manifest ledger 增加追加事件，恢复 dry-run 读取版本/分片/墓碑/ledger 并报告冲突与未知；导入校验频道/文档/DC/账号/重复消息；校验 CAS 绑定版本、布局与源 ctime/inode 快照。迁移 0015。

# tg-explore：qBittorrent → Amane → Telegram → OpenList / Jellyfin

一套可复现的自托管媒体流水线：

```text
qBittorrent 下载
      │  完成且稳定
      ▼
qb_handoff（宿主机 systemd）
      │  原子移动到 /mnt/qb/ready
      ▼
Amane 刮削 / 整理
      │  move 到 finish；失败到 fail
      ▼
tg-copy 自动上传
      │  分片写入 Telegram 私有频道；校验后删除本地源文件
      ├──────────────► Telegram 频道（真正的存储）
      │
      ├── rclone WebDAV mount ──► Jellyfin 串流
      └── OpenList WebDAV storage ──► 浏览 / 下载
```

核心原则是**单向、单槽位、可恢复**：

- qBittorrent 不直接暴露给刮削器，完成项先由 handoff 原子移动到 `ready`；
- Amane 只监听 `ready`，tg-copy 只监听 Amane 的 `finish` / `fail`；
- 同一时间只允许一个 `ready` 槽位，避免多个半成品同时进入刮削；
- 本地文件只是暂存，Telegram 频道才是长期存储；
- Jellyfin 直接读只读 rclone mount；OpenList 只作为独立的 WebDAV 浏览层，不再重复 bind 同一个 FUSE 目录；
- qB、Amane、OpenList 不直接暴露公网，默认只监听 `127.0.0.1`。

本文从一台空 VPS 开始。全部命令默认在 Debian/Ubuntu 上执行，使用 Docker Compose v2。

---

- **v0.1.42 清理恢复误判热修（iteration 057）**：启动恢复在把旧 `deleted/deleted` 隔离意图判为“终态回执缺失”前，先核验同文件/版本且晚于意图创建的 deleted 清理回执；已有回执仅补记 `deleted_recorded`，不把成功清理改写成冲突。对 v0.1.41 精确生成的无对象冲突，仅在存在 deleted 回执且文件仍为该版本时恢复为 cleaned/deleted。`_set_cleanup_file` 对非空版本 UUID 要求与当前版本完全相等，空 current 不再接受旧回执写入。无数据库迁移。
- **v0.1.41 归档异常按文件处理、版本对比与人工核查结论（iteration 057）**：媒体库“归档异常”默认按文件聚合，显示需核查文件/版本、已核查、处理中、清理/隔离异常与独立的历史未知统计；支持按候选状态、Manifest 证据、任务、人工核查状态筛选，保留按版本展开视图。核查对话框只读比较 current 与候选项的大小、可信哈希与来源、分片布局、Manifest 证据与精确版本检查；`POST /api/library/libraries/{library_id}/exceptions/{file_id}/reviews` 以证据指纹与 revision CAS 持久化人工结论（已查看/已核查/证据冲突）并追加事件、支持重新打开，不改归档/清理/发布/远端可读性。清理流程对未决隔离意图阻断再次删除或 watch 重武装，失败重试有指数退避，恢复部分失败保持双路径冲突，恢复扫描有界公平。默认列表只加载非历史行并在 SQL 中过滤/计数历史标记；CSV 导出防公式注入，列表/JSON/CSV 白名单脱敏。迁移 0017。
- **v0.1.57 来源管理、有效规则解释与恢复保留收紧（iteration 071）**：新增按账号限定的来源列表 `GET /api/accounts/{account_id}/sources`（服务端分页/搜索/筛选/排序，`view=all|unassigned|folder`，limit≤100）与单来源详情 `GET /api/accounts/{account_id}/sources/{source_id}`（O(1) 定位，不存在或跨账号返回 404，folder 视图缺 folder 返回 422），旧 `GET /api/sources` 保持不变。来源页重写为“全部频道 / 未分组 / Telegram 分组”三视图 + 分组侧栏 + 状态筛选 + 详情抽屉，URL 键 `account/folder/view/source/q/filter/sort/page` 可刷新可分享；`/sources?account=&source=` 深链在列表定位并高亮，来源不在当前页时提供“在列表中显示”，来源不存在/跨账号/未归入任何分组时明确提示而不是回退到别的列表；无分组来源归入“未分组”，不再因缺分组而丢失。有效规则与 ingest 共用同一解析器（`backend/app/pipeline/source_rules.py`）：单频道规则对同一目标覆盖分组规则、同目标去重、停用规则不参与，详情展示全部已配置规则并分类为 生效 / 被覆盖 / 已停用 / 不生效（附原因）；投递历史新增 `source_id` 过滤（可与 route_id/account_id/status/q/reason 组合，分页/计数/CSV 一致），按来源的真实 `Source.id` 过滤，不靠标题或规则推断，同频道跨账号互不影响，无法证明来源的旧行仍留在账号历史并明确标注“账号全部历史失败”；读取进度只陈述事实（游标相等但最近读取报错时显示“已记录游标无差距，当前读取状态异常，无法确认最新”）。存储侧：恢复集身份统一为 `_restore_set_id(sha256, 源镜像)`，同 ID 材料冲突 fail-closed，同摘要不同 ID 不算独立恢复集但物理字节仍计入；镜像分类要求当前容器 running+healthy、compose 项目/服务标签匹配、compose 中每个引用恰好解析到当前镜像，无健康检查即 fail-closed；删除门禁每次用当前 UTC 时间与新鲜账本重新判定，暂存删除逐项重新过门禁，二次门禁后重新配对清单/边车，`_safe_unlink_dir` 校验精确身份与 sha256，任一类别失败即停止后续删除类别；有界保留按恢复图选择（当前/LKG/被引用镜像、固定与手工保护、唯一与迁移原因、字节与退出条件），强制保留 ≥2 个独立可信完整恢复集 + 最新 3 个合格恢复集 + 当前/LKG + 最新部署 + 固定项 + RPO ~26h + 每个回滚代一个代表，不足时如实报告 `blocked_by_restore_set` 而不伪造；不满足门禁的自动候选不在生产执行。运维新增只读证据收集器 `scripts/ops/collect_readonly_evidence.py`（库表计数/缓存遥测/镜像 OCI 标签/日志/目录清单，缺失表返回明确错误），账本纳入轮转后的容器日志与 `scripts/.backup-iter*` 脚本备份，缓存遥测优先读取应用自有 `data/runtime/telemetry/library-cache-status.json` 并标注旧路径只读兼容。无数据库迁移（保持 0019）。
- **v0.1.56 账号读取异常工作台、删除许可收紧与缓存遥测（iteration 070）**：账号卡片的“读取异常 N 个源”改为可点击入口，打开按账号限定的只读工作台（`GET /api/accounts/{account_id}/source-issues`，category=active/unreadable/read_error/disabled/all，支持 q/分组/原因筛选、稳定 ID 排序与分页，SQL 过滤计数，limit≤100）。分类与账号健康摘要同语义：每个来源独立用 `source_issue` 归类，只返回白名单代码与标签，不返回原始 `last_error`/`block_reason` 文本（受限频道统一归为 restricted 短码）；“记录更新时间”是本地记录写入时间，不是失败时间；channel_unavailable 只是最近记录的错误分类，不代表频道被封、无权限或已删除。行内显示所属分组、受影响的有效规则（单频道规则优先于分组规则、同目标去重，与 ingest 一致）、读取进度，并可深链到 `/sources?account=&folder=&source=` 定位高亮、`/routes?account=&source=` 仅看有效规则、`/deliveries?account=&status=failed&route=` 查看该账号历史失败（耗尽/永久/可重试/未分类，明确不代表当前都可重试）；账号切换、403/404/422、空态与 320/390 宽度均显式处理。存储删除门禁收紧：当前镜像必须 running+healthy 且 OCI 版本/revision 与完整 sha256 匹配，回滚镜像身份必须完整匹配且不同于当前镜像，compose 选择与账本一致，错误回滚身份或 current==rollback 不再允许删除；备份材料验证要求密钥副本与库内 Fernet HMAC 配对、compose 固定到源镜像完整 ID、源/回滚镜像本机身份可验证；统一删除门禁覆盖计划与执行（账本、扫描、恢复集≥2、RPO、最新可恢复、锁、目录安全），每轮删除前重新扫描并校验哈希。磁盘账本升级为 `tgcopy-storage-ledger-2`：跨类别硬链接去重（dev/inode）、按 managed/rebuildable/persistent/business/protected_legacy/unknown 汇总，纳入 thumbs、rss、library manifests 与顶层数据库/元数据文件；已知占用改为“账本文件逻辑字节 + 镜像独占估算 + 容器日志”，不再被覆盖丢失，5 GiB 软预算不提高；旧数据只读清单给出有界具体条目（≤40，脱敏相对路径、分类、原因、年龄、可回收估算、可逆性），设置页展示占用构成、镜像估算与容器日志为估算、待人工确认条目，仍无删除入口。缓存遥测迁到应用自有目录 `data/runtime/telemetry/library-cache-status.json`（`LIBRARY_CACHE_STATUS_PATH` 覆盖不变），部署与维护 `--apply` 幂等创建 0750 属主为数据目录属主，旧路径只读兼容；状态写入失败不再静默吞错（短错误码 permission_denied/not_dir/no_space/read_only/io_error、限频日志、payload 带 publish 代次/成功时间/错误码/失败次数），新增 20 秒心跳与事件触发的独立发布任务，目录遍历移出事件循环；主机维护优先读取遥测路径并报告遥测目录状态、状态来源与新鲜度，新增 cache_telemetry_not_ready / cache_status_publish_failed 告警；修复 `asyncio.to_thread` 取消竞态（取消时等待线程结束再释放预算锁）。无数据库迁移（保持 0019）。
- **v0.1.55 可恢复性证据、完整磁盘账本与有界缓存（iteration 069）**：备份清单升级为 v2，区分“数据库校验 / 材料已验证 / 演练已验证”三级；恢复集必须同时具备匹配的数据库、格式正确且与库内加密记录做 Fernet HMAC 配对的密钥副本、固定到源镜像 ID 的 compose 副本、本机可验证的源/回滚镜像身份，才算可恢复。镜像与备份删除改为 fail-closed：账本缺失/不一致、容器与账本不符、盘点不完整、恢复集不足、最新可恢复集超过 RPO、删除前重新扫描或锁/哈希校验失败时，不删除任何对象。部署在切换前把旧 compose 固定到上一镜像并写入清单；宿主机维护输出项目级磁盘账本（逻辑/分配字节、硬链接去重、受保护旧数据、未知占用、5 GiB 预算含旧数据）与只读旧数据清单；ChunkCache 增加 off/report_only/enforce 模式、2 GiB 高水位 / 1.6 GiB 低水位、TTL、预写预留、租约保护与旁路原因，状态写入 runtime 并由设置页“存储与保留策略”卡片展示。无数据库迁移（保持 0019）。
- **v0.1.54 存储治理可信根、统一备份与缓存一致性（iteration 068）**：宿主机存储维护改为 root 私有状态目录（/opt/tg-copy/state，0750 root:app，只读挂载给应用），部署/维护/应用自动备份共用同一把 flock；策略字段严格校验，清单声明不再视为可信：每个备份都只读打开 SQLite 做 integrity_check、quick_check、revision 与计数核对，并校验密钥副本与 compose 副本的权限/大小/SHA-256，complete restore set 才计入“至少 2 组可恢复”的独立保护屏障。旧格式/无 manifest 备份继续受保护不自动删除；损坏或不可信 ledger、目录权限、owner、hardlink、symlink 一律 fail-closed，失败或部分完成不再显示 normal，回收量区分实际删除文件字节、镜像估算与文件系统净变化。应用自动备份与部署/维护备份共用同一预算与保护规则，应用内删除入口改为 409 拒绝，下载副本单飞并在取消/失败时清理。身份盘点缓存改为 summary/page 同 generation 快照、按精确 page key 单飞、有界 outcomes（只存错误类型与短文本）；恢复预演关闭改为 drain 屏障，旧 worker 未退出前拒绝新预演，需显式重新启动才恢复。无数据库迁移（保持 0019）。
- **v0.1.53 存储策略快照契约热修（iteration 067 部署后修复）**：`storage_maintenance.py` 写出的容器日志 `max_file` 改为字符串，与 `GET /api/system/storage-policy` 的快照模型一致；API 对 `driver/max_size/max_file/compliant` 允许未知为 null，并兼容读取 v0.1.52 已落盘的整数 `max_file`；新增生产者快照与 API 模型交叉校验及未知日志字段回归测试。无数据库迁移（保持 0019）。
- **v0.1.52 生产存储生命周期、读取诊断窗口语义与有界盘点（iteration 067）**：新增宿主机 `scripts/ops/storage_maintenance.py` 存储治理作业：按独占占用盘点 tg-copy 镜像，保留当前健康镜像 + 1 个已验证回滚镜像，按 ID 精确 `docker image rm`（无 `-f`、无全局 prune），受统一 `.deploy.lock` 保护，默认 dry-run；部署备份带 manifest（在线 SQLite 备份、integrity、SHA-256、字节数、revision、UTC 时间、来源镜像/版本、兼容回滚镜像、secret.key 存在性/权限，不含密钥），保留最近 3 组已验证完整部署集合并保证至少 2 组可恢复集合，旧格式无 manifest 备份作为受保护 legacy 保留并单独报告；缓存 2 GiB、托管总占用 5 GiB 软预算，宿主机可用空间告警 `max(20%, 12GiB)`、硬门禁 `max(10%, 8GiB)` 加预计峰值；日志保持 json-file 10m×3。`storage-status.json` 以有界无路径/无密钥 schema 原子落盘，`GET /api/system/storage-policy` 校验 schema/大小/26h 过期/时钟偏移/权限并显式返回 normal/warn/blocked/stale/no_report/permission/invalid，设置页新增只读「存储与保留策略」卡片。读取诊断的 `settled_from_outside_window` 改为快照窗口语义，活动未跟踪请求独立计数，失真记录淘汰后不再误报 full。身份盘点把 not_applicable 限定为契约证明状态，legacy 补齐 document_size_mismatch/send_state_unconfirmed 硬冲突，过滤/统计/分页全部下推 SQL，summary 与分页同快照，缓存有界并支持同 key singleflight；20k 合成数据分页延迟 662ms、事件循环最大延迟 6.3ms。恢复预演 POST 的 Pydantic 校验与 JSON 序列化移入 worker，显式 lease 生命周期覆盖发送失败/慢客户端/取消/关闭，64 位整数原样保留。Rust 仅报告与基准元数据更新，不宣称加速；无数据库迁移（保持 0019）。
- **v0.1.51 身份证据分类、读取诊断跨桶守恒与预演资源闭环（iteration 066）**：媒体库身份盘点改为严格分类（complete/insufficient/conflict/legacy/not_applicable，22 个稳定原因），只按 current version 校验完整分片布局、字节偏移、频道/消息/document/大小/账号绑定、分片状态与投递证据；负数 send_random_id 不再误判，缺分片、数量不符、缺口重叠、重复消息、文档大小不符、旧空 UUID、当前与旧版本共存都给出明确原因，不借其他版本；summary 与列表同源、分区守恒，新增 category/reason 过滤、分页、统计时点与 stale 标记，只读不触 Telegram。UI 盘点卡片支持按分类/原因筛选分页并直达现有文件详情（`/api/library/entries/{fileId}`），保留库/账号范围与 URL 深链。读取诊断补上 start 桶晚于 finish 后过期时的跨桶守恒与 partial/untracked 口径，overflow 百分位与复制文案一致。账号健康先按状态分层取数，不再被 skipped 挤掉 failed/retry/flood；异常事件按真实时间窗，`/deliveries?delivery=ID` 深链带账号 scope。恢复预演 reservation lease 绑定真实 worker 生命周期（取消、排队、shutdown 不泄漏），原始 Manifest 下载、报告下载与 POST 报告统一准入/总 deadline/offload，503 带 Retry-After，POST 响应体在发送完成前保持 lease；默认 admission 预算提升到 320MiB（2×160MiB 估算上限）。基准脚本记录 commit/环境/CPU/版本与真实 socket 路由、1MiB/8MiB 并发 2、取消与过载，CI 基准产物改名 `bench-manifest-066.json`。无数据库迁移（保持 0019）。
- **v0.1.50 Telegram 健康与限流诊断、资源安全与 legacy identity 盘点（iteration 065）**：账号卡片新增真实投递健康摘要，分开显示在线/暂停、待发/重试/失败/耗尽、当前冷却或最近观测到的 FloodWait、catch-up 不可访问/权限失败、最近 3 条异常优先事件与完整展开；所有异常只显示稳定分类标签，不返回原始异常、频道名或远端 ID，深链 `/deliveries?delivery=ID` 复用现有投递详情并做账号 scope 校验。读取诊断在 scope 满时优先淘汰最久未访问的 inactive scope，active 固定；全部 active 时明确 partial/untracked，不把未跟踪当零流量；新增显式 >60s overflow 桶、跨桶计数守恒和 24h/5min 桶边界说明。WebDAV 从 preflight 到最终 send 统一 exactly-once finish、slot release 与 generator close，buffered 读的完整 payload 在 send 完成前持续占用有界 buffer 槽，stream slot 在发送前释放。具体 version_uuid 无 child rows 时 fail closed，不再借 empty-UUID/parts_json；合法 legacy 仍保留。恢复预演改用 owned bounded ThreadPoolExecutor，permit 绑定真实线程退出；加载 material 前有 active/waiter/bytes admission，新增整个 preview 请求总 deadline，超时返回 503 preview_busy + Retry-After，取消只停止等待、运行线程保留额度。新增只读 legacy identity inventory（按库/账号/current version 聚合，不触 Telegram、不写库、不返回远端 ID）。无数据库迁移（保持 0019）。
- **v0.1.49 可信读取诊断、单快照读取规划与非阻塞校验（iteration 064）**：读取诊断改为按 ASGI 成功发送边界统计，区分请求开始、身份锁定、响应头、首个非空 body frame 被接受、body 完成、reader 产出字节与 ASGI accepted 字节；buffered 与 streaming 共用同一状态机，generator 结束或终帧发送失败不会提前记为完成，send 抛错不计未接受字节。窗口改为真正滚动的 24 小时（5 分钟 bucket × 288），scope 持续活跃时旧数据仍会淘汰；active 请求不被 LRU/TTL 淘汰，全部 scope 活跃时新 scope 明确以不暴露计数的方式服务。WebDAV 元数据、Telegram 元数据 RPC、Telegram 媒体负载、cache hit/miss/coalesced/bypass、cache hit 是否伴随 legacy identity RPC 分开显示；最近请求仍不存路径、document id、token 或响应体。WebDAV 读路径一次 `load_parts` 生成不可变 `ReadPlan`（绑定库/账号/频道、文件快照、范围、分片 fingerprint 与 touched legacy 身份），在发送响应头前完成 legacy 身份锁定，失败返回 5xx/503 且 0 媒体负载；严格 legacy 解析只接受 built-in int，拒绝 bool/float/字符串/i64 溢出，重复 message 在频道 canonical 化后 fail closed。PyO3 native 校验在 Rust-owned 输入上通过 `py.detach` 释放 GIL，恢复预演把 DB 阶段与纯 CPU 校验/报告阶段分离，CPU 进入有界 `anyio.to_thread` worker（默认并发 2、admission timeout 503），保留独立 Python 审计。基准统一 nearest-rank percentile 与样本门槛，增加真实 WebDAV cache-hit Range、`/healthz`、event-loop heartbeat、RSS baseline/peak/delta、8 MiB route 采样与 10 KiB/1 MiB 并发 2 探针。无数据库迁移（保持 0019）；不新增 Rust range planner，Python planner 继续作为权威实现。
- **v0.1.48 读取诊断、本地优先 Range 规划与严格 Native 合同（iteration 063）**：媒体库“访问”新增按库/账号隔离的只读读取诊断，展示真实 WebDAV GET/Range 的首字节、发送与上游字节、缓存命中/合并/旁路、元数据调用与错误分类；进程本地有界窗口（最多 64 个作用域、20 条最近记录），重启清空且不跨 worker 共享，不新增一级菜单或一键修复。WebDAV 读路径先完成本地 Range/边界/版本/分片拓扑/账号频道/文档大小/segments 规划，非法或缺口请求在远端身份确认前拒绝（0 元数据调用、0 负载 I/O）；仅解析本次触及的旧分片身份，保留全局完整性、版本锁定、热缓存、合并、取消、短读与低磁盘语义。Native 合同版本改由 Python 参考合同独立期望，native 返回值经过精确字段集、严格类型敏感 JSON、错误状态/错误码与 scope evidence 校验；rust 模式仍执行独立 Python 审计，shadow 全字段严格比较，错误证据不得降级为 clean。共享 golden vectors 增至 34 个，CI 增加真实 wheel 与 Python 差分、合成尺寸/审计/shadow/route 基准（10 KiB、1 MiB、近 8 MiB）。Range 规划基准（128 分片、8 MiB）valid p50 约 84 µs、rejected p50 约 0.5 µs，未显示为 CPU/分配热点，因此不新增 Rust range core。恢复预演技术详情显示实际验证模式、native 元数据与 Python 独立审计，原始 Manifest 大小命名准确，本地一致原因使用中性色。无数据库迁移（保持 0019）。
- **v0.1.47 原生 Manifest 核心与无损恢复预演（iteration 062）**：恢复预演报告直接导出当次 POST 响应的原始 UTF-8 bytes，不再经 `JSON.stringify` 重排，保留超过 2^53 的 i64 字段；下载前校验请求 token、库/账号/generation 身份、原始 SHA-256 与 UTF-8 文本，旧 GET 报告接口仅保留兼容并明确按当前数据库重算。结果视图按差异优先排序并实际分页（25/50 条），支持搜索、分类筛选、页大小重置、紧凑摘要、重新预演与技术详情（真实 engine/shadow/native/scope evidence）。新增纯 Rust Manifest envelope 核心与 PyO3/maturin wheel（`RESTORE_MANIFEST_ENGINE=python|shadow|rust`，默认 python；shadow 以 Python 为权威并比较全部安全字段与解析数据，rust 返回结果须经原始字节、身份、scope 与严格 JSON 审计，缺失或 ABI/合同不兼容 fail closed），Python/Rust 共用 28 个 golden vectors。CI 增加 Rust fmt/check/clippy/test/audit 与 wheel import，镜像多阶段构建 wheel 且 runtime 不保留工具链。无数据库迁移。
- **v0.1.46 恢复预演可靠性与严格 Manifest 合同（iteration 061）**：修复 `/library?lib=N&xrestore=1` 深链与账号切换，显式库无效/无权限时显示错误且不静默回落；恢复预演请求使用取消、序号和完整材料身份防止迟到串库/串 generation，结果切换为独立视图并提供“返回材料列表”。预演报告改为当次响应的内存 JSON 快照（完整条目、生成时间与限制），旧 GET 仅保留兼容并明确会按当前数据库重算；原始 Manifest 仍下载原文。新增严格 Manifest envelope 合同（严格 JSON/整数/UUID/时区/scope 证据/原文规模/空清单与计数一致性 clean 约束）、Pydantic 响应/错误合同、`RESTORE_MANIFEST_ENGINE=python|shadow|rust` fail-closed 开关，以及实际 import 确认的库/账号锁定与二次校验。Rust 核心因本地构建门禁未完成，未启用；无数据库迁移。
- **v0.1.45 Manifest 恢复预演工作台（iteration 060）**：媒体库“访问 → 索引恢复”新增只读恢复预演，按任务与 generation 列出账本（及无账本时的历史任务指针）并选择精确一代；预演校验原始 UTF-8 Manifest 的 SHA-256/大小/身份/库范围，只按清单路径比较本地当前索引，复用导入器分类并保守降级证据不足项，结果区分本地一致/可能新增/冲突/删除标记/证据不足/缺少必要信息及单列无效条目。可下载原始 Manifest 与预演报告；下载/报告响应为 attachment + private, no-store。实际“从频道重建索引”仍是原导入行为，改为明确确认且与预演隔离，取消不发请求。无数据库迁移。
- **v0.1.44 远端检查队列与结果工作台（iteration 059）**：归档异常可按精确版本选择当前索引或候选版本（每批最多 5 个目标、合计 64 分片），跨筛选保留选择托盘，先看纯数据库预览再确认入队；批次带幂等键与 30 分钟排队有效期。新增检查队列/记录视图（深链接 `?lib=N&xqueue=1`），显示真实逐片进度、等待原因、取消排队/取消本批、统计筛选与分页，并可打开精确版本。结果按当前绑定实时判定适用性：仅 `as_of` 的元数据一致显示为当时一致，目标/角色/分片变化或无法确认时保留历史记录但不显示绿色通过。后端迁移 0019 增加批次、到期、取消字段与批量幂等表；worker 逐片持久进度、遵守共享 FloodWait/账号暂停、不抢占上传/校验任务；取消仅影响尚未开始的排队项。真实生产远端检查仍需明确授权。
- **v0.1.43 精确版本远端元数据检查（iteration 058）**：普通文件详情与归档异常候选对比可按精确版本手动检查 Telegram 远端元数据（仅消息元数据，不下载/不读哈希）；结果持久化并明确区分一致、缺失、身份/大小不符、限流、权限、离线、超时与目标已变化。每账号最多一个活动检查、全局一个运行中检查、最多 32 分片/60 秒预算、短冷却、有界队列；不修改当前索引、校验、Manifest、清理或人工核查记录。审核草稿绑定打开时的证据指纹与 revision，后台变化时保留草稿并要求显式重新确认。清理回执按 attempt/文件/版本/任务/source identity 唯一对账，避免旧回执误改其他 intent。迁移 0018。

## 更新日志

### 2026-12-15

- **v0.1.22 待复核媒体与调度证据修正**：媒体库新增只读“待复核媒体”卡片，展示 Amane `fail`/`needs_review` 固定目录的可信数量、分类、等待时间与逐项安全摘要；未证明独占物理块时显示“物理占用未知”，逻辑大小不当作可回收空间，不提供删除或批量重试。修正下载队列对容量守卫、淘汰预算和同代任务证据的判断：缺少速度字段、Guard 逐任务决定或 Reaper 证据时不再猜测等待原因，过期/无效来源不参与推断；无数据库迁移。监控端可选覆盖 `QB_MONITOR_GUARD_STATE`（默认 `/opt/media-capacity/state.json`）、`QB_MONITOR_REVIEW_FAIL_ROOT`、`QB_MONITOR_REVIEW_NEEDS_REVIEW_ROOT`（默认 `/mnt/gx/complete/{fail,needs_review}`）和 `QB_MONITOR_AMANE_DB`（默认 `/opt/amane/data/amane.db`）；复核快照只读取固定目录的直接视频文件并输出匿名摘要。
- **v0.1.21 下载队列明细与数据源状态**：Dashboard “下载与媒体流转” 卡片新增默认折叠的只读“查看下载队列”（最多 12 条安全短 ID 任务，显示阶段、等待原因、进度/剩余/速度/种子/探测时间）；显示各数据源的新鲜/过期/无效状态，预算受阻不再遮盖真实下载活动，缺失值显示为未知。监控端修正同一代任务速度、事件账本代际与时间戳、预算滚动口径和 fixture 数据守恒；无数据库迁移。
- **v0.1.20 下载与媒体流转运行摘要**：Dashboard 新增只读“下载与媒体流转”卡片，经 `GET /api/runtime-summary` 读取主机监控写入的有界快照，展示内容槽、采样速度、元数据、守卫空间、淘汰预算与 24 小时媒体上传；缺失、过期或版本不兼容显示为未知/过期，不伪装成 0。另修正元数据任务共享路径误拦与仅删除条目时的 `delete_files=false` 保护；无数据库迁移。
- **v0.1.19 真实事件账本与 039 可靠性修复**：删除按排队/停止年龄淘汰的路径，恢复仅基于真实 active 探测的 FAST_TURNOVER；补齐暂停/中断期间的速度与无进展窗口重置、20 分钟最小 active 窗，以及“swarm 可用性 + 真实无进展”双证据。qB handoff 在 marker 持久化后写入私有事件，监控记录同代次 accepted→probe→handoff→job→manifest→cleanup 账本；marker-only ready 目录获得更长隔离宽限。Telethon 导出媒体 DC sender 失败时显式断开；Library 缺失源清理可安全移除已消费 marker。投递详情到规则详情的返回保留筛选条件。无数据库迁移。

### 2026-12-14

- **v0.1.18 FAST_TURNOVER 与可执行下一步**：qB 接收与下载解耦，外部任务先入队，不再因队列/容量拒绝；Reaper 新增 FAST_TURNOVER 证据门，只按真实 active 时间、字节进度、慢速窗口、ETA 与元数据超时判断，排队/暂停/容量阻塞不计失败；普通失败不进入长冷停，墓碑仅保留 7 天历史且不阻止手动重新添加。发布工作流从 `pyproject.toml`/标签校验版本，显式输入与源版本/标签不一致时在构建前失败。概览新增基于真实账号状态、24 小时失败与待投递的“需要处理”入口，只链接不自动执行。无数据库迁移。
- **v0.1.17 任务筛选与回执校正**：清理回执改为互斥分类，`total` 等于已删除、失败、待校验、待清理、来源未知、无来源和当前策略保留之和；已删除/失败的行不再因为 watch 来源或路径字段被二次计入。`retained` 只表示“当前 watch 策略仍保留”，不追溯历史原因；历史无来源行仍是“来源未知”，不回填。任务列表新增可选的 `status`/`kind` 筛选，与 `total/limit/offset/anchor_id` 组合分页；筛选条件保存在 URL，深链任务被筛选排除时仍显示任务本身并明确提示。非法筛选值返回 422。无数据库迁移。

- **v0.1.16 清理回执**：任务详情只读返回 `清理记录`，把已删除、失败、待校验/待清理、来源未知、无来源和按策略保留分开计数；它来自服务端文件记录，不代表已确认回收的物理字节。历史无来源行显示“来源未知”，不回填、不据此删除或恢复任何文件。任务接口继续兼容 `{"items": []}` 并保留 `total/limit/offset/anchor_id`；新增真实后端 Playwright 集成测试（临时 SQLite、合成账号/媒体库/任务），覆盖登录、分页、深链、回执和 404。

- **v0.1.15 任务分页与深链**：媒体库任务接口返回 `total/limit/offset`，前端按 50 条分页并在刷新后校正越界页码，翻页以第一页最大任务 ID 为锚，新增任务不会让后续页重复或跳过；任务 ID 可复制为 `/library?job=ID` 深链，打开后自动切换到对应媒体库/任务页并展开该任务，跨账号、无效 ID 和 404 只显示明确的不可用状态，不泄露任务是否存在。历史任务、普通上传和没有 qB 来源的任务保持“未记录”，不做猜测回填。watch 源清理现在只处理 manifest 已发送且任务完成的行，上传中的已校验文件不会在 manifest 落库前被清理循环提前删除。

### 2026-12-13

- **v0.1.14 任务来源链**：qB handoff 在 `.tgcopy-done` 声明里记录短 hash、名称、大小、下载完成和交接时间；媒体库 watch 任务把这些只读证据带入任务详情，历史任务和非 qB 上传显示“未记录”，不猜测回填。接口只返回 12 位短 hash，不返回完整 torrent hash、下载路径、magnet 或凭据；来源链不是删除/重新入队授权。

- **死种回收区分系统冷却与用户暂停**：qB 5 的 `pausedDL` 始终按用户暂停保护；`stoppedDL` 只有来自 guard `paused_hashes`/`blocked_hashes`，或 `cold.json` 中带同代次 `source`、`stop_confirmed`、`added_on`/`size` 的系统冷却记录，才进入正常证据门。旧 cold 记录没有来源时继续保护，不批量回填；系统冷却到期后也只作为 guard 的候选，reaper 不启动、不删除未成熟项。`park_rotation`/`cold_park` 只在 stop 成功且回读确认同代次已停止后落 cold；API 200 但状态未变、失败或 dry-run 不写 cold，也不产生所有权。

### 2026-12-11

- **v0.1.13 平板宽度修复**：媒体库选择器在 768px 不再按选项文本撑宽页面；
  320/768 无横向滚动，桌面和 390px 行为不变。
- **v0.1.12 设置与媒体库收口**：设置页按“常用 / 账号与安全 / 传输 / 系统维护”分区，
  低频参数按需展开；媒体库摘要压成一行，任务页可展开来源、manifest、路径与失败原因；
  移动端选择器、底部安全区和长页面导航不再互相遮挡。任务接口只读返回 `source_id` /
  `watch_source_id`，历史任务不回填；qB 旧状态自动迁移为滚动预算事件。
- **v0.1.11 空数据图表**：流量页在周期内所有小时桶都为 0 时，不再画一条 1–4 B 的
  无意义坐标轴和悬空曲线，改为直接显示“这段时间还没有流量”；有数据时保持原图表。
- **v0.1.10 容量账本与淘汰事务**：把“永久超过单任务硬上限”和“暂时没有 room”分开；
  reaper 的 oversize 规则只处理 `size > 20 GiB` 且观察满 6 小时的任务，容量 blocked 必须满
  7 天；guard 保留 8 天 blocked 时间戳作为缓冲。淘汰预算改为滚动 24 小时，按实际已下载
  字节计，跨午夜/重启/并发不重置；删除前先持久化 intent 并 fsync，确认 hash 消失后才写
  `evictions.jsonl`、记预算和 7 天冷却；重启后按 pending 对账，不重复删除同一 generation。
  新增 watch job 的 `source_id`/`watch_source_id`，历史任务不猜测回填。guard 状态输出整数
  `total_bytes`/`health_bytes`/`warning_bytes`/`hard_bytes`，以实际挂载为准。
- **v0.1.9 小范围整帧返回**：v0.1.8 的自然日志仍有 63 次
  `ASGI callable returned without completing response`，全部发生在 206 图片响应之后；
  Starlette 1.10/ASGI 2.3 的流式任务组可能在最后一个数据块后、空终止帧前被取消。
  ≤8 MiB 的范围改为在释放槽位前完整读出，用一个 `Response` 帧返回，消除单独的终止帧；
  大视频继续走流式路径。
- **容量守卫不再删除种子**：6 小时超限清理会在磁盘持续紧张时删除用户种子及文件；
  2026-12-11 04:08 删除了 19.48 GB 的 `69da08fa`。守卫现在只保留 blocked 状态和文件，
  由操作者决定删除或等待空间恢复；`CAPACITY_OVERSIZE_TTL_SECONDS` 仅保留兼容解析。

### 2026-12-10

- **v0.1.8 完整图片探测收尾**：v0.1.7 的 50ms 只覆盖抛 `Content-Length` 的未完成 body；
  自然 Jellyfin 扫描仍出现 11 次 `ASGI callable returned without completing response`，
  因为小图片 body 已完成、最终空帧被 uvicorn 丢弃。流式返回成功后同样让出 50ms，覆盖
  该路径；新增真实 socket 完整图片测试。
- **v0.1.7 客户端断开收尾**：纯 ASGI 边界消除了短 body 异常，但 206 客户端提前关闭时
  Starlette 可能先看到 `http.disconnect`、uvicorn 的 `connection_lost` 尚未置位，导致
  `ASGI callable returned without completing response`。在返回前让出 50ms，让 uvicorn
  观察断开；真实 206 socket 测试同时断言不再出现该错误。
- **v0.1.6 安全边界与备份门禁**：为纯 ASGI `BoundaryMiddleware` 补齐 CSRF 先于路由副作用、
  Cookie 属性、WebDAV Basic/Bearer、401/404/405 安全头和真实 206 图片断连测试；生产应用更新
  必须走 `deploy_app.py`，先做 SQLite online backup 并校验 `integrity`/revision，备份失败即阻止
  `docker compose up`；资源门禁在解析前拒绝 symlink scratch，pytest 使用项目内 `.tmp` 并由
  `flock` 串行化；RSS 重抓计划接受 `data/rss` 父目录并报告可用空间。健康检查与 Telethon
  客户端版本号统一为包版本，不再固定上报 `0.1.0`。
- **v0.1.5 流式边界修复**：移除四个 `BaseHTTPMiddleware`，改为纯 ASGI
  `BoundaryMiddleware`，WebDAV 的 206 响应不再被中间件重新发送；客户端提前断开不会在
  中间件任务中产生 `Content-Length` 异常。pre-push 改为资源门禁 + secret scan，pytest
  固定使用项目内 `.tmp/pytest`，不再写满共享 `/tmp`。
- **v0.1.4 主动审计修复**：Amane marker 不再只凭时间窗选目录，必须通过 ORGANIZE 的
  `task_links` 找到 DONE SCRAPE 父任务并匹配 `number`；重试耗尽进入持久 `needs_review`，
  不再静默丢失；`--prune` 校验目录 device/inode，拒绝恢复旧声明到重建目录。容量 guard
  只恢复自己暂停的种子，并按排队时间避免大文件被小文件长期饿死；日志捕获增加无输出超时；
  WebDAV 上游超时不再伪装成客户端取消；历史 manifest 状态进入 OpenAPI/前端。
- **v0.1.3 主动审计修复**：容量 guard 不再在 oversize 放行时直接 `start`，避免绕过单活跃槽位
  后一分钟又被 park；Amane marker 的歧义任务改为 `deferred` 有界退避，高水位继续前进，不再
  让一个长期歧义任务反复扫描后续任务；`--prune` 可从 bundle 内或父目录恢复崩溃遗留的临时声明。
- **日志捕获边界**：`capture_container_logs.py` 现在按字节限制输入（默认 64 MiB）、限制运行
  60s 和单行 1 MiB，达到上限会终止 `docker logs`；stderr 继续合并，JSON 记录截断原因。
- **上游失败不伪装成客户端取消**：WebDAV body 生成器抛错后，uvicorn 的短 body 异常保留为
  ERROR 并带上游错误；只有生成器未完成且确实是客户端关闭时才按取消处理。
- **旧 manifest 可读**：API 增加 `manifest_state_effective`，有 `manifest_message_id` 但列为
  `none` 的历史任务显示 `legacy_recorded`，不误报未发送，也不伪造回填。
- **v0.1.2 客户端取消与审计修复**：WebDAV 流式响应现在保留原始 ASGI scope；只有
  body 生成器完整结束但字节数不足才记为短读，客户端在图片探测后主动关闭连接不再
  产生 `Response content shorter than Content-Length` 错误。v0.1.1 日志中 96 次
  Jellyfin 图片探测错误由此消除。
- **日志捕获**：`capture_container_logs.py` 合并 stderr，保留 WARNING/Traceback，
  并输出 `level_counts`；旧的仅 stdout 捕获会把错误日志静默丢弃。
- **Amane marker**：非阻塞 `flock` 防止 timer 与手工扫描并发；歧义 bundle 进入有界
  `deferred` 重试，高水位继续前进，不再阻塞后续任务。

- **v0.1.1**：客户端在 Range 响应头之后主动断开时，uvicorn 会把最后空 body 报成
  `Response content shorter than Content-Length`。服务端先用 `receive()` 确认连接已断开，
  确认后才抑制该错误并释放流槽；真实短读仍然抛出并记录。
- **v0.1.0 稳定版**：Amane bundle 声明只接受单次干净整理任务，候选不唯一时不写声明；`--prune`
  限定在配置输出根内，拒绝符号链接和仍含文件的目录，删除声明失败可恢复。WebDAV MOVE 不再走
  远端消息删除路径；`0010` 保持当前 revision，回滚优先前向修复，不恢复旧 `0009` 丢失真实上传。
- **Telegram 消息身份（rc.5，迁移 0010）**：`library_parts` 新增 `channel_id`，分片身份统一为
  `(channel_id, message_id)`。不同频道相同 message_id 不再被当成共享引用；旧行按所属库频道回填，
  仍为 0 的行视为未知 peer，删除返回 409 并保留索引。manifest、parts_json、导入和清理恢复都携带该身份。
- **Amane 完整侧车（rc.5）**：`amane_bundle_marker.py` 从 ORGANIZE DONE 任务写目录级
  `.tgcopy-done`，逐文件绑定 size/mtime_ns。Amane finish 与 Unraid 输出恢复为 `marker/all`，
  fail 保持 `marker/video` 隔离；不再用 `atomic/video` 长期牺牲海报、NFO、字幕和外部音轨。
- **首次重建会话**：`PacedClient` 用 `None` 表示“从未重建”，避免主机刚启动时
  `time.monotonic()` 小于冷却窗口而跳过第一次重建。
- **日志留存**：新增 `capture_container_logs.py`，容器替换前保存脱敏、限 20 MiB 的版本化日志和摘要。
- **侧车安全（rc.4）**：新增 `include_mode=video`。Amane 的图片、NFO、字幕是 `unlink` 后
  `copyfile` 直写最终名，不能按 `atomic` 索引；Amane finish、Unraid、fail 已改为只索引视频。
  fail 目录改为 `marker` 隔离，不再自动上传半成品。Jellyfin 收藏仍为 `atomic/all`，因为
  它对本机和侧车都使用 `.part` + `fsync` + `os.replace`。
- **settle 不再放行**：`settle` 和 `marker` 都必须有匹配的 `.tgcopy-done`；旧的全局开关
  只保留兼容，不再能关闭删除闸门。新建监听源默认 `marker`。
- **共享引用复查**：清理重试前重新检查同一消息是否已被其他索引行引用；MOVE 命中已索引目标
  仍在任何删除前返回 `409`。
- **回滚规则**：禁止在 rc.3 已写入新数据后恢复 0008 备份；代码回滚优先，数据库保持当前
  revision，禁止恢复 `completion=false`。详见 `docs/release-policy.md`。
- **文件墓碑（迁移 0008）**：删除先写 `deleted_at`，读取视图立即隐藏；远端清理失败由
  `library_cleanups` 重试，路径不会被新上传悄悄复用。
- **删除前写者检查**：源文件仍有 `O_WRONLY/O_RDWR` 句柄时返回 `busy` 并保留，避免边写边删。
- **真实 socket 验证**：全应用 uvicorn/httptools 测试覆盖响应中途断连与信号量等待超时，
  槽位不泄漏。
- **可恢复删除（迁移 0007）**：`library_cleanups` 持久化删除意图、peer 与 message_ids；共享分片
  有引用保护；远端失败保留索引；worker 启动重试 pending/failed，最多 5 次后保持可见。
- **完成声明**：`LIBRARY_WATCH_COMPLETION=marker` 要求 `.tgcopy-done` 且 size/mtime_ns 匹配；
  qB handoff 原子移动后写声明。默认仍为 `settle`，生产路径需逐根迁移。
- **manifest 幂等**：`random_id` 由 library+job 稳定生成并持久化，重试复用；发送失败按
  30s/60s/… 重排队，8 次后失败并保留源。
- **FloodWait**：移除 300s 截断，任务按服务端 deadline 重排；900s 回归测试。
- **磁盘卫生**：新增 `disk_hygiene.py` 与每日 timer，清理有界的历史日志/备份，保留最新 N 份。

### 2026-12-09

- **WebDAV 覆盖/移动默认拒绝**：PUT/MOVE 命中已索引文件直接 `409`，发生在读 body、改宿主文件、
  删 Telegram 分片之前；需要替换时先删除或换路径。分批删除失败只保留可重试的 DB 行，不再出现
  「消息已删、索引还在」。上传任务只有在 manifest 真正发布后才删源。
- **manifest 状态可观测**：`library_jobs.manifest_state/attempts`（迁移 0006）；发送失败按
  30s/60s/… 重排队，最多 8 次，任务不再以 `done` 掩盖「没有清单」，API 暴露两个字段。
- **分片读取严格校验拓扑**：重复 idx、负偏移、零长度、gap/overlap 直接报 `MissingPart`，
  `read_exact` 不再静默跳过缺口；WebDAV 在发响应头前预检索引，缓存块长度不符即失效重取。
- **FloodWait 不再占用上传槽**：库任务按服务端 deadline 写 `next_run_at` 重排，去掉 300s 截断。
- **RSS 缩略图**：`prune()._sweep()` 增加 1 小时 grace；新增默认 dry-run 的
  `scripts/ops/rss_media_repair.py`（仅在同槽位 orig 仍存在时可重建）。
- **部署**：两套 compose 的 `LIBRARY_*` 改为 `${VAR:-default}` 可覆盖（`LIBRARY_WRITE_ENABLED`
  仍强制 `"false"`）；`tgcopy-media.service` 改 `Type=notify` + 读探针 + StartLimit，rclone
  v1.59.2 起已支持 notify，不再要求 >=1.66。

- **WebDAV 读流槽位默认值 2 → 8**（`LIBRARY_STREAM_CONCURRENCY`）。槽位在整段响应体期间占用，
  Jellyfin 扫描一个大文件、镜像任务再拉一个就会占满，其余请求全部「响应头已发、body 不来」。
  `backend/app/config.py`、`.env.example`、`deploy/`、`docs/deploy.md` 已同步；部署时按预期并发
  长读流数继续上调，不要贴着业务量设。
- **容量 guard 重做准入与恢复**：单种子准入闸口（`CAPACITY_GATE_ABOVE_BYTES`，10 GiB）与硬上限
  （`CAPACITY_MAX_SINGLE_BYTES`，20 GiB）分离；封禁带时间戳与 7 天 TTL；连续 6 小时都放不下的
  大种直接删除（`CAPACITY_OVERSIZE_TTL_SECONDS`）；告警时间戳移入独立 `alerts.json`；紧急线可停
  整条管线服务与 qB 容器；欠量计算纳入 guard 自己暂停的种子，消除 stop/resume 抖动。
- **死种回收改为按实际下载时间判定**：排队、等元数据、被 guard 暂停都不计入停滞时钟；新增整群无种
  （`swarm-seedless`）、慢速轮转（`rotate-slow-*`）、前线停滞（`frontier-stalled`）、元数据黑洞与
  30 天 queue TTL；未下完的种子先 cold 停放（保留文件，12 小时后重试，3 次 / 7 天才删）。
- **新增 `qb_meta_warmup.py`**：临时抬高 `max_active_downloads` 并全局限速 1 MiB/s，轮转给排队
  磁力链抓元数据，结束后恢复原偏好，且不复活 reaper 的 cold 队列。

### 2026-12-08

- **入库完整性门禁**：`backend/app/library/integrity.py` 在 watch source 排队前解析 ISO-BMFF box 链，
  拦截「跨设备复制被挂起」产生的半截 mp4（`.mp4/.m4v/.mov`）；命中后移到源目录的 `.quarantine/`，
  并把原因写进 source 的 `last_error`。配置 `LIBRARY_WATCH_INTEGRITY=mp4|off`（默认 `mp4`）。
  校验只认已知顶层 box，并容忍 ≤1 MiB 的尾部填充，避免把聚合站的填充字节误判成截断。
- **`qb_handoff` 完成判定修正**：以 `amount_left == 0`（或 progress ≥ 0.999999）为准，并接受
  `stoppedDL`/`stalledDL`/`pausedDL`；容量 guard 暂停后，已完成的种子不会再卡在下载目录。
- **Jellyfin 收藏镜像**：新增 `scripts/ops/jellyfin_favorites_sync.py` 与 systemd unit，把收藏逐个
  下载到 watch source 暂存目录，由 tg-copy 上传、校验、删除；`verify_jellyfin_mirror.py` 对账视频
  与刮削文件。脚本支持断点续传、单文件锁、磁盘余量检查和失败隔离。
- **前端**：新建媒体库对话框不再因为账号列表每 15 秒刷新而重置已填写的表单。

### 测试与文档

- 新增 `test_library_integrity.py`、`test_ops_jellyfin_favorites_sync.py`、`test_ops_qb_meta_warmup.py`、
  `test_ops_verify_jellyfin_mirror.py`，并扩充 reaper / capacity guard 的回归测试。
- `scripts/ops/README.md` 补充容量 guard 准入公式、死种回收策略、完整性门禁、读流槽位事故记录与
  收藏镜像的安装 / 对账步骤。

> 升级提示：`git pull` 后重建镜像；确认 `.env` 的 `LIBRARY_STREAM_CONCURRENCY` 不低于 8，
> `LIBRARY_WATCH_INTEGRITY` 保持默认 `mp4`（除非宿主机没有可解析的容器）。

---

## 1. 组件与端口

| 组件 | 作用 | 默认监听 | 是否公网 |
| --- | --- | --- | --- |
| `qbittorrent` | 下载 | `127.0.0.1:8080`，`6881/tcp+udp` | 仅 6881 |
| `amane` | 刮削、重命名、整理 | `127.0.0.1:8100` | 否 |
| `tg-copy` | Telegram 上传 / WebDAV / 管理 UI | `127.0.0.1:8000` | 由 Caddy 代理 |
| `openlist` | WebDAV 浏览层 | `127.0.0.1:5244` | 否 |
| `jellyfin` | 媒体串流 | `127.0.0.1:8096` | 由 Caddy 代理 |
| `caddy` | TLS / 反向代理 | `80`、`443` | 是 |
| `tgcopy-media` | rclone 只读挂载 `/mnt/tg-media` | 宿主机 systemd | 否 |
| `qb_handoff` | qB 完成项 → `ready` | 宿主机 systemd | 否 |
| `media_capacity_guard` | 磁盘低水位保护 | 宿主机 systemd | 否 |
| `amane_fail_mover` | 刮削失败 / 孤儿文件 → `fail` | 宿主机 systemd | 否 |
| `qb_dead_reaper` | 清理长时间无进度或持续低速的种子 | 宿主机 systemd timer | 否 |

> 所有 `<...>` 都是占位符。不要把真实的 `api_id`、`api_hash`、WebDAV token、
> qB 密码、Telegram session 或 `secret.key` 提交到 Git。

---

## 2. 前置条件

- 一台能稳定访问 Telegram 的 VPS（建议 2 vCPU / 2 GB 内存 / 100 GB 磁盘起步）
- Docker Engine 24+ 与 Docker Compose v2
- 自己的 Telegram 应用：<https://my.telegram.org/apps>
- 一个已登录的 Telegram 账号；该账号需要是媒体频道管理员
- 两个域名（例如 `tgfile.example.com`、`jellyfin.example.com`）的 A/AAAA 记录
- 可选：Cloudflare 只做 DNS；WebDAV 和视频串流建议 DNS-only，避免代理层额外限制

安装基础软件：

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-v2 ffmpeg rclone curl ca-certificates
sudo systemctl enable --now docker
docker compose version
ffprobe -version | head -1
rclone version | head -1
```

如果使用 Docker 官方仓库，按官方文档安装 `docker-ce` / `docker-compose-plugin` 即可；
只要 `docker compose version` 能正常输出即可。

---

## 3. 创建目录和权限

所有容器统一使用 UID/GID `10001`（可在 `deploy/.env` 改 `PUID`/`PGID`）。

```bash
sudo mkdir -p /opt/tg-explore
sudo mkdir -p /srv/media/{Movies,TV,Inbox}
sudo mkdir -p /mnt/qb/{download,incomplete,ready,ready-stale,invalid}
sudo mkdir -p /mnt/gx/complete/{finish,fail}
sudo mkdir -p /mnt/tg-media

sudo chown -R 10001:10001 /srv/media /mnt/qb /mnt/gx
sudo chmod -R 775 /srv/media /mnt/qb /mnt/gx
```

`/mnt/qb/download`、`/mnt/qb/ready` 和 `/mnt/gx/complete` 必须在**同一个文件系统**上；
handoff 使用 `os.replace()` 做原子移动，跨文件系统会退化成复制，失去单槽位保护。

如果宿主机启用了 SELinux/AppArmor，按发行版文档给这些目录加相应标签；否则容器可能能读不能写。

---

## 4. 获取源码

```bash
cd /opt
git clone https://github.com/DaDaDa12138/tg-explore.git
cd tg-explore
```

如果仓库还是空的，先在本地把源码推上去，或者直接把当前目录复制到 VPS 的
`/opt/tg-explore`。后文的路径都以 `/opt/tg-explore` 为准。

---

## 5. 配置环境变量

### 5.1 全栈 `.env`

```bash
cd /opt/tg-explore/deploy
cp .env.example .env
chmod 600 .env
```

编辑 `deploy/.env`，至少修改：

```ini
TELEGRAM_API_ID=<YOUR_TELEGRAM_API_ID>
TELEGRAM_API_HASH=<YOUR_TELEGRAM_API_HASH>
TG_DOMAIN=tgfile.example.com
JELLYFIN_DOMAIN=jellyfin.example.com
PUBLIC_BASE_URL=https://tgfile.example.com
JELLYFIN_URL=https://jellyfin.example.com
AMANE_TOKEN=<GENERATE_A_LONG_RANDOM_TOKEN>
TZ=Asia/Shanghai
PUID=10001
PGID=10001
```

生成 Amane token：

```bash
openssl rand -hex 32
```

`SECRET_KEY` 可以留空，首次启动会生成 `deploy/data/tg-copy/secret.key`。
**这个文件必须备份**；丢失后所有 Telegram 登录会话都要重新登录。

如果本机不能直连 Telegram，可填 `TELEGRAM_PROXY`（socks5/http/mtproxy），
但更推荐在 Web 界面里配置并测试，数据库中的代理优先。

### 5.2 宿主机 ops 配置

```bash
sudo install -d -m 755 /opt/media-stack /opt/qbittorrent /opt/media-capacity /opt/amane
sudo install -d -m 755 /run/media-capacity
sudo install -m 600 /opt/tg-explore/deploy/ops.env.example /opt/media-stack/ops.env
sudo editor /opt/media-stack/ops.env
```

至少修改：

```ini
QB_PASS=<QB_WEBUI_PASSWORD>
AMANE_TOKEN=<和 deploy/.env 完全相同>
```

并把 `QB_LOG_PATH` 改成实际 qB 日志路径。使用本文 compose 时默认是：

```ini
QB_LOG_PATH=/opt/tg-explore/deploy/data/qbittorrent/qBittorrent/logs/qbittorrent.log
```

`QB_REAPER_DRY_RUN` 先保持 `1`，确认候选合理后再改为 `0`。

---

## 6. 启动容器

先创建数据目录并给需要写数据的容器授权：

```bash
cd /opt/tg-explore/deploy
sudo mkdir -p data/{tg-copy,qbittorrent,amane,openlist,jellyfin/{config,cache},caddy/{data,config}}
sudo chown -R 10001:10001 data/tg-copy data/qbittorrent data/amane data/jellyfin
```

校验 compose：

```bash
docker compose config >/dev/null
docker compose up -d --build
docker compose ps
```

首次构建会安装 Python/前端依赖，耗时取决于网络。等到：

```bash
curl -fsS http://127.0.0.1:8000/healthz
```

返回 `{"ok":true,...}` 后再继续。

如果 80/443 已被其他 Caddy/Nginx 占用，删除或停用本 compose 的 `caddy` 服务，
把 `deploy/Caddyfile` 的两段反向代理合并到你现有的代理配置即可。**不要同时启动两个
占用 80/443 的容器。**

---

## 7. 初始化 qBittorrent

qB WebUI 只监听本机，通过 SSH 隧道访问：

```bash
ssh -N -L 8080:127.0.0.1:8080 user@YOUR_VPS
```

浏览器打开 `http://127.0.0.1:8080`。

1. 首次登录使用 qB 的初始账号。LinuxServer 镜像的临时密码可以看：

   ```bash
   cd /opt/tg-explore/deploy
   timeout 20 docker compose logs qbittorrent | grep -i -E 'temporary|initial'
   ```

   如果日志没有，尝试 qBittorrent 默认的 `admin` / `adminadmin`，登录后立即修改。
2. 设置 → 下载：
   - 默认保存路径：`/downloads`
   - 临时文件路径：关闭（`TempPathEnabled=false`）
   - 不预分配磁盘空间（`Preallocation=false`）
3. 设置 → BitTorrent / 队列：
   - `MaxActiveDownloads=1`
   - `MaxActiveTorrents=50`（必须大于日常队列长度）
   - 队列系统开启
   - `StartPaused=false`
4. 端口转发：把公网 `6881/tcp` 和 `6881/udp` 转发到 VPS；qB 内监听端口保持 6881。
5. 把刚才设置的 WebUI 用户名/密码写进 `/opt/media-stack/ops.env` 的 `QB_USER`/`QB_PASS`。

不要开启“完成后运行外部程序”去调用 handoff；handoff 是常驻服务，自己轮询 qB API。

---

## 8. 初始化 Amane

Amane 也只监听本机：

```bash
ssh -N -L 8100:127.0.0.1:8100 user@YOUR_VPS
```

浏览器打开 `http://127.0.0.1:8100`。首次登录/初始化按 Amane 页面提示完成，然后创建媒体库：

| 设置 | 值 |
| --- | --- |
| 媒体库路径 | `/mnt/qb/ready` |
| 自动化 | `scrape` |
| 自动整理 | 开启 |
| 整理方式 | `move`（不要 copy，否则 ready 会留下重复文件） |
| 最小文件大小 | `52428800`（50 MiB） |
| 视频输出模板 | `/mnt/gx/complete/finish/{year}/{number}/{number}-{title}[-CD{cd?}][-{sub?}].{ext}` |
| 写 NFO / 图片 | 按需开启 |

Amane 容器已经通过 `AMANE_SAFE_DIRS` 获得
`/mnt/qb/download,/mnt/qb/ready,/mnt/gx/complete` 三个目录的访问权限。
它的刮削结果必须落到 `/mnt/gx/complete/finish`；失败文件由 `amane-fail-mover`
移动到 `/mnt/gx/complete/fail`。

如果 Amane 的媒体库 ID 不是 1，把 `/opt/media-stack/ops.env` 的
`AMANE_LIBRARY_ID` 改成实际 ID。可在 Amane API 或数据库里查看。

---

## 9. 初始化 tg-copy 媒体库

### 9.1 登录管理 UI

打开 `https://tgfile.example.com`（Caddy 自动申请证书；DNS 必须先生效）。

1. 创建管理员账号（密码至少 8 位）。
2. 「账号」→「登录 Telegram」：填手机号、验证码，必要时填两步验证密码。
3. 新建一个**私有频道**作为媒体存储频道（也可以使用已有频道）。
4. 「媒体库」→「新建媒体库」：
   - 名称：例如 `Media Nas 2`
   - 根目录：`/srv/media`
   - 选择刚登录的账号和目标频道
   - 校验模式：`sample`
   - 开启 `dav_enabled`
   - 如需通过 OpenList 写入，开启库的 `writable`，并同时设置
     `LIBRARY_WRITE_ENABLED=true`；只读部署保持 `false`

### 9.2 添加自动上传源

在媒体库的「上传 → 自动上传源」中创建两个源：

| 路径 | 目标前缀 | 稳定等待 | 上传后删除 |
| --- | --- | --- | --- |
| `/mnt/gx/complete/finish` | `Movies` | `180` 秒 | 开启 |
| `/mnt/gx/complete/fail` | `Fail` | `180` 秒 | 开启 |

路径必须落在 `deploy/.env` 的 `LIBRARY_WATCH_ROOTS` 里。本文 compose 已设置为
`/mnt/gx/complete:/srv/media`。

**不要**把 `/mnt/qb/download` 加为 watch source。qB 的临时文件、`.parts`、
半截复制和广告占位会直接污染媒体库；完成项必须先经过 handoff → ready → Amane。

可选的 `/srv/media/Inbox` 源用于手动投放文件；它不是主链路必需。

### 9.3 生成 WebDAV token

「媒体库」→「接入」→ 生成**总挂载令牌**。token 只显示一次，复制到安全位置：

```text
WebDAV URL: http://127.0.0.1:8000/dav/
Username:   dav
Password:   <TOKEN>
```

rclone 和 OpenList 都使用这个 token。重新生成后旧 token 立即失效，必须同步更新两边。

---

## 10. 配置 rclone 和 Jellyfin

### 10.1 rclone remote

在宿主机生成 obscured 密码：

```bash
rclone obscure '<TOKEN>'
```

创建 `/root/.config/rclone/rclone.conf`（或当前用户的配置）：

```ini
[tgcopy]
type = webdav
url = http://127.0.0.1:8000/dav/
vendor = other
user = dav
pass = <OBSCURED_TOKEN>
```

验证：

```bash
rclone lsd tgcopy:
```

应能看到 `Media Nas 2` 等媒体库目录。

### 10.2 启动只读挂载

```bash
sudo install -m 644 /opt/tg-explore/deploy/systemd/tgcopy-media.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tgcopy-media
mount | grep tg-media
```

如果没有 `allow_other` 权限，确认 `/etc/fuse.conf` 中有：

```ini
user_allow_other
```

`tgcopy-media` 会在挂载后执行 `docker restart jellyfin`。这是必要的：
rclone FUSE 重启后，Docker 的 bind mount 可能仍指向旧 mount namespace，
Jellyfin 会报 `Transport endpoint is not connected`。

### 10.3 Jellyfin 媒体库

打开 `https://jellyfin.example.com`，完成 Jellyfin 初始化，然后只添加两个库：

| 库名 | 路径 | 类型 |
| --- | --- | --- |
| `Movies` | `/media/Media Nas 2/Movies` | 电影 |
| `TV` | `/media/Media Nas 2/TV` | 电视节目 |

不要添加 `/media/Media Nas 2` 根目录，也不要添加 `Fail` 或 `UploadTest`。
根库会和 Movies/TV 重复扫描，Fail 会把刮削失败文件当成可播放媒体。

Jellyfin 的实时监控对 rclone FUSE 不可靠。建议在
「控制台 → 计划任务 → 扫描媒体库 → 触发器」设置为**每 30 分钟**；
也可以在 tg-copy 上传完成后手动触发一次扫描。

播放测试：

```bash
curl -I -H 'Range: bytes=0-1023' \
  'https://jellyfin.example.com/Videos/<ITEM_ID>/stream?static=true'
```

应返回 `206` 和 `video/mp4`（或对应容器类型）。

---

## 11. 配置 OpenList

OpenList 只监听本机：

```bash
ssh -N -L 5244:127.0.0.1:5244 user@YOUR_VPS
```

浏览器打开 `http://127.0.0.1:5244`。首次启动的临时管理员密码看：

```bash
cd /opt/tg-explore/deploy
timeout 20 docker compose logs openlist | grep -i -A3 'initial'
```

登录后：

1. 「存储」→「添加」→ 驱动选 `WebDAV`。
2. 挂载路径：`/Telegram`
3. WebDAV URL：`http://tg-copy:8000/dav/`
4. 用户名：`dav`
5. 密码：第 9.3 步生成的 token
6. 根目录：`/`
7. 打开「WebDAV 302 重定向」（对应测试环境的 `302_redirect`）

OpenList 不需要 `/mnt/tg-media`，也不要给 OpenList 绑定 rclone mount。
它和 Jellyfin 是两条独立的读取路径：OpenList 走 WebDAV，Jellyfin 走 rclone。
这样 rclone 重启不会把 OpenList 一起拖垮。

---

## 12. 安装宿主机 ops 服务

复制脚本和 systemd 单元：

```bash
sudo install -m 755 /opt/tg-explore/scripts/ops/qb_handoff.py /opt/qbittorrent/
sudo install -m 755 /opt/tg-explore/scripts/ops/stop_finished.py /opt/qbittorrent/
sudo install -m 755 /opt/tg-explore/scripts/ops/qb_dead_reaper.py /opt/qbittorrent/
sudo install -m 755 /opt/tg-explore/scripts/ops/media_capacity_guard.py /opt/media-capacity/
sudo install -m 755 /opt/tg-explore/scripts/ops/amane_fail_mover.py /opt/amane/fail_mover.py
sudo install -m 755 /opt/tg-explore/scripts/ops/docker_client_guard.sh /usr/local/sbin/docker-client-guard
sudo install -m 644 /opt/tg-explore/deploy/systemd/*.service /etc/systemd/system/
sudo install -m 644 /opt/tg-explore/deploy/systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

启用核心服务：

```bash
sudo systemctl enable --now \
  qbittorrent-handoff \
  media-capacity-guard \
  qbittorrent-stop-finished \
  amane-fail-mover \
  tgcopy-media
```

死种清理先保持 dry-run：

```bash
sudo systemctl enable --now qbittorrent-dead-reaper.timer
sudo systemctl start qbittorrent-dead-reaper.service
sudo tail -n 30 /opt/qbittorrent/reaper.log
```

确认日志中的 `would-delete` 候选合理后，把 `/opt/media-stack/ops.env` 的
`QB_REAPER_DRY_RUN` 改成 `0`，再：

```bash
sudo systemctl restart qbittorrent-dead-reaper.timer
```

默认慢速规则：进度低于 50% 的活动任务，如果连续 30 分钟平均速度低于
50 KiB/s，在 15 分钟宽限期后删除。进度 ≥ `QB_REAPER_KEEP_PROGRESS`（0.995）的
任务不因“没有 seeds”被删，但整群无种且 6 小时没有进展时仍会回收
（`near-complete-no-seeds`），否则差最后 350 MiB 的种子会永久占住队列。
磁力链拿不到元数据时 `size=0`、永远停在 `queuedDL`，超过
`QB_REAPER_NO_METADATA_SECONDS`（7200）后按 `no-metadata` 删除；被 guard 或
用户暂停的种子豁免。可用 `QB_REAPER_SLOW_SPEED_BYTES`、`QB_REAPER_SLOW_SECONDS`、
`QB_REAPER_SLOW_GRACE_SECONDS`、`QB_REAPER_SLOW_MAX_PROGRESS`、
`QB_REAPER_KEEP_PROGRESS` 调整。

可选的 Docker 日志流保护：

```bash
sudo systemctl enable --now docker-client-guard.timer
```

> 不要在 qB 还在做种时让 tg-copy 删除源文件，除非你明确不需要继续做种。
> 本文默认 `delete_after_upload=true`，适合“下载 → 上传 → 本地清理”的媒体库；
> 如果要长期做种，关闭 watch source 的删除选项，并自行管理磁盘。

---

## 13. 验收整条链路

### 13.1 容器与服务

```bash
cd /opt/tg-explore/deploy
docker compose ps
curl -fsS http://127.0.0.1:8000/healthz
systemctl --no-pager --type=service --state=running | grep -E 'qbittorrent-handoff|media-capacity-guard|amane-fail-mover|tgcopy-media|qbittorrent-stop-finished'
```

### 13.2 用一个小种子走通

1. 在 qB 添加一个测试种子，确认下载到 `/mnt/qb/download`。
2. `qbittorrent-handoff` 会在完成且稳定后把它移动到 `/mnt/qb/ready`。
3. Amane 扫描 ready，整理到 `/mnt/gx/complete/finish/<year>/<number>/`。
4. tg-copy 在下一轮 watch 中入队上传；成功后删除 finish 里的源文件。
5. 在 tg-copy「媒体库 → 任务」看到 `done`，在失败列表为 0。

检查：

```bash
ls -la /mnt/qb/ready /mnt/gx/complete/finish /mnt/gx/complete/fail
sudo journalctl -u qbittorrent-handoff -n 50 --no-pager
sudo journalctl -u amane-fail-mover -n 30 --no-pager
cd /opt/tg-explore/deploy
timeout 20 docker compose logs --tail=80 tg-copy
```

### 13.3 Jellyfin 播放

```bash
rclone lsd tgcopy:
rclone ls "tgcopy:Media Nas 2/Movies" | head
mount | grep /mnt/tg-media
```

在 Jellyfin 里触发「扫描媒体库」，确认新片出现并能播放。
如果新片不出现，先看 Jellyfin 的扫描任务，再看 rclone mount 是否仍是
`Transport endpoint is not connected`。

---

## 14. 数据、备份与升级

### 14.1 必须备份的内容

```text
/opt/tg-explore/deploy/.env                  # Telegram / 域名 / token
/opt/media-stack/ops.env                     # qB 密码 / Amane token
/opt/tg-explore/deploy/data/tg-copy/         # SQLite、secret.key、缓存
/opt/tg-explore/deploy/data/qbittorrent/     # qB 配置
/opt/tg-explore/deploy/data/amane/            # Amane 配置/数据库
/opt/tg-explore/deploy/data/jellyfin/         # Jellyfin 配置/数据库
/opt/tg-explore/deploy/data/openlist/         # OpenList 配置
/root/.config/rclone/rclone.conf              # rclone remote
```

`deploy/data/tg-copy/secret.key` 丢失会导致所有 Telegram 会话无法解密。
`tgcopy.db` 和 `secret.key` 必须一起备份、一起恢复。

### 14.2 在线备份 tg-copy

管理 UI 的「设置 → 系统与备份 → 下载备份」会通过 SQLite 在线备份 API
生成一致的数据库快照；它不包含 `secret.key`，要另外复制。

### 14.3 升级

镜像使用固定 digest（tg-copy 由本仓库构建）。升级时：

```bash
cd /opt/tg-explore
git pull
cd deploy
docker compose build tg-copy
docker compose up -d
docker compose ps
```

升级 qB/Amane/Jellyfin/OpenList 前先备份对应 data 目录，并**有意地**修改
compose 中的 digest；不要让 watchtower 自动升级媒体组件。

---

## 15. 常见故障

### `ready slot occupied`，qB 完成项不移动

`/mnt/qb/ready` 里有残留文件（常见是 20 MB 假 `.mp4` 广告或图片包）。
handoff 只允许一个 ready 槽位。检查：

```bash
ls -lah /mnt/qb/ready
sudo journalctl -u qbittorrent-handoff -n 80 --no-pager
```

小于 `QB_HANDOFF_READY_MIN_BYTES`（默认 50 MiB，按最大单文件判断）且超过
`QB_HANDOFF_READY_STALE_SECONDS` 的条目会被移到 `/mnt/qb/ready-stale`，不会删除。
如果残留是正常媒体但一直不动，检查 `ffprobe`、磁盘空间和 Amane 是否在运行。

### `moov atom not found` / Jellyfin 无法识别视频

上传前 handoff 会对选中的视频执行 `ffprobe`。失败项移到
`/mnt/qb/invalid`，qB 记录删除但不删除文件：

```bash
ls -lah /mnt/qb/invalid
sudo journalctl -u qbittorrent-handoff -n 80 --no-pager
```

如果确认文件损坏，删除对应目录即可；不要让它进入 Amane 或 Telegram。

### Jellyfin 报 `Transport endpoint is not connected`

rclone FUSE 重启后 Docker bind mount 失效：

```bash
sudo systemctl restart tgcopy-media
# 该 unit 的 ExecStartPost 会执行：
# docker restart jellyfin
```

仍然失败时：

```bash
mount | grep /mnt/tg-media
rclone lsd tgcopy:
cd /opt/tg-explore/deploy && docker restart jellyfin
```

### WebDAV 401 / rclone 列出空目录

- token 是否重新生成过？重新生成后必须更新 rclone 和 OpenList。
- 用户名是否为 `dav`？
- `PUBLIC_BASE_URL` 是否与访问域名一致？
- 用宿主机本地地址测试，排除 Caddy/DNS：

```bash
curl -u 'dav:<TOKEN>' -X PROPFIND \
  -H 'Depth: 1' http://127.0.0.1:8000/dav/ | head
```

### `Response content shorter than Content-Length`

这通常是代理层或客户端超时。优先让 rclone 走
`http://127.0.0.1:8000/dav/`，不要走公网 Caddy；确认 Caddy 没有过短的
`response_header_timeout`/`read_timeout`；检查磁盘和 tg-copy 日志。

### qB 下载完成后一直不 handoff

- qB 状态必须是 `stoppedUP` 或 `pausedUP`，`progress=1`；
- qB 文件必须已离开 `/incomplete`；
- 选中文件实际大小与 qB 记录差不能超过 1 MiB；
- `/mnt/qb/ready` 必须为空；
- 检查 `systemctl status qbittorrent-handoff` 和
  `/opt/qbittorrent/handoff_state.json`。

### Amane 不整理

- 媒体库路径是否为 `/mnt/qb/ready`？
- `AMANE_SAFE_DIRS` 是否包含 ready 和 finish？
- 文件是否大于 `min_file_size=50 MiB`？
- 文件名是否可解析？无法解析的文件可由 `amane-fail-mover` 分流到 fail。
- 检查 `AMANE_TOKEN` 与容器内是否一致。

### 磁盘满

```bash
df -h /
du -sh /mnt/qb/download /mnt/qb/ready /mnt/gx/complete/finish /mnt/gx/complete/fail
cat /run/media-capacity/status.json
```

容量 guard 会在低水位停止 qB 下载队列；handoff 仍允许把已完成项移出。
先让上传把 finish/fail 排空，再恢复下载。`/mnt/qb/ready-stale` 里的广告包
可以直接确认后删除。

---

## 16. 设计说明：为什么这样拆

### 为什么不让 Amane 直接看 qB 下载目录

qB 的临时文件、`.parts`、预分配文件和广告占位会让刮削器读到半截文件；
qB 完成后的移动也不是瞬时的。单槽位 handoff 把“完成”变成一个原子动作，
Amane 永远只看完整目录。

### 为什么先 handoff 再刮削

handoff 负责 qB 状态、大小、稳定窗口、ffprobe 和磁盘余量；
Amane 只负责刮削/重命名。职责分开后，任何一方失败都能从目录状态恢复，
不会让 qB 记录和本地文件同时处于不确定状态。

### 为什么 OpenList 不 bind rclone mount

rclone FUSE 一旦断开，Docker bind mount 会变成 `Transport endpoint is not
connected`，OpenList 也会一起坏。OpenList 直接走 tg-copy 的 WebDAV，
Jellyfin 单独走只读 rclone；两条路径互不影响。

### 为什么只让 Jellyfin 看 Movies/TV

把媒体库根目录和 `Fail` 都加进 Jellyfin 会重复扫描、把失败文件当媒体、
并让“扫描错误”掩盖真正的问题。Jellyfin 只应看到整理成功的库。

### 为什么不建议 watchtower 自动升级

媒体链路的镜像、qB WebAPI、Amane 数据结构和 Jellyfin 数据库都有版本耦合。
自动升级会在半夜换掉一个组件，而 handoff/刮削/扫描没有对应的迁移。
本仓库的 compose 使用固定 digest；升级应当是一次有备份的人工操作。

---

## 17. 进一步文档

- [docs/library.md](docs/library.md)：媒体库、WebDAV、分片、校验、自动上传源的完整设计
- [docs/deploy.md](docs/deploy.md)：tg-copy 单组件的详细环境变量和部署说明
- [docs/architecture.md](docs/architecture.md)：tg-copy 的队列、投递、补偿架构
- [scripts/ops/README.md](scripts/ops/README.md)：容量 guard、handoff、死种清理、fail mover 的参数和排障
- [docs/tg-copy-features.md](docs/tg-copy-features.md)：原 tg-copy 功能清单（从旧 README 保留）

---

## 18. 安全清单

- [ ] `deploy/.env`、`/opt/media-stack/ops.env` 权限 `0600`，不在 Git 中
- [ ] `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` 来自自己的应用，不是公共值
- [ ] qB / Amane / OpenList 只监听 `127.0.0.1`，通过 SSH 隧道访问
- [ ] Caddy 只公开 `tgfile` 和 `jellyfin`
- [ ] qB、Amane、tg-copy、Jellyfin 管理员密码均为强密码
- [ ] `COOKIE_SECURE=true`，Jellyfin/tg-copy 均走 HTTPS
- [ ] `deploy/data/tg-copy/secret.key` 已离线备份
- [ ] WebDAV token 泄露后可立即重新生成，并同步更新 rclone/OpenList
- [ ] 不把 `data/`、`.env`、`*.session`、`secret.key`、`*.db` 提交到 Git

---

## 19. 最小可用检查表

```text
[ ] docker compose ps 全部 running/healthy
[ ] curl http://127.0.0.1:8000/healthz 返回 ok
[ ] qB WebUI 可登录，下载目录 /downloads
[ ] qB 完成一个测试种子，/mnt/qb/ready 出现完整目录
[ ] Amane 把 ready 整理到 finish
[ ] tg-copy 任务 done，finish 源文件被删除
[ ] rclone lsd tgcopy: 能列出媒体库
[ ] Jellyfin 能扫描并播放 Movies 中的视频
[ ] OpenList /Telegram 能浏览同一内容
[ ] 低磁盘时 guard 停止 qB；上传完成后恢复
```

如果以上都通过，这条链路就可以按同一套 compose 在另一台 VPS 复现。
