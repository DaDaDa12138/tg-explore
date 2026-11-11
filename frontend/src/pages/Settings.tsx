import { ShieldAlert } from "lucide-react";
import { TwoFactorCard } from "../components/security-card";
import { useBackups, useSettings, useSystemInfo } from "../data/queries";
import { Card, CardBody } from "../components/ui/card";
import { PageHeader } from "../components/ui/page-header";
import { AppearanceCard } from "./settings/appearance-card";
import { BackupCard } from "./settings/backup-card";
import { CredentialsCard } from "./settings/credentials-card";
import { ProxyCard } from "./settings/proxy-card";
import { SystemCard } from "./settings/system-card";
import { TransferCard } from "./settings/transfer-card";

export default function SettingsPage({ publicApi, apiId }: { publicApi: boolean; apiId: number }) {
  const { data, isLoading, error, refetch } = useSettings();
  const { data: system } = useSystemInfo();
  const backups = useBackups();
  const backupList = backups.data;

  return (
    <div className="space-y-4">
      <PageHeader title="设置" description="网络出口、传输参数与界面外观" />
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

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
        <ProxyCard data={data} isLoading={isLoading} error={error} onRetry={() => void refetch()} />

        <div className="space-y-4">
          <TwoFactorCard />
          <AppearanceCard />
          <TransferCard data={data} isLoading={isLoading} />
          <SystemCard system={system} />
          <BackupCard backupList={backupList} />
          <CredentialsCard publicApi={publicApi} apiId={apiId} />
        </div>
      </div>
    </div>
  );
}
