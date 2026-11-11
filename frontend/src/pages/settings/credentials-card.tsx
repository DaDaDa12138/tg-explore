import { ShieldAlert } from "lucide-react";
import { Badge } from "../../components/ui/badge";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Switch } from "../../components/ui/switch";

export function CredentialsCard({ publicApi, apiId }: { publicApi: boolean; apiId: number }) {
  return (
    <Card>
      <CardHeader icon={ShieldAlert} title="应用凭据" description="Telegram API 应用" />
      <CardBody className="space-y-2 text-sm">
        <div className="flex items-center justify-between gap-3">
          <span className="text-fg-muted">api_id</span>
          <span className="font-mono text-fg">{apiId}</span>
        </div>
        <div className="flex items-center justify-between gap-3">
          <span className="text-fg-muted">来源</span>
          <Badge tone={publicApi ? "warn" : "success"}>{publicApi ? "公开示例（需替换）" : "自有应用"}</Badge>
        </div>
        <Switch
          checked={publicApi}
          onChange={() => undefined}
          disabled
          label="公开凭据警告"
          description="替换为自己的 api_id 后，这里会自动变成「自有应用」。"
        />
      </CardBody>
    </Card>
  );
}
