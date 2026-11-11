import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Activity, CheckCircle2, Globe2, Info, Save, Wifi, WifiOff } from "lucide-react";
import { api, errorMessage } from "../../api";
import { Badge } from "../../components/ui/badge";
import { Button } from "../../components/ui/button";
import { Card, CardBody, CardHeader } from "../../components/ui/card";
import { Field, Input, Select } from "../../components/ui/input";
import { Skeleton } from "../../components/ui/feedback";
import { toast } from "../../components/ui/toast";
import type { ProxyMode, ProxyPayload, ProxyTestResult, ProxyUpdateResult, SettingsSummary } from "../../types";

interface ProxyForm {
  mode: ProxyMode;
  host: string;
  port: string;
  username: string;
  password: string;
  secret: string;
}

const EMPTY_FORM: ProxyForm = { mode: "none", host: "", port: "1080", username: "", password: "", secret: "" };

const MODE_LABEL: Record<ProxyMode, string> = {
  none: "不使用代理",
  socks5: "SOCKS5",
  http: "HTTP",
  mtproxy: "MTProto",
};

function formFromSettings(settings?: SettingsSummary): ProxyForm {
  if (!settings) return EMPTY_FORM;
  const proxy = settings.proxy;
  return {
    mode: proxy.mode,
    host: proxy.host,
    port: proxy.port ? String(proxy.port) : "1080",
    username: proxy.username,
    password: "",
    secret: "",
  };
}

function payloadOf(form: ProxyForm): ProxyPayload {
  // Every field is always sent: the generated type mirrors the backend model, where
  // each field has a default, and openapi-typescript marks those as non-optional.
  if (form.mode === "none") {
    return { mode: "none", host: "", port: 0, username: "", password: "", secret: "" };
  }
  return {
    mode: form.mode,
    host: form.host.trim(),
    port: Number(form.port) || 0,
    username: form.username.trim(),
    password: form.password,
    secret: form.secret,
  };
}

