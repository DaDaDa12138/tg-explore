import type { ReactNode } from "react";
import { ShieldAlert } from "lucide-react";
import { TwoFactorCard } from "../components/security-card";
import { useBackups, useSettings, useStoragePolicy, useSystemInfo } from "../data/queries";
import { Card, CardBody } from "../components/ui/card";
import { PageHeader } from "../components/ui/page-header";
import { AppearanceCard } from "./settings/appearance-card";
import { BackupCard } from "./settings/backup-card";
import { CredentialsCard } from "./settings/credentials-card";
import { ProxyCard } from "./settings/proxy-card";
import { StoragePolicyCard } from "./settings/storage-policy-card";
import { SystemCard } from "./settings/system-card";
import { TransferCard } from "./settings/transfer-card";

const SECTIONS = [
  { id: "settings-common", label: "常用" },
  { id: "settings-security", label: "账号与安全" },
  { id: "settings-transfer", label: "传输" },
  { id: "settings-system", label: "系统维护" },
];

function SettingsSection({
  id,
  title,
  description,
  children,
}: {
  id: string;
  title: string;
  description: string;
  children: ReactNode;
}) {
  return (
    <section id={id} className="scroll-mt-24 space-y-3">
      <div>
        <h2 className="text-sm font-semibold text-fg">{title}</h2>
        <p className="mt-0.5 text-xs text-fg-muted">{description}</p>
      </div>
      {children}
    </section>
  );
}

export default function SettingsPage({ publicApi, apiId }: { publicApi: boolean; apiId: number }) {
  const { data, isLoading, error, refetch } = useSettings();
  const { data: system } = useSystemInfo();
  const backups = useBackups();
  const backupList = backups.data;
  const storagePolicy = useStoragePolicy();

  return (
    <div className="space-y-4">
      <PageHeader title="设置" description="常用、账号安全、传输与维护；低频参数按需展开" />
      {publicApi ? (
        <Card className="border-warn/40 bg-warn/5">
          <CardBody className="flex items-start gap-3">
            <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-warn" aria-hidden />
            <div className="text-sm">
              <p className="font-medium text-fg">正在使用公开的 api_id（{apiId}）</p>
              <p className="mt-1 text-xs leading-relaxed text-fg-muted">
                这组凭据来自互联网公开资源，配额与所有使用者共享，随时可能被限流或封禁。正式部署前请在
                <code className="mx-1 rounded-sm bg-surface-3 px-1 py-0.5 font-mono text-[11px]">.env</code>
                里换成自己在 my.telegram.org 申请的应用凭据，然后重启容器。
              </p>
            </div>
          </CardBody>
        </Card>
      ) : null}

      <nav aria-label="设置分区" className="flex flex-wrap gap-1.5 text-xs">
        {SECTIONS.map((section) => (
          <a
            key={section.id}
            href={`#${section.id}`}
            className="rounded-full border border-line bg-surface px-2.5 py-1 text-fg-muted transition hover:border-line-control-hover hover:text-fg focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-primary/75"
          >
            {section.label}
          </a>
        ))}
      </nav>

      <div className="space-y-6">
        <SettingsSection
          id="settings-common"
          title="常用"
          description="外观与网络出口；日常只需要改这里。"
        >
          <div className="grid items-start gap-4 lg:grid-cols-2">
            <AppearanceCard />
            <ProxyCard data={data} isLoading={isLoading} error={error} onRetry={() => void refetch()} />
          </div>
        </SettingsSection>

        <SettingsSection
          id="settings-security"
          title="账号与安全"
          description="两步验证与 Telegram 应用凭据；凭据变更后需要重启容器。"
        >
          <div className="grid items-start gap-4 lg:grid-cols-2">
            <TwoFactorCard />
            <CredentialsCard publicApi={publicApi} apiId={apiId} />
          </div>
        </SettingsSection>

        <SettingsSection
          id="settings-transfer"
          title="传输"
          description="服务端并发、限速与重试参数；只读，修改环境变量后重启容器。"
        >
          <TransferCard data={data} isLoading={isLoading} />
        </SettingsSection>

        <SettingsSection
          id="settings-system"
          title="系统维护"
          description="运行状态、自动备份、存储与保留策略。"
        >
          <div className="grid items-start gap-4 lg:grid-cols-2">
            <SystemCard system={system} />
            <BackupCard backupList={backupList} />
            <div className="min-w-0 lg:col-span-2">
              <StoragePolicyCard policy={storagePolicy.data} loading={storagePolicy.isLoading} />
            </div>
          </div>
        </SettingsSection>
      </div>
    </div>
  );
}
