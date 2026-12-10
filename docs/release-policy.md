# 版本与发布门槛

本项目区分四件事：开发分支提交、公开预发布、正式 Release、生产部署。前者不会自动推导出后者。

## 版本规则

- 尚无正式版本时，首个候选为 `v0.1.0-rc.N`，稳定版为 `v0.1.0`。
- Tag 使用 `vMAJOR.MINOR.PATCH[-rc.N]`，指向已审查的提交；一个 Tag 只对应一个 SHA，不改标。
- 镜像标签带 commit 短 SHA 与工作树摘要；OCI 标签写入 `revision`、`version`、`created`、`io.tgcopy.source-dirty`。
- 公开 Release Notes 与私有审计报告分离；`reports/`、`snapshots/`、日志、数据库、环境文件不进入构建上下文或 Release 资产。

## 分级门槛

| 级别 | 最低条件 | 不满足时 |
| --- | --- | --- |
| A 开发提交/推送 | 源码审查、敏感信息扫描、相关测试通过 | 保留在开发分支并记录缺陷 |
| B 合并 main | A + 全量 CI + 无阻断性缺陷 + 合并不触发未授权部署 | 保留分支/PR，说明原因 |
| C 预发布 | B + 干净提交构建 + 数据安全 P0 有 fail-closed 或闭环 + 迁移/核心读写验证 + 明确已知限制 | 只推分支，不发 Release |
| D 正式 Release | C + 真实 socket/断连、版本化覆盖或已验证限制、staging/挂载兼容、0005→head 升级与恢复演练、升级/回滚文档 | 停在预发布 |
| E 生产部署 | D + 用户明确授权 + 备份/回滚/canary 方案 + 生产等价配置验证 | 不写生产，报告 NO-GO |

## 数据安全不变量

1. 旧版本在替换成功前保持可读；禁止先删后切。
2. 删除先写持久意图，远端副作用失败时保留索引与重试依据。
3. 未证明完成的源文件不自动删除；未知状态不报告成功。
4. manifest 未发布时任务不得显示 `done`，源文件保留。
5. 迁移只前向新增 revision；旧镜像不认识新 revision 时禁止盲目启动，回滚代码不等于降级数据库。

## 资源与清理

- 重任务串行；本地 CPU/内存/磁盘预算见 `AGENTS.md`。
- 临时容器、镜像、scratch 目录在结束前清理并核查；不清理其他项目或回滚产物。
- 生产变更前备份 DB/配置/旧镜像 ID，迁移先在副本完成升级与降级演练。
- 数据库备份必须使用 `scripts/ops/backup_sqlite.py`（SQLite online backup API）；直接 `cp tgcopy.db` 可能漏掉 `-wal`，副本会退到旧 revision。备份后核对 `integrity_check`、`alembic_version`、文件/分片/任务计数和 SHA-256；写入使用同目录临时文件 + fsync + 原子替换。
- 生产应用更新必须走 `scripts/ops/deploy_app.py --compose ... --db ... --backup-dir ... --image ... --yes`。脚本持有 `.deploy.lock`，校验 compose 选中的镜像、拒绝 queued/running 任务、先做在线备份并校验，失败即退出，绝不执行 `docker compose up`；启动后等待容器 healthy，失败即报错且不自动覆盖当前数据库。

## 回滚与旧备份

- 部署前备份的是**当时**的数据库和配置；旧备份不是永久回滚点。rc.3 已写入新业务数据后，恢复 0008 备份会丢掉这些数据，禁止直接恢复。
- 代码回滚优先：把镜像切回上一版，数据库保持当前 revision。只有迁移包含破坏性变更时才需要降级数据库，且先在副本演练。
- 回滚到不认识 `include_mode=video` 的旧镜像前，先禁用使用该模式的监听源；旧代码会把 `video` 当成 `media`，重新把侧车纳入索引。
- 0010 起 `library_parts` 带 `channel_id`。旧镜像启动时如果看到未知 revision `0010`，不得直接运行；正常回滚要恢复部署前 0009 备份并接受之后写入丢失，或做前向修复。不要手工把 revision 改成 0009 后长期运行旧镜像，那会让新写入的 part 缺少 peer 身份并阻塞后续删除。
- 数据库降级只在“部署后没有新业务写入”且明确确认时执行；已有新写入时只做前向修复，不用旧备份覆盖。
- 任何回滚都不得恢复 `LIBRARY_SOURCE_DELETE_REQUIRES_COMPLETION=false` 或旧的 `settle` 放行配置；完成声明闸门必须保持开启。
- 回滚记录写入 `backups/`：部署时间、镜像 ID、数据库 revision、备份文件、执行人、验证结果。

## 发布检查清单

- `make ci` 退出码 0，后端/前端/构建均通过；本地只在资源门允许且显式 `TGCOPY_LOCAL_HEAVY=1` 时运行，默认由 GitHub CI 执行同一 tree。
- pre-push 必须执行 secret scan 和 whitespace 检查；直接 push main 需要 `TGCOPY_CI_VERIFIED=1`。
- `git status` 干净；构建来自已提交 SHA。
- 敏感信息扫描覆盖 diff、未跟踪源码与 Release 资产。
- 迁移在代表性旧库上演练，备份恢复后 `integrity_check`/`foreign_key_check` 通过。
- Release Notes 写明 breaking changes、DB revision、升级/回滚、已知限制与验证范围。
- 生产部署单独授权；公开 Release 不触发生产自动部署。
