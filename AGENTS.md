# 开发与发布规则

先读本文件再动工。规则服务于数据安全、可回滚和本地资源可控，不用于扩大变更范围。

## 资源预算

- 同一时间只跑一个重任务（全量 CI、集成测试、镜像构建）；不并行叠加，重任务 20 分钟未完成即停止并记录。
- CPU 目标不超过 `min(2, max(1, 可用逻辑核/2))`；单任务内存上限 1.5 GiB。
- 至少保留 1 GiB 可用内存；低于该值不启动新重任务，已启动的立即停止。第六轮 835 MiB 可用内存属于超限，不得复现。
- 每个挂载点保留 `max(5 GiB, 15%)` 空闲；项目新增临时文件默认不超过 2 GiB，构建缓存项目增量不超过 1 GiB。
- 同时最多 2 个项目测试容器，结束为 0；候选镜像只保留当前版和一个回滚版。
- 生产 VPS 不承担本地重型构建、全量测试或镜像构建。
- 只使用一个主工作区；需要隔离时最多一个临时 worktree，用完删除；不重复 clone 或复制 `.venv`/`node_modules`。
- 临时脚本和数据库放在单一 scratch 根，退出前删除；可复用测试写入现有测试文件，不堆积一次性脚本。
- 不清理其他项目、用户数据、有效备份和回滚产物；不修改共享 builder 的全局策略。

## 测试复用

- 优先复用现有 fixture、测试文件和 Makefile 目标；先跑定向测试，再跑一次全量 CI。
- 不为报告重复跑同一套测试；记录退出码、耗时和失败原因。
- 生产验证使用真实只读请求；故障注入只在本机临时库/临时容器进行。

## 清理

- 每个临时容器、镜像、目录在创建时写明用途和清理命令；结束前核查为 0。
- 快照只保留必要的私有副本，Git 已纳管后不重复打包整库。
- 日志轮转和磁盘清理只改本项目服务，不动全局 Docker 配置。

## 分级发布

遵循 `docs/release-policy.md`：A 提交 → B 合并 main（全量 CI）→ C 预发布（干净构建、迁移/读写验证、P0 fail-closed）→ D 正式 Release（真实 socket、升级/回滚演练）→ E 生产部署（明确授权、备份、回滚方案）。

- 不把本地 CI 通过当作生产验证；不以降低验收标准换取 FIXED/RELEASED 状态。
- 生产变更前备份数据库与配置，记录旧镜像 ID；迁移先在副本演练升级与降级。
- 生产应用更新必须走 `scripts/ops/deploy_app.py`：先做 SQLite online backup 并校验，备份失败或完整性不为 `ok` 时不得执行 `docker compose up`。
- Amane 侧车不能用 `atomic` 推断完成；finish/Unraid 输出必须由 ORGANIZE DONE 事件写 bundle 声明后，才允许 `marker/all` 摄入。
- 部署后必须用真实日志和真实读写验证；无业务样本时标记 `DEPLOYED_SMOKE_PASS`，不宣称业务已验证。
- 私有报告、快照、生产日志、数据库和环境文件不进入公开仓库或 Release 资产。

## 每轮主动生产审计

- 每轮开发必须先连生产，检查本项目及依赖服务：tg-copy、Telegram 会话/队列、WebDAV/rclone、qBittorrent、Amane、Unraid mover、Jellyfin、OpenList、RSS、SQLite、systemd 和主机资源。
- 不只搜 ERROR/Traceback：同时看任务状态、队列年龄、索引/分片一致性、manifest、实际交付、磁盘/内存变化和静默失败。
- 所有发现统一登记在当轮报告的“生产主动审计发现清单”，按已确认/疑似、严重度、证据、根因、状态、后续建议记录；不在当轮修复的也必须保留。
- 生产操作保持只读审计；确需修复时先备份/记录旧版本，禁止破坏性测试、无差别清理和未经授权的新测试频道。
- 报告 Top 5 只是摘要，不能替代完整清单。

## 本地资源准入（iteration-013 起）

`scripts/dev/resource_gate.py` 是所有显著本地任务的统一入口。`make lint`、`make test-api`、`make test-web`、`make build` 和 `make ci` 都会先检查：

- `MemAvailable` 必须高于 `max(1024 MiB, 20% 总内存)` 再加该任务的估算峰值；低于保留线只允许 Git、编辑、轻量诊断和远端 CI。
- 项目 scratch（默认 `.tmp/pytest`）必须是项目内真实目录、非 symlink，且容量/inode 足够；pytest 使用 `--basetemp`，不再使用共享 `/tmp/pytest-of-root`。
- `/tmp`、项目/根文件系统分别记录；`/tmp` 小于 256 MiB 时只告警，不能把测试放回 `/tmp`。
- 默认不跑本地全量。pre-push 只做 secret scan、`git diff --check` 和资源判定，然后打印 `REMOTE_CI_REQUIRED`；需要本地全量时显式设 `TGCOPY_LOCAL_HEAVY=1`，且仍要通过资源门。
- 直接 push `main` 被 `.githooks/pre-push` 拒绝，除非审核了该 tree 的 GitHub CI 并显式设 `TGCOPY_CI_VERIFIED=1`。不得用 `--no-verify` 绕过；资源不足时推开发分支并等远端 CI。
- 不清理共享 pytest 根或其他项目产物；`.tmp/` 是本项目专属 scratch，结束前清理。
