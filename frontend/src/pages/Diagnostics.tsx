import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  Binary,
  FileSearch,
  ListTree,
  ScrollText,
  Search,
  ShieldCheck,
  ShieldX,
} from "lucide-react";
import { api, errorMessage } from "../api";
import { fmtDate } from "../lib/format";
import { useAccount } from "../providers/account-provider";
import { useCompare, useDebugMessage } from "../data/queries";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardBody, CardHeader } from "../components/ui/card";
import { EmptyState, Spinner } from "../components/ui/feedback";
import { Field, Input } from "../components/ui/input";
import { PageHeader } from "../components/ui/page-header";
import { Table, TableEmpty, Td, Th, Tr } from "../components/ui/table";
import { Tabs } from "../components/ui/tabs";
import { toast } from "../components/ui/toast";
import { cn } from "../lib/cn";
import { useUrlState } from "../lib/use-url-state";
import type { DebugMessage, LogRecord } from "../types";

function mediaLabel(message?: DebugMessage) {
  if (!message) return "—";
  return message.media_type ?? "text";
}

function EntityTable({ items }: { items?: DebugMessage["entity_detail"] }) {
  if (!items?.length) return <p className="text-xs text-fg-subtle">没有文本实体。</p>;
  return (
    <Table>
      <thead>
        <tr>
          <Th>类型</Th>
          <Th>覆盖文本</Th>
          <Th>链接</Th>
        </tr>
      </thead>
      <tbody>
        {items.map((item, index) => (
          <Tr key={`${item.type}-${item.text ?? ""}-${index}`}>
            <Td className="font-mono text-[11px]">{item.type}</Td>
            <Td className="max-w-[240px] truncate text-xs">{item.text || "—"}</Td>
            <Td className="max-w-[240px] truncate text-xs text-fg-muted">{item.url || "—"}</Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}

export default function DiagnosticsPage() {
  const { selectedId } = useAccount();
  const [channel, setChannel] = useState("");
  const [messageId, setMessageId] = useState("");
  const [recentChannel, setRecentChannel] = useState("");
  const [srcChannel, setSrcChannel] = useState("");
  const [srcMsg, setSrcMsg] = useState("");
  const [dstChannel, setDstChannel] = useState("");
  const [dstMsg, setDstMsg] = useState("");
  const [inspect, setInspect] = useState(false);
  const [compareOn, setCompareOn] = useState(false);

  const message = useDebugMessage(
    { accountId: selectedId, channelId: channel, msgId: messageId },
    inspect && Boolean(selectedId && channel && messageId)
  );

  const recent = useQuery({
    queryKey: ["debug-recent", selectedId, recentChannel],
    queryFn: ({ signal }) =>
      api<{ messages: DebugMessage[] }>("/api/debug/recent", {
        query: { account_id: selectedId, channel_id: recentChannel, limit: 10 },
        signal,
      }),
    enabled: Boolean(selectedId && recentChannel),
    retry: false,
  });

  const compare = useCompare(
    {
      account_id: selectedId,
      src_channel_id: srcChannel,
      src_msg_id: srcMsg,
      dst_channel_id: dstChannel,
      dst_msg_id: dstMsg,
      samples: 4,
    },
    compareOn && Boolean(selectedId && srcChannel && srcMsg && dstChannel && dstMsg)
  );

  const tasks = useMutation({
    mutationFn: () => api<{ tasks: unknown[] } | unknown[]>("/api/debug/tasks"),
    onError: (err) => toast.error("读取任务失败", { description: errorMessage(err) }),
  });

  const [level, setLevel] = useUrlState("level");
  const logs = useQuery({
    queryKey: ["logs", level],
    queryFn: ({ signal }) => api<LogRecord[]>("/api/logs", { query: { limit: 200, level: level || undefined }, signal }),
    refetchInterval: 15000,
  });

  return (
    <div className="space-y-4">
      <PageHeader
        title="诊断"
        description="查看任意消息的真实结构、比对字节、检查卡住的任务"
      />

      <div className="grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader icon={FileSearch} title="消息查看器" description="按频道 ID 与消息 ID 读取原始结构" />
          <CardBody className="space-y-3">
            <div className="grid gap-2 sm:grid-cols-2">
              <Field label="频道 ID">
                <Input
                  value={channel}
                  inputMode="numeric"
                  placeholder="4407790332"
                  onChange={(event) => setChannel(event.target.value.replace(/[^0-9]/g, ""))}
                />
              </Field>
              <Field label="消息 ID">
                <Input
                  value={messageId}
                  inputMode="numeric"
                  placeholder="13037"
                  onChange={(event) => setMessageId(event.target.value.replace(/[^0-9]/g, ""))}
                />
              </Field>
            </div>
            <Button
              variant="secondary"
              icon={Search}
              disabled={!selectedId || !channel || !messageId}
              loading={message.isFetching}
              onClick={() => setInspect(true)}
            >
              读取
            </Button>

            {message.error ? (
              <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
                {errorMessage(message.error)}
              </p>
            ) : null}

            {message.data ? (
              <div className="space-y-3 rounded-control border border-line bg-surface-2/40 p-3">
                <div className="flex flex-wrap items-center gap-2 text-xs text-fg-muted">
                  <Badge tone="primary">{mediaLabel(message.data)}</Badge>
                  <span>#{message.data.id}</span>
                  <span>{fmtDate(message.data.date)}</span>
                  {message.data.grouped_id ? <Badge tone="info">相册 {message.data.grouped_id}</Badge> : null}
                  {message.data.noforwards ? <Badge tone="warn">禁止转发</Badge> : null}
                </div>
                <p className="whitespace-pre-wrap wrap-break-word text-sm text-fg">
                  {message.data.text || <span className="text-fg-subtle">（无文字）</span>}
                </p>
                {message.data.document ? (
                  <pre className="max-h-40 overflow-auto rounded-control bg-surface p-2 text-[11px] leading-relaxed text-fg-muted">
                    {JSON.stringify(message.data.document, null, 2)}
                  </pre>
                ) : null}
                <EntityTable items={message.data.entity_detail} />
              </div>
            ) : null}
          </CardBody>
        </Card>

        <Card>
          <CardHeader icon={ListTree} title="最近消息" description="看一条规则现在会抓到什么" />
          <CardBody className="space-y-3">
            <Field label="频道 ID" htmlFor="recent-channel" hint="填上频道 ID 就会自动读取最近 10 条消息。">
              <Input
                id="recent-channel"
                value={recentChannel}
                inputMode="numeric"
                placeholder="例如 4407790332"
                onChange={(event) => setRecentChannel(event.target.value.replace(/[^0-9]/g, ""))}
              />
            </Field>
            {!recentChannel ? (
              <EmptyState title="还没有填频道 ID" description="从「频道分组」页复制一个频道 ID 过来即可。" />
            ) : null}
            {recent.isFetching ? <Spinner /> : null}
            {recent.error ? (
              <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
                {errorMessage(recent.error)}
              </p>
            ) : null}
            {recent.data ? (
              recent.data.messages.length ? (
                <ul className="divide-y divide-line rounded-control border border-line">
                  {recent.data.messages.map((item) => (
                    <li key={item.id} className="flex items-start gap-2 px-3 py-2">
                      <Badge tone="neutral">{mediaLabel(item)}</Badge>
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-xs text-fg">{item.text || "（无文字）"}</p>
                        <p className="mt-0.5 text-[11px] text-fg-subtle">
                          #{item.id} · {fmtDate(item.date)}
                        </p>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <EmptyState title="这个频道最近没有消息" />
              )
            ) : null}
          </CardBody>
        </Card>

        <Card>
          <CardHeader icon={Binary} title="字节比对" description="抽样比对源文件与已投递文件的哈希" />
          <CardBody className="space-y-3">
            <div className="grid gap-2 sm:grid-cols-2">
              <Field label="源频道 ID">
                <Input value={srcChannel} inputMode="numeric" onChange={(e) => setSrcChannel(e.target.value.replace(/[^0-9]/g, ""))} />
              </Field>
              <Field label="源消息 ID">
                <Input value={srcMsg} inputMode="numeric" onChange={(e) => setSrcMsg(e.target.value.replace(/[^0-9]/g, ""))} />
              </Field>
              <Field label="目标频道 ID">
                <Input value={dstChannel} inputMode="numeric" onChange={(e) => setDstChannel(e.target.value.replace(/[^0-9]/g, ""))} />
              </Field>
              <Field label="目标消息 ID">
                <Input value={dstMsg} inputMode="numeric" onChange={(e) => setDstMsg(e.target.value.replace(/[^0-9]/g, ""))} />
              </Field>
            </div>
            <Button
              variant="secondary"
              icon={Binary}
              loading={compare.isFetching}
              disabled={!selectedId || !srcChannel || !srcMsg || !dstChannel || !dstMsg}
              onClick={() => setCompareOn(true)}
            >
              开始比对
            </Button>

            {compare.error ? (
              <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
                {errorMessage(compare.error)}
              </p>
            ) : null}

            {compare.data ? (
              <div className="space-y-2">
                <div
                  className={cn(
                    "flex items-center gap-2 rounded-control border px-3 py-2 text-xs",
                    compare.data.identical
                      ? "border-success/30 bg-success/5 text-success"
                      : "border-danger/30 bg-danger/5 text-danger"
                  )}
                >
                  {compare.data.identical ? <ShieldCheck className="h-4 w-4" /> : <ShieldX className="h-4 w-4" />}
                  {compare.data.identical ? "抽样窗口完全一致" : "抽样窗口不一致"}
                  <span className="ml-auto font-mono text-[11px] text-fg-muted">
                    {compare.data.src_size} / {compare.data.dst_size} 字节
                  </span>
                </div>
                <Table>
                  <thead>
                    <tr>
                      <Th>偏移</Th>
                      <Th>源</Th>
                      <Th>目标</Th>
                    </tr>
                  </thead>
                  <tbody>
                    {compare.data.windows.map((row) => (
                      <Tr key={row.offset}>
                        <Td className="font-mono text-[11px]">{row.offset}</Td>
                        <Td className="font-mono text-[11px] text-fg-muted">{row.src.slice(0, 10)}</Td>
                        <Td
                          className={cn(
                            "font-mono text-[11px]",
                            row.src === row.dst ? "text-success" : "text-danger"
                          )}
                        >
                          {row.dst.slice(0, 10)}
                        </Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </div>
            ) : null}
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            icon={ListTree}
            title="运行中的任务"
            description="队列看起来卡住时，看协程停在哪儿"
            actions={
              <Button size="sm" variant="secondary" loading={tasks.isPending} onClick={() => tasks.mutate()}>
                抓取
              </Button>
            }
          />
          <CardBody>
            {tasks.data ? (
              <pre className="max-h-72 overflow-auto rounded-control bg-surface-2 p-2 text-[11px] leading-relaxed text-fg-muted">
                {JSON.stringify(tasks.data, null, 2)}
              </pre>
            ) : (
              <p className="text-xs text-fg-subtle">点「抓取」输出每个 asyncio 任务最深的一帧。</p>
            )}
          </CardBody>
        </Card>
      </div>

      <Card>
        <CardHeader
          icon={ScrollText}
          title="运行日志"
          description="来自进程内环形缓冲，每 15 秒刷新"
          actions={
            <div className="flex items-center gap-2">
              <Tabs
                items={[
                  { value: "", label: "全部" },
                  { value: "INFO", label: "信息" },
                  { value: "WARNING", label: "警告" },
                  { value: "ERROR", label: "错误" },
                ]}
                value={level}
                onChange={setLevel}
                variant="segmented"
              />
              <Button size="sm" variant="ghost" onClick={() => void logs.refetch()} loading={logs.isFetching}>
                刷新
              </Button>
            </div>
          }
        />
        <CardBody className="p-0">
          {logs.data?.length ? (
            <Table scrollable>
              <thead className="[&>tr>th]:sticky [&>tr>th]:top-0 [&>tr>th]:z-10 [&>tr>th]:bg-surface-2">
                <tr>
                  <Th>时间</Th>
                  <Th>级别</Th>
                  <Th>模块</Th>
                  <Th>内容</Th>
                </tr>
              </thead>
              <tbody>
                {logs.data.map((row) => (
                  <Tr key={row.id}>
                    <Td className="whitespace-nowrap text-[11px] text-fg-muted">{fmtDate(row.ts)}</Td>
                    <Td>
                      <Badge
                        tone={
                          row.level === "ERROR" ? "danger" : row.level === "WARNING" ? "warn" : row.level === "DEBUG" ? "neutral" : "info"
                        }
                      >
                        {row.level}
                      </Badge>
                    </Td>
                    <Td className="font-mono text-[11px] text-fg-muted">{row.scope}</Td>
                    <Td className="max-w-[520px] truncate text-xs">{row.message}</Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          ) : (
            <Table>
              <tbody>
                <TableEmpty colSpan={4}>
                  {level ? "这个级别暂时没有日志" : "暂无日志"}
                </TableEmpty>
              </tbody>
            </Table>
          )}
        </CardBody>
      </Card>
    </div>
  );
}
