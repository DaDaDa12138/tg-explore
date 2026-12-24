import { Database } from "lucide-react";
import { fmtAgo, fmtBytes, fmtDate, fmtPercent } from "../../lib/format";
import { Badge, type Tone } from "../../components/ui/badge";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { CopyButton } from "../../components/ui/copy-button";
import { Skeleton } from "../../components/ui/feedback";
import type { StoragePolicy } from "../../types";

const STATE_META: Record<string, { label: string; tone: Tone }> = {
  normal: { label: "正常", tone: "success" },
  warn: { label: "需关注", tone: "warn" },
  blocked: { label: "已阻断", tone: "danger" },
  stale: { label: "快照过期", tone: "warn" },
  no_report: { label: "尚无报告", tone: "neutral" },
  permission: { label: "无权限", tone: "warn" },
  invalid: { label: "快照无效", tone: "danger" },
};

const REASON_LABELS: Record<string, string> = {
  host_free_below_hard: "主机可用空间低于硬门限",
  host_free_below_warn: "主机可用空间低于预警线",
  managed_overhead_over_budget: "项目可回收占用超过软预算",
  backup_budget_over_budget: "备份占用超过软预算",
  cache_over_budget: "缓存超过软预算",
  log_config_noncompliant: "容器日志轮转配置不合规",
  backup_sets_below_minimum: "可恢复备份集合不足",
  images_over_target: "镜像数量超过保留目标",
  secret_key_mode_weak: "密钥文件权限过宽",
  secret_key_missing: "未找到密钥文件",
  backup_create_failed: "新备份创建失败",
  database_missing: "数据库文件缺失",
  docker_unavailable: "Docker 状态不可用",
  cache_invalid: "缓存占用无法确认",
  container_log_unknown: "容器日志占用未知",
  backup_scan_incomplete: "备份扫描不完整",
  staging_scan_incomplete: "暂存扫描不完整",
  app_logs_incomplete: "应用日志扫描不完整",
};

const MODE_LABELS: Record<string, string> = {
  daily: "每日定时",
  "post-deploy": "部署后",
  manual: "手动",
};

function reasonLabel(code: string): string {
  return REASON_LABELS[code] ?? code;
}

function stateMeta(state: string): { label: string; tone: Tone } {
  return STATE_META[state] ?? { label: state, tone: "neutral" };
}

function summaryText(policy: StoragePolicy): string {
  const lines = ["存储与保留策略：" + stateMeta(policy.state).label, policy.message];
  lines.push("快照状态：" + policy.state + "；原因：" + (policy.reasons.map(reasonLabel).join("、") || "无"));
  if (policy.partial_reasons.length) lines.push("不完整项：" + policy.partial_reasons.map(reasonLabel).join("、"));
  const s = policy.snapshot;
  if (s) {
    lines.push("生成时间：" + fmtDate(s.generated_at));
    lines.push("文件系统可用：" + fmtBytes(s.filesystem.free_bytes) + " / " + fmtBytes(s.filesystem.total_bytes));
    lines.push("项目可回收占用：" + fmtBytes(s.managed.total_bytes));
    lines.push("镜像：" + (s.managed.images.count ?? "未知") + " / 目标 " + s.managed.images.target);
    lines.push("备份集合：已验证 " + s.managed.backups.verified_sets + "，保留 " + s.managed.backups.keep + "，至少 " + s.managed.backups.min_restore_sets);
    lines.push("缓存：" + fmtBytes(s.managed.cache.bytes));
    lines.push("日志：" + fmtBytes(s.managed.logs.total_bytes));
  }
  return lines.join("\n");
}

