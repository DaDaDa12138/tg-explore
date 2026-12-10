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

## 发布检查清单

- `make ci` 退出码 0，后端/前端/构建均通过。
- `git status` 干净；构建来自已提交 SHA。
- 敏感信息扫描覆盖 diff、未跟踪源码与 Release 资产。
- 迁移在代表性旧库上演练，备份恢复后 `integrity_check`/`foreign_key_check` 通过。
- Release Notes 写明 breaking changes、DB revision、升级/回滚、已知限制与验证范围。
- 生产部署单独授权；公开 Release 不触发生产自动部署。