export function ProxyCard({
  data,
  isLoading,
  error,
  onRetry,
}: {
  data?: SettingsSummary;
  isLoading: boolean;
  error: unknown;
  onRetry: () => void;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<ProxyForm>(EMPTY_FORM);
  const [result, setResult] = useState<ProxyTestResult | null>(null);
  const [dirty, setDirty] = useState(false);

  useEffect(() => {
    if (data && !dirty) setForm(formFromSettings(data));
  }, [data, dirty]);

  const update = (patch: Partial<ProxyForm>) => {
    setForm((current) => ({ ...current, ...patch }));
    setResult(null);
    setDirty(true);
  };

  const test = useMutation({
    mutationFn: (useSaved: boolean) =>
      api<ProxyTestResult>("/api/settings/proxy/test", {
        method: "POST",
        json: { ...payloadOf(form), use_saved: useSaved },
      }),
    onSuccess: (payload) => {
      setResult(payload);
      if (payload.ok) toast.success("代理可用", { description: `延迟 ${payload.latency_ms ?? "?"} ms` });
      else toast.error("代理不可用", { description: payload.error ?? "未知错误" });
    },
    onError: (err) => toast.error("测试失败", { description: errorMessage(err) }),
  });

  const save = useMutation({
    mutationFn: () =>
      api<ProxyUpdateResult>("/api/settings/proxy", {
        method: "PUT",
        json: payloadOf(form),
      }),
    onSuccess: async (payload) => {
      setDirty(false);
      setResult(null);
      toast.success("已保存并应用", {
        description: payload.restarted ? "账号连接已按新代理重启" : "已更新代理配置",
      });
      await queryClient.invalidateQueries();
      setForm((current) => ({ ...current, password: "", secret: "" }));
    },
    onError: (err) => toast.error("保存失败", { description: errorMessage(err) }),
  });

  return (
    <Card>
      <CardHeader
        icon={Globe2}
        title="网络代理"
        description="无法直连 Telegram 时，让账号与登录流程都走代理"
        actions={
          data ? (
            <Badge tone={data.proxy.mode === "none" ? "neutral" : "success"} dot>
              {data.proxy.mode === "none" ? "直连" : MODE_LABEL[data.proxy.mode]}
            </Badge>
          ) : null
        }
      />
      <CardBody className="space-y-4">
        {isLoading ? (
          <div className="space-y-3">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-2/3" />
          </div>
        ) : error ? (
          <div className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
            {errorMessage(error)}
            <Button size="sm" variant="ghost" className="ml-2" onClick={onRetry}>
              重试
            </Button>
          </div>
        ) : (
          <>
            <Field label="类型">
              <Select value={form.mode} onChange={(event) => update({ mode: event.target.value as ProxyMode })}>
                {(Object.keys(MODE_LABEL) as ProxyMode[]).map((mode) => (
                  <option key={mode} value={mode}>
                    {MODE_LABEL[mode]}
                  </option>
                ))}
              </Select>
            </Field>

            {form.mode !== "none" ? (
              <>
                <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_120px]">
                  <Field label="主机" required>
                    <Input
                      value={form.host}
                      placeholder="127.0.0.1"
                      autoComplete="off"
                      onChange={(event) => update({ host: event.target.value })}
                    />
                  </Field>
                  <Field label="端口" required>
                    <Input
                      value={form.port}
                      inputMode="numeric"
                      onChange={(event) => update({ port: event.target.value.replace(/[^0-9]/g, "") })}
                    />
                  </Field>
                </div>

                {form.mode === "mtproxy" ? (
                  <Field label="Secret" required hint="MTProxy 的密钥，通常是 32 位十六进制">
                    <Input
                      value={form.secret}
                      type="password"
                      autoComplete="new-password"
                      placeholder={data?.proxy.secret_set ? "已保存，留空保持不变" : ""}
                      onChange={(event) => update({ secret: event.target.value })}
                    />
                  </Field>
                ) : (
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field label="用户名" hint="不需要认证时留空">
                      <Input
                        value={form.username}
                        autoComplete="off"
                        onChange={(event) => update({ username: event.target.value })}
                      />
                    </Field>
                    <Field label="密码">
                      <Input
                        value={form.password}
                        type="password"
                        autoComplete="new-password"
                        placeholder={data?.proxy.password_set ? "已保存，留空保持不变" : ""}
                        onChange={(event) => update({ password: event.target.value })}
                      />
                    </Field>
                  </div>
                )}
              </>
            ) : (
              <p className="rounded-control bg-surface-2 px-3 py-2 text-xs text-fg-muted">
                直连模式：容器需要能直接访问 Telegram 的 443 端口。
              </p>
            )}

            {result ? (
              <div
                className={`flex items-start gap-2 rounded-control border px-3 py-2 text-xs ${
                  result.ok ? "border-success/30 bg-success/5 text-success" : "border-danger/30 bg-danger/5 text-danger"
                }`}
              >
                {result.ok ? <CheckCircle2 className="mt-0.5 h-4 w-4" /> : <WifiOff className="mt-0.5 h-4 w-4" />}
                <div className="min-w-0">
                  {result.ok ? (
                    <p>
                      连通正常，往返 <strong>{result.latency_ms} ms</strong>
                      {result.country ? `，最近 DC ${result.nearest_dc ?? "?"}（${result.country}）` : null}
                    </p>
                  ) : (
                    <p className="wrap-break-word">{result.error ?? "无法通过该代理连接 Telegram"}</p>
                  )}
                </div>
              </div>
            ) : null}

            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant="secondary"
                icon={Activity}
                loading={test.isPending && test.variables === false}
                disabled={form.mode === "none"}
                onClick={() => test.mutate(false)}
              >
                测试连接
              </Button>
              {data && data.proxy.mode !== "none" ? (
                <Button
                  variant="ghost"
                  icon={Wifi}
                  loading={test.isPending && test.variables === true}
                  onClick={() => test.mutate(true)}
                >
                  测试已保存的配置
                </Button>
              ) : null}
              <Button
                variant="primary"
                icon={Save}
                className="ml-auto"
                loading={save.isPending}
                disabled={!dirty && data?.proxy.mode === form.mode && form.mode === "none"}
                onClick={() => save.mutate()}
              >
                保存并应用
              </Button>
            </div>
            <p className="flex items-start gap-1.5 text-xs leading-relaxed text-fg-subtle">
              <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
              <span>
                保存前会先用新配置连一次 Telegram；连不上会保留原配置。
                <code className="mx-1 rounded-sm bg-surface-3 px-1 py-0.5 font-mono text-[11px]">TELEGRAM_PROXY</code>
                只在数据库没有配置时生效{data?.env_proxy ? "（当前已检测到环境变量配置）" : ""}。
              </span>
            </p>
          </>
        )}
      </CardBody>
    </Card>
  );
}
