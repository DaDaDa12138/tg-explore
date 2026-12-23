import { useQuery } from "@tanstack/react-query";
import { ShieldCheck } from "lucide-react";
import { api, errorMessage } from "../api";
import { Badge } from "./ui/badge";
import { Card, CardBody, CardHeader } from "./ui/card";
import { ErrorState, SkeletonList } from "./ui/feedback";

type InventoryCounts = {
  strong_evidence: number;
  identity: { confirmed: number; legacy_unknown: number; unknown: number; not_applicable: number };
  document_id: { known: number; unknown: number; not_applicable: number };
  document_size: { known: number; unknown: number; not_applicable: number };
  material: { current: number; legacy: number; unknown: number; not_applicable: number };
};

type InventoryItem = {
  file_id: number;
  name: string;
  identity_state: string;
  document_id: string;
  document_size: string;
  material: string;
  strong_evidence: boolean;
  parts: number;
  reason: string;
};

type Inventory = {
  total: number;
  returned: number;
  read_only: boolean;
  remote_probe: boolean;
  summary: InventoryCounts;
  items: InventoryItem[];
};

const STATE_LABEL: Record<string, string> = {
  confirmed: "身份已确认",
  legacy_unknown: "旧版/证据不足",
  unknown: "未知",
  not_applicable: "不适用",
  current: "当前版本",
  legacy: "旧材料",
  known: "已知",
};

function label(value: string) {
  return STATE_LABEL[value] ?? value;
}

export function IdentityInventoryCard({
  libraryId,
  accountId,
  accountName,
}: {
  libraryId: number;
  accountId: number;
  accountName: string;
}) {
  const query = useQuery({
    queryKey: ["library-identity-inventory", libraryId, accountId],
    queryFn: ({ signal }) =>
      api<Inventory>(`/api/library/libraries/${libraryId}/identity-inventory`, {
        query: { account_id: accountId, limit: 5 },
        signal,
      }),
    enabled: libraryId > 0,
    refetchInterval: 60000,
  });
  const data = query.data;
  const counts = data?.summary;
  const incomplete = counts
    ? counts.identity.legacy_unknown + counts.identity.unknown > 0
    : false;
  return (
    <Card className="min-w-0" data-testid="identity-inventory-card">
      <CardHeader
        title="远端身份盘点"
        description="只读统计当前版本分片证据；不访问 Telegram，不返回真实远端 ID，也不写入数据库。"
        icon={ShieldCheck}
      />
      <CardBody className="space-y-3">
        {query.isLoading ? (
          <SkeletonList rows={3} />
        ) : query.error ? (
          <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
        ) : !data || !counts ? (
          <p className="text-sm text-fg-muted">尚无盘点结果。</p>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-2 text-xs text-fg-muted">
              <span>{accountName}</span>
              <span>·</span>
              <span>共 {data.total} 个文件</span>
              <span>·</span>
              <span>强证据 {counts.strong_evidence}</span>
              {data.remote_probe ? <Badge tone="warn">已触发远端检查</Badge> : <Badge tone="success">只读</Badge>}
            </div>
            {incomplete ? (
              <p className="rounded-md border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-fg">
                部分文件仍只有旧材料或未知证据；这不代表远端文件不可用，也不代表可安全重试。
              </p>
            ) : (
              <p className="text-xs text-fg-muted">当前版本均已有强证据，或无需远端身份。</p>
            )}
            <dl className="grid grid-cols-2 gap-x-3 gap-y-2 text-xs sm:grid-cols-4">
              <div>
                <dt className="text-fg-muted">身份确认</dt>
                <dd className="font-medium text-fg">{counts.identity.confirmed}</dd>
              </div>
              <div>
                <dt className="text-fg-muted">旧版/证据不足</dt>
                <dd className="font-medium text-fg">{counts.identity.legacy_unknown}</dd>
              </div>
              <div>
                <dt className="text-fg-muted">未知</dt>
                <dd className="font-medium text-fg">{counts.identity.unknown}</dd>
              </div>
              <div>
                <dt className="text-fg-muted">不适用</dt>
                <dd className="font-medium text-fg">{counts.identity.not_applicable}</dd>
              </div>
            </dl>
            <details className="text-xs text-fg-muted">
              <summary className="cursor-pointer select-none">查看分项与样本</summary>
              <div className="mt-2 space-y-2">
                <p>
                  材料：当前 {counts.material.current} · 旧材料 {counts.material.legacy} · 未知{" "}
                  {counts.material.unknown} · 不适用 {counts.material.not_applicable}
                </p>
                <p>
                  Document ID：已知 {counts.document_id.known} · 未知 {counts.document_id.unknown} ·
                  不适用 {counts.document_id.not_applicable}
                </p>
                <p>
                  Document size：已知 {counts.document_size.known} · 未知 {counts.document_size.unknown} ·
                  不适用 {counts.document_size.not_applicable}
                </p>
                <ul className="space-y-1">
                  {data.items.map((item) => (
                    <li key={item.file_id} className="flex min-w-0 flex-wrap items-center gap-2">
                      <span className="min-w-0 break-all text-fg">{item.name}</span>
                      <Badge tone={item.strong_evidence ? "success" : "warn"}>{label(item.identity_state)}</Badge>
                      <span>材料 {label(item.material)}</span>
                      <span>Document {label(item.document_id)}</span>
                      <span>大小 {label(item.document_size)}</span>
                    </li>
                  ))}
                </ul>
              </div>
            </details>
          </>
        )}
      </CardBody>
    </Card>
  );
}
