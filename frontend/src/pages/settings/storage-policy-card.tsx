import { Database } from "lucide-react";
import { fmtAgo, fmtBytes, fmtDate, fmtDuration, fmtPercent } from "../../lib/format";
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
  managed_overhead_over_budget: "项目已知占用超过软预算",
  backup_budget_over_budget: "备份占用超过软预算",
  cache_over_budget: "缓存超过软预算",
  log_config_noncompliant: "容器日志轮转配置不合规",
  backup_sets_below_minimum: "可恢复备份集合不足",
  restore_sets_below_minimum: "可恢复备份集合不足",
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
  app_backup_scan_incomplete: "应用自动备份扫描不完整",
  incomplete_inventory: "部分存储项目未能完整读取",
  ledger_unavailable: "存储账本不可用",
  unknown_usage_present: "存在未分类的项目占用",
  cache_governance_unknown: "缓存治理状态未知",
  cache_governance_stale: "缓存治理状态已过期",
  restore_material_unverified: "存在材料未验证的备份集合",
  restore_rpo_exceeded: "最新可恢复快照超出恢复目标",
  manifest_unreadable: "备份清单不可读",
  deployment_pending: "部署尚未完成",
  deployment_failed: "上次部署失败",
  manifest_status: "备份清单状态异常",
  legacy_no_manifest: "旧格式备份，缺少恢复清单",
  legacy_backups_without_manifest: "旧格式备份缺少清单",
  sqlite_integrity: "数据库完整性检查失败",
  sqlite_quick_check: "数据库快速检查失败",
  sqlite_revision_missing: "数据库迁移版本缺失",
  sqlite_files_empty: "数据库文件记录为空",
  sqlite_invalid: "数据库无法打开或已损坏",
  manifest_revision_mismatch: "清单迁移版本与数据库不一致",
  manifest_files_mismatch: "清单文件数与数据库不一致",
  manifest_parts_mismatch: "清单分片数与数据库不一致",
  manifest_jobs_mismatch: "清单任务数与数据库不一致",
  manifest_schema: "备份清单格式不符",
  manifest_schema_legacy: "旧版清单（仅数据库验证）",
  manifest_name_mismatch: "备份清单文件名不符",
  manifest_sha256_mismatch: "备份校验和与清单不一致",
  manifest_size_mismatch: "备份大小与清单不一致",
  manifest_restore_drill: "恢复演练记录无效",
  restore_set_id_missing: "缺少恢复集合标识",
  secret_copy_missing: "缺少密钥副本",
  secret_copy_untrusted: "密钥副本权限或归属不安全",
  secret_copy_size_mismatch: "密钥副本大小不符",
  secret_copy_sha256_mismatch: "密钥副本校验和不符",
  secret_copy_sha256_missing: "密钥副本缺少校验和",
  secret_format_invalid: "密钥副本格式无效",
  secret_pairing_mismatch: "密钥副本与数据库加密材料不匹配",
  compose_copy_missing: "缺少部署配置副本",
  compose_copy_untrusted: "部署配置副本权限或归属不安全",
  compose_copy_size_mismatch: "部署配置副本大小不符",
  compose_copy_sha256_mismatch: "部署配置副本校验和不符",
  compose_copy_sha256_missing: "部署配置副本缺少校验和",
  compose_not_pinned: "恢复配置未固定镜像",
  compose_image_mismatch: "恢复配置镜像与来源不符",
  compose_binding_sha_mismatch: "恢复配置校验和不符",
  compose_service_missing: "恢复配置缺少服务定义",
  source_deployment_incomplete: "来源部署信息不完整",
  material_verification_failed: "备份材料验证失败",
  image_missing: "来源镜像不在本机",
  image_identity_mismatch: "来源镜像身份标签不符",
  image_availability_unchecked: "镜像可用性未检查",
  target_rollback_unavailable: "回滚镜像不可用",
  target_rollback_identity_mismatch: "回滚镜像身份标签不符",
  target_rollback_unchecked: "回滚镜像未检查",
  minimum_restore_sets: "为保留最低可恢复集合而保护",
  pinned: "已固定保留",
  manual_or_unique_copy: "手动或唯一副本",
  migration_checkpoint: "迁移检查点",
  latest_successful_deployment: "最近一次成功部署",
  rollback_compatible: "回滚兼容版本",
  unique_revision: "唯一迁移版本",
  latest_verified: "最新已验证备份",
  latest_recoverable: "最新可恢复集合",
  not_verified: "尚未验证",
  unknown_identity: "镜像身份未知",
  current_container_unknown: "当前容器未知",
  current_container_mismatch: "当前容器镜像与账本不一致",
  ledger_missing: "部署账本缺失",
  ledger_current_missing: "部署账本记录的当前镜像不存在",
  ledger_current_identity_invalid: "当前镜像身份校验失败",
  ledger_current_version_mismatch: "当前镜像版本与账本不一致",
  ledger_current_revision_mismatch: "当前镜像提交与账本不一致",
  ledger_rollback_missing: "部署账本记录的回滚镜像不存在",
  ledger_rollback_identity_invalid: "回滚镜像身份校验失败",
  restore_set_source: "恢复集合来源镜像",
  restore_set_source_missing: "恢复集合来源镜像缺失",
  unverified_rollback: "回滚镜像尚未验证",
  foreign_tag: "带有非本项目标签",
  container_reference: "被容器引用",
  compose_selected: "编排文件选中",
  untagged_unknown: "无标签镜像",
  maintenance_incomplete: "上次维护未完整完成",
  cache_telemetry_not_ready: "缓存遥测目录未就绪",
  cache_status_publish_failed: "缓存状态发布失败",
};