export function StoragePolicyCard({ policy, loading }: { policy?: StoragePolicy; loading?: boolean }) {
  const snapshot = policy?.snapshot ?? null;
  const meta = policy ? stateMeta(policy.state) : null;
  const reasons = policy?.reasons ?? [];
  const partial = policy?.partial_reasons ?? [];
  const thresholds = snapshot?.thresholds;
  const fs = snapshot?.filesystem;
  const managed = snapshot?.managed;
  const persistent = snapshot?.persistent;
  const backups = managed?.backups;
  const images = managed?.images;
  const cache = managed?.cache;
  const logs = managed?.logs;
  const lastRun = snapshot?.last_run;

  return (
    <Card className="min-w-0" data-testid="storage-policy-card">
      <CardHeader
        icon={Database}
        title="存储与保留策略"
        description="主机维护组件生成的只读快照，不提供删除入口"
        actions={
          policy ? (
            <div className="flex min-w-0 flex-wrap items-center justify-end gap-2">
              <Badge tone={meta?.tone} dot>
                {meta?.label}
              </Badge>
              <CopyButton value={summaryText(policy)} label="复制摘要" />
            </div>
          ) : null
        }
      />
      <CardBody className="min-w-0 space-y-3">
        {loading && !policy ? (
          <Skeleton className="h-24 w-full" />
        ) : !policy ? (
          <p className="text-xs text-fg-muted">存储策略状态暂不可用。</p>
        ) : (
          <>
            <p className="break-words text-xs leading-relaxed text-fg-muted">{policy.message}</p>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-fg-subtle">
              <span>快照：{policy.generated_at ? fmtAgo(policy.generated_at) + "（" + fmtDate(policy.generated_at) + "）" : "无"}</span>
              <span>有效期 {Math.round(policy.stale_after_seconds / 3600)} 小时</span>
            </div>

            {policy.state === "stale" || policy.state === "invalid" ? (
              <p className="break-words rounded-lg border border-warn/30 bg-warn/10 px-2.5 py-2 text-xs leading-relaxed text-warn">
                {policy.state === "stale"
                  ? "快照已过期或时钟不一致，以下数值来自最后一次主机报告，仅供参考。"
                  : "快照内容不符合约定，主机组件需要重新生成状态文件。"}
              </p>
            ) : null}
            {reasons.length ? (
              <p className="break-words rounded-lg border border-warn/30 bg-warn/10 px-2.5 py-2 text-xs leading-relaxed text-warn">
                需处理：{reasons.map(reasonLabel).join("；")}
              </p>
            ) : null}
            {policy.state === "blocked" && reasons.length === 0 ? (
              <p className="break-words rounded-lg border border-danger/30 bg-danger/10 px-2.5 py-2 text-xs leading-relaxed text-danger">
                存储门禁已阻断后续维护或部署，请先释放空间。
              </p>
            ) : null}
            {partial.length ? (
              <p className="break-words text-[11px] leading-relaxed text-fg-muted">
                以下项目未能完整读取：{partial.map(reasonLabel).join("；")}
              </p>
            ) : null}

            {snapshot && managed && persistent && thresholds && fs && images && backups && cache && logs ? (
              <>
                <dl className="grid grid-cols-1 gap-x-4 gap-y-2.5 text-xs sm:grid-cols-2 xl:grid-cols-3">
                  <div className="min-w-0">
                    <dt className="text-fg-subtle">文件系统可用</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      {fmtBytes(fs.free_bytes)} / {fmtBytes(fs.total_bytes)}（{fmtPercent(fs.free_percent, 1)}）
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      预警 {fmtBytes(thresholds.host_free_warn_bytes)} · 阻断 {fmtBytes(thresholds.host_free_hard_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">项目可回收占用 / 软预算</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      {fmtBytes(managed.total_bytes)} / {fmtBytes(thresholds.managed_overhead_soft_bytes)}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      镜像 {fmtBytes(images.unique_bytes)} · 备份 {fmtBytes(backups.managed_bytes)} · 缓存 {fmtBytes(cache.bytes)} · 日志 {fmtBytes(logs.total_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">持久数据</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      数据库 {fmtBytes(persistent.total_bytes)}
                      {persistent.secret_key_present ? " · 密钥文件就绪" : " · 未找到密钥文件"}
                    </dd>
                    <dd className="mt-0.5 break-words text-[10px] text-fg-subtle">
                      {persistent.media_measured ? "含媒体库" : "媒体库未计入"} · WAL {fmtBytes(persistent.wal_bytes)} · SHM {fmtBytes(persistent.shm_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">镜像</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      {images.available ? (images.count ?? "未知") + " 个 / 目标 " + images.target + " 个" : "状态不可用"}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      受保护 {images.protected_count} · 身份未知 {images.unknown_identity_count} · 独占 {fmtBytes(images.unique_bytes)} · 虚拟 {fmtBytes(images.virtual_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">备份集合</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      已验证 {backups.verified_sets} 组 / 保留 {backups.keep} 组 · 至少 {backups.min_restore_sets} 组可恢复
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      托管 {fmtBytes(backups.managed_bytes)} / 软预算 {fmtBytes(backups.budget_bytes)} · 待处理 {backups.pending_sets} · 失败 {backups.failed_sets} · 损坏 {backups.invalid_sets}
                    </dd>
                    {snapshot.pending_confirmation.legacy_backup_sets > 0 ? (
                      <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-warn">
                        旧格式备份 {snapshot.pending_confirmation.legacy_backup_sets} 份（{fmtBytes(snapshot.pending_confirmation.legacy_backup_bytes)}）待人工确认，不自动删除
                      </dd>
                    ) : null}
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">缓存 / 日志</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      缓存 {fmtBytes(cache.bytes)} / {fmtBytes(cache.budget_bytes)}
                      {cache.managed_by_app ? "（应用托管）" : ""}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      日志 {fmtBytes(logs.total_bytes)} · {logs.driver || "未知驱动"} {logs.max_size || "—"} × {logs.max_file ?? "—"} · {logs.compliant ? "轮转合规" : "轮转不合规"}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      暂存 {fmtBytes(managed.staging.bytes)}（{managed.staging.files} 个文件） · 审计 {fmtBytes(managed.audit.bytes)}
                    </dd>
                  </div>
                </dl>

                <div className="min-w-0 rounded-lg border border-line bg-surface-2 px-2.5 py-2 text-[11px] leading-relaxed text-fg-muted">
                  <p className="break-words">
                    上次维护：
                    {lastRun
                      ? fmtAgo(lastRun.at) + "（" + fmtDate(lastRun.at) + "） · " + (MODE_LABELS[lastRun.mode] ?? lastRun.mode) + (lastRun.applied ? " · 已执行" : " · 仅计划") + " · 回收 " + fmtBytes(lastRun.reclaimed_bytes)
                      : "尚无维护记录"}
                  </p>
                  {lastRun ? (
                    <p className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      移除镜像 {lastRun.removed_images} · 移除备份 {lastRun.removed_backup_sets} · 新建备份 {lastRun.created_backup_sets} · 清理临时文件 {lastRun.removed_temp_files}
                    </p>
                  ) : null}
                </div>
              </>
            ) : null}
          </>
        )}
      </CardBody>
    </Card>
  );
}