const MODE_LABELS: Record<string, string> = {
  daily: "每日定时",
  "post-deploy": "部署后",
  manual: "手动",
};

const OUTCOME_LABELS: Record<string, string> = {
  completed: "已完成",
  no_op: "无需操作",
  partial: "部分完成",
  blocked: "已阻断",
  failed: "失败",
};

const CACHE_MODE_LABELS: Record<string, string> = {
  off: "已关闭",
  report_only: "仅报告",
  enforce: "执行治理",
  unknown: "未知",
};

const CACHE_ACTION_LABELS: Record<string, string> = {
  none: "无需处理",
  evict: "待清理",
  report_only: "仅报告",
  protected: "全部受保护",
  off: "已关闭",
  unknown: "未知",
};

const CACHE_BYPASS_LABELS: Record<string, string> = {
  disabled: "功能关闭",
  disk_low: "磁盘不足",
  write_failed: "写入失败",
  oversized: "单块超限",
  inodes_low: "inode 不足",
  budget_exceeded: "超出预算",
  all_pinned: "全部被占用",
  pinned_unknown: "固定占用未知",
  root_unavailable: "缓存目录不可用",
};

const INVENTORY_CLASS_LABELS: Record<string, string> = {
  safe_managed_disposable: "可安全清理（需批准）",
  protected_required: "受保护必需",
  manual_pending: "待人工确认",
  unknown: "未知",
};

const INVENTORY_REASON_LABELS: Record<string, string> = {
  legacy_root_requires_manual_decision: "旧备份目录，需人工确认",
  historical_logs_rotation_pending: "历史日志，轮转待确认",
  protected_restore_material: "受保护的恢复材料",
  verified_set_within_retention: "保留期内的已验证集合",
  verified_db_only_set_outside_retention: "超出保留期的已验证集合",
  legacy_backup_without_manifest: "旧格式备份，缺少清单",
  orphan_sidecar_without_database: "无对应数据库的附属文件",
  unrecognized_file: "未识别的文件",
  no_matching_verified_set: "没有匹配的已验证集合",
  unrecognized_file_in_legacy_root: "旧目录中的未识别文件",
};

const TELEMETRY_REASON_LABELS: Record<string, string> = {
  missing: "目录不存在",
  not_dir: "不是目录",
  not_writable_by_app: "应用用户不可写",
  runtime_missing: "上级 runtime 目录不存在",
  runtime_not_traversable: "应用用户无法进入上级目录",
  data_dir_missing: "数据目录不存在",
};

function reasonLabel(code: string): string {
  return REASON_LABELS[code] ?? code;
}

function stateMeta(state: string): { label: string; tone: Tone } {
  return STATE_META[state] ?? { label: state, tone: "neutral" };
}

function numField(record: Record<string, unknown> | null | undefined, key: string): number | null {
  const value = record?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function bypassText(reasons: Record<string, number> | null | undefined): string {
  if (!reasons) return "";
  const parts = Object.entries(reasons)
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([code, count]) => (CACHE_BYPASS_LABELS[code] ?? code) + " " + count);
  return parts.join("、");
}

function summaryText(policy: StoragePolicy): string {
  const lines = ["存储与保留策略：" + stateMeta(policy.state).label, policy.message];
  lines.push("快照状态：" + policy.state + "；原因：" + (policy.reasons.map(reasonLabel).join("、") || "无"));
  if (policy.partial_reasons.length) lines.push("不完整项：" + policy.partial_reasons.map(reasonLabel).join("、"));
  const s = policy.snapshot;
  if (s) {
    lines.push("快照生成时间：" + fmtDate(s.generated_at));
    if (s.last_run?.action_id) lines.push("上次维护操作ID：" + s.last_run.action_id);
    lines.push("文件系统可用：" + fmtBytes(s.filesystem.free_bytes) + " / " + fmtBytes(s.filesystem.total_bytes));
    const known = s.managed.known_total_bytes ?? s.managed.total_bytes;
    lines.push(
      "项目已知占用：" + fmtBytes(known) + " / 软预算 " + fmtBytes(s.managed.budget_bytes ?? s.thresholds.managed_overhead_soft_bytes)
    );
    if (s.managed.ledger) {
      lines.push(
        "其中应用托管 " + fmtBytes(s.managed.ledger.managed_bytes) +
          "，受保护旧数据 " + fmtBytes(s.managed.ledger.protected_legacy_bytes) +
          "，未知 " + fmtBytes(s.managed.ledger.unknown_bytes) +
          (s.managed.ledger.over_budget ? "（已知超预算，不代表可回收）" : "")
      );
    }
    const comp = s.managed.components as Record<string, unknown> | undefined;
    if (comp) {
      lines.push(
        "已知占用构成：文件 " + fmtBytes(numField(comp, "files_bytes")) +
          " · 镜像估算 " + fmtBytes(numField(comp, "image_estimate_bytes") ?? 0) +
          " · 容器日志 " + fmtBytes(numField(comp, "container_log_bytes") ?? 0) +
          " · 受保护旧数据 " + fmtBytes(numField(comp, "protected_legacy_bytes") ?? 0) +
          " · 未知 " + fmtBytes(numField(comp, "unknown_bytes") ?? 0) +
          "（镜像与容器日志为估算，媒体库未计入）"
      );
    }
    lines.push("镜像：" + (s.managed.images.count ?? "未知") + " / 目标 " + s.managed.images.target);
    lines.push("保留策略：备份保留 " + s.managed.backups.keep + " 组，至少可恢复 " + s.managed.backups.min_restore_sets + " 组");
    lines.push(
      "主机恢复集合：完整可恢复 " + (s.managed.backups.complete_restore_sets ?? "未知") +
        " 组；材料已验证 " + (s.managed.backups.material_verified_sets ?? "未知") +
        " 组；材料未验证 " + (s.managed.backups.material_unverified_sets ?? "未知") +
        " 组；演练已验证 " + (s.managed.backups.restore_drill_verified_sets ?? "未知") + " 组"
    );
    lines.push(
      "数据库已验证 " + (s.managed.backups.db_verified_sets ?? s.managed.backups.verified_sets) +
        " 组；应用自动备份（仅数据库）" + (s.managed.backups.external?.verified_sets ?? "未知") + " 组"
    );
    if (s.managed.backups.latest_recoverable_at) {
      lines.push(
        "最新可恢复：" + fmtDate(s.managed.backups.latest_recoverable_at) +
          (s.managed.backups.latest_recoverable_version ? "（版本 " + s.managed.backups.latest_recoverable_version + "）" : "") +
          (s.managed.backups.rpo_age_seconds != null ? "，距今 " + fmtDuration(s.managed.backups.rpo_age_seconds) : "") +
          (s.managed.backups.rpo_exceeded ? "，已超出恢复目标" : "")
      );
    } else {
      lines.push("最新可恢复：无");
    }
    lines.push(
      "缓存：" + fmtBytes(s.managed.cache.bytes) + " / " + fmtBytes(s.managed.cache.budget_bytes) +
        "；模式 " + (CACHE_MODE_LABELS[s.managed.cache.mode] ?? s.managed.cache.mode) +
        "；动作 " + (CACHE_ACTION_LABELS[s.managed.cache.action] ?? s.managed.cache.action)
    );
    lines.push("日志：" + fmtBytes(s.managed.logs.total_bytes) + "；暂存：" + fmtBytes(s.managed.staging.bytes));
    if (s.pending_confirmation.inventory) {
      const inv = s.pending_confirmation.inventory;
      const cls = Object.entries(inv.summary ?? {})
        .map(([name, item]) => (INVENTORY_CLASS_LABELS[name] ?? name) + " " + item.files + " 个/" + fmtBytes(item.logical_bytes))
        .join("，");
      lines.push("旧数据只读清单：" + (inv.complete ? "完整" : "不完整") + (cls ? "；" + cls : ""));
      if (inv.total_items) {
        lines.push(
          "待人工确认 " + inv.total_items + " 项，估算可回收 " + fmtBytes(inv.pending_reclaim_estimate_bytes) +
            (inv.truncated ? "（列表已截断）" : "") + "；仅只读清单，不自动删除"
        );
      }
    }
    if (s.last_run?.outcome) {
      lines.push(
        "上次维护结果：" + (OUTCOME_LABELS[s.last_run.outcome] ?? s.last_run.outcome) +
          "（" + (MODE_LABELS[s.last_run.source ?? s.last_run.mode] ?? s.last_run.source ?? s.last_run.mode) + "）"
      );
    }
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
  const ledger = managed?.ledger ?? null;
  const backups = managed?.backups;
  const images = managed?.images;
  const cache = managed?.cache;
  const logs = managed?.logs;
  const lastRun = snapshot?.last_run;
  const inventory = snapshot?.pending_confirmation.inventory ?? null;
  const inventoryEntries = Object.entries(inventory?.summary ?? {});
  const knownTotal = managed?.known_total_bytes ?? managed?.total_bytes ?? null;
  const budgetBytes = managed?.budget_bytes ?? thresholds?.managed_overhead_soft_bytes ?? null;
  const components = managed?.components as Record<string, unknown> | undefined;
  const overBudget = ledger ? ledger.over_budget : false;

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
                    <dt className="text-fg-subtle">项目已知占用 / 软预算</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      {knownTotal != null ? fmtBytes(knownTotal) : "未知"} / {budgetBytes != null ? fmtBytes(budgetBytes) : "未知"}
                    </dd>
                    {ledger ? (
                      <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                        应用托管 {fmtBytes(ledger.managed_bytes)} · 受保护旧数据 {fmtBytes(ledger.protected_legacy_bytes)} · 未知 {fmtBytes(ledger.unknown_bytes)}
                      </dd>
                    ) : (
                      <dd className="mt-0.5 break-words text-[10px] text-fg-subtle">账本不可用，已知占用可能不完整</dd>
                    )}
                    {components ? (
                      <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                        构成：文件 {fmtBytes(numField(components, "files_bytes"))} · 镜像估算 {fmtBytes(numField(components, "image_estimate_bytes") ?? 0)} · 容器日志 {fmtBytes(numField(components, "container_log_bytes") ?? 0)}（媒体库未计入）
                      </dd>
                    ) : null}
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      镜像 {fmtBytes(images.unique_bytes)} · 备份 {fmtBytes(backups.managed_bytes)} · 缓存 {fmtBytes(cache.bytes)} · 日志 {fmtBytes(logs.total_bytes)}
                    </dd>
                    {overBudget ? (
                      <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-warn">
                        已知占用超过软预算（含受保护旧数据），不等于可回收；请按下方只读清单逐项人工确认旧备份与历史日志。
                      </dd>
                    ) : null}
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">持久数据</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      数据库 {fmtBytes(persistent.total_bytes)}
                      {persistent.secret_key_present ? " · 密钥文件就绪" : " · 未找到密钥文件"}
                    </dd>
                    <dd className="mt-0.5 break-words text-[10px] text-fg-subtle">
                      {persistent.media_measured ? "含媒体库" : "媒体库未计入（业务数据单独统计）"} · WAL {fmtBytes(persistent.wal_bytes)} · SHM {fmtBytes(persistent.shm_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">镜像</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      {images.available ? (images.count ?? "未知") + " 个 / 目标 " + images.target + " 个" : "状态不可用"}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      受保护 {images.protected_count ?? "未知"} · 身份未知 {images.unknown_identity_count} · 独占 {fmtBytes(images.unique_bytes)} · 虚拟 {fmtBytes(images.virtual_bytes)}
                    </dd>
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">恢复能力</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      主机恢复集合 {backups.complete_restore_sets ?? "未知"} / 至少 {backups.min_restore_sets} 组
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      材料已验证 {backups.material_verified_sets ?? "未知"} 组 · 材料未验证 {backups.material_unverified_sets ?? "未知"} 组 · 演练已验证 {backups.restore_drill_verified_sets ?? "未知"} 组
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      保留策略 {backups.keep} 组 · 数据库已验证 {backups.db_verified_sets ?? backups.verified_sets} 组
                    </dd>
                    {backups.external ? (
                      <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                        应用自动备份（仅数据库）{backups.external.verified_sets} 组已验证 · {fmtBytes(backups.external.total_bytes)}（旧格式 {backups.external.legacy_sets} 组）
                      </dd>
                    ) : null}
                    <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-fg-subtle">
                      {backups.latest_recoverable_at
                        ? "最新可恢复 " + fmtAgo(backups.latest_recoverable_at) + "（" + fmtDate(backups.latest_recoverable_at) + "）" +
                          (backups.latest_recoverable_version ? " · 版本 " + backups.latest_recoverable_version : "") +
                          (backups.rpo_age_seconds != null ? " · 距今 " + fmtDuration(backups.rpo_age_seconds) : "")
                        : "尚无材料验证的可恢复集合"}
                      {backups.rpo_exceeded ? " · 已超出恢复目标" : ""}
                    </dd>
                    {(backups.protected_count ?? 0) > 0 ? (
                      <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-fg-subtle">
                        受保护 {backups.protected_count} 组：{(backups.protected ?? []).slice(0, 3).map((b) => b.reasons.map(reasonLabel).join("、") || "受保护").filter((v, i, arr) => arr.indexOf(v) === i).join("；")}
                      </dd>
                    ) : null}
                    {snapshot.pending_confirmation.legacy_backup_sets > 0 ? (
                      <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-warn">
                        旧格式备份 {snapshot.pending_confirmation.legacy_backup_sets} 份（{fmtBytes(snapshot.pending_confirmation.legacy_backup_bytes)}）待人工确认，不自动删除
                      </dd>
                    ) : null}
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">缓存治理</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      缓存 {fmtBytes(cache.bytes)} / {fmtBytes(cache.budget_bytes)}
                      {cache.managed_by_app ? "（应用托管）" : ""}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      模式 {CACHE_MODE_LABELS[cache.mode] ?? cache.mode} · 动作 {CACHE_ACTION_LABELS[cache.action] ?? cache.action}
                      {cache.governance_available
                        ? " · 高水位 " + (cache.high_watermark_bytes != null ? fmtBytes(cache.high_watermark_bytes) : "未知") +
                          " · 低水位 " + (cache.low_watermark_bytes != null ? fmtBytes(cache.low_watermark_bytes) : "未知")
                        : " · 治理状态未知"}
                    </dd>
                    {cache.governance_available ? (
                      <>
                        <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                          活跃租约 {cache.active_leases ?? "未知"} · 固定 {fmtBytes(cache.pinned_bytes)} · 旁路 {cache.bypasses ?? "未知"} 次
                          {cache.expired_chunks != null ? " · 过期块 " + cache.expired_chunks : ""}
                        </dd>
                        {cache.skip_reason ? (
                          <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-warn">
                            跳过写入：{CACHE_BYPASS_LABELS[cache.skip_reason] ?? cache.skip_reason}
                            {cache.last_action_bytes != null ? " · 上次动作字节 " + fmtBytes(cache.last_action_bytes) : ""}
                          </dd>
                        ) : null}
                        {cache.bypass_reasons && Object.keys(cache.bypass_reasons).length ? (
                          <dd className="mt-0.5 break-words text-[10px] leading-relaxed text-fg-subtle">
                            旁路原因：{bypassText(cache.bypass_reasons)}
                          </dd>
                        ) : null}
                        {cache.telemetry ? (
                          <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                            遥测目录 {cache.telemetry.ready ? "就绪" : "未就绪（" + (TELEMETRY_REASON_LABELS[cache.telemetry.reason] ?? (cache.telemetry.reason || "未知")) + "）"} · 状态来源{" "}
                            {cache.status_source === "telemetry" ? "遥测目录" : cache.status_source === "legacy" ? "旧位置（兼容读取）" : "无"}
                            {cache.status_publish
                              ? " · 发布代次 " + cache.status_publish.generation + (cache.status_publish.ok ? "" : " · 发布失败 " + (cache.status_publish.last_error_code ?? "未知"))
                              : ""}
                          </dd>
                        ) : null}
                      </>
                    ) : null}
                  </div>

                  <div className="min-w-0">
                    <dt className="text-fg-subtle">日志 / 暂存</dt>
                    <dd className="mt-0.5 break-words text-fg">
                      日志 {fmtBytes(logs.total_bytes)} · {logs.driver || "未知驱动"} {logs.max_size || "—"} × {logs.max_file ?? "—"} · {logs.compliant === null || logs.compliant === undefined ? "轮转状态未知" : logs.compliant ? "轮转合规" : "轮转不合规"}
                    </dd>
                    <dd className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      暂存 {fmtBytes(managed.staging.bytes)}（{managed.staging.files} 个文件，可清理 {fmtBytes(managed.staging.removable_bytes)}） · 审计 {fmtBytes(managed.audit.bytes)}
                    </dd>
                  </div>
                </dl>

                {inventory ? (
                  <div className="min-w-0 rounded-lg border border-line bg-surface-2 px-2.5 py-2 text-[11px] leading-relaxed text-fg-muted">
                    <p className="break-words">
                      旧数据只读清单（{inventory.complete ? "完整" : "不完整"}）：
                      {inventoryEntries.length
                        ? inventoryEntries.map(([name, item]) => (INVENTORY_CLASS_LABELS[name] ?? name) + " " + item.files + " 个 / " + fmtBytes(item.logical_bytes)).join("；")
                        : "无项目"}
                    </p>
                    {inventory.items && inventory.items.length ? (
                      <ul className="mt-1 space-y-0.5 font-mono text-[10px] text-fg-subtle">
                        {inventory.items.slice(0, 5).map((item) => (
                          <li key={item.id} className="break-all">
                            {item.relative_path || item.id} · {fmtBytes(item.logical_bytes)} · {item.age_days} 天 · {INVENTORY_REASON_LABELS[item.reason] ?? (item.reason || "未分类")}
                            {item.reclaim_estimate_bytes ? " · 估算可回收 " + fmtBytes(item.reclaim_estimate_bytes) : ""}
                          </li>
                        ))}
                        {inventory.total_items > 5 ? <li>… 其余 {inventory.total_items - 5} 项见快照</li> : null}
                      </ul>
                    ) : null}
                    {inventory.total_items ? (
                      <p className="mt-0.5 break-words text-[10px] text-fg-subtle">
                        待人工确认 {inventory.total_items} 项{inventory.truncated ? "（快照仅保留前 40 项）" : ""} · 估算可回收 {fmtBytes(inventory.pending_reclaim_estimate_bytes)} · 仅只读清单，不自动删除
                      </p>
                    ) : null}
                    <p className="mt-0.5 break-words text-[10px] text-fg-subtle">
                      仅汇总，不提供删除入口；逐项确认后由运维按批准清单处理
                    </p>
                  </div>
                ) : null}

                <div className="min-w-0 rounded-lg border border-line bg-surface-2 px-2.5 py-2 text-[11px] leading-relaxed text-fg-muted">
                  <p className="break-words">
                    上次维护：
                    {lastRun
                      ? fmtAgo(lastRun.at) + "（" + fmtDate(lastRun.at) + "） · " + (MODE_LABELS[lastRun.source ?? lastRun.mode] ?? lastRun.source ?? lastRun.mode) + (lastRun.applied ? " · 已执行" : " · 仅计划") + " · " + (lastRun.outcome ? (OUTCOME_LABELS[lastRun.outcome] ?? lastRun.outcome) : "结果未知") + " · 回收（文件实际+镜像估算） " + fmtBytes(lastRun.reclaimed_bytes)
                      : "尚无维护记录"}
                  </p>
                  {lastRun ? (
                    <p className="mt-0.5 break-words font-mono text-[10px] text-fg-subtle">
                      操作ID {lastRun.action_id ?? "无"} · 移除镜像 {lastRun.removed_images} · 移除备份 {lastRun.removed_backup_sets} · 新建备份 {lastRun.created_backup_sets} · 清理临时文件 {lastRun.removed_temp_files}
                      {lastRun.reclaimed_file_bytes != null ? " · 实际文件 " + fmtBytes(lastRun.reclaimed_file_bytes) : ""}
                      {lastRun.reclaimed_image_bytes_estimate != null ? " · 镜像估算 " + fmtBytes(lastRun.reclaimed_image_bytes_estimate) : ""}
                      {lastRun.fs_free_delta_bytes != null ? " · 文件系统净变 " + fmtBytes(lastRun.fs_free_delta_bytes) : ""}
                      {lastRun.error_count ? " · 错误 " + lastRun.error_count : ""}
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
