import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { KeyRound, ShieldCheck, ShieldOff } from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { api, errorMessage } from "../api";
import { useTotpStatus } from "../data/queries";
import type { TotpSetup } from "../types";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Card, CardBody, CardHeader } from "./ui/card";
import { CopyButton } from "./ui/copy-button";
import { Dialog } from "./ui/dialog";
import { Field, Input } from "./ui/input";
import { toast } from "./ui/toast";

/**
 * Two-factor login for the panel itself.
 *
 * The panel holds a live Telegram session, so a stolen password is enough to
 * post to every destination channel. Setup hands out the secret, a scannable
 * otpauth URL and eight single-use recovery codes, then demands one code before
 * the second factor becomes mandatory.
 */
export function TwoFactorCard() {
  const queryClient = useQueryClient();
  const { data, isLoading } = useTotpStatus();
  const [setup, setSetup] = useState<TotpSetup | null>(null);
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [disabling, setDisabling] = useState(false);

  const start = useMutation({
    mutationFn: () => api<TotpSetup>("/api/auth/totp/setup", { method: "POST" }),
    onSuccess: (payload) => {
      setSetup(payload);
      setCode("");
    },
    onError: (err) => toast.error("无法生成密钥", { description: errorMessage(err) }),
  });

  const enable = useMutation({
    mutationFn: () => api("/api/auth/totp/enable", { method: "POST", json: { code } }),
    onSuccess: async () => {
      setSetup(null);
      setCode("");
      toast.success("两步验证已开启", { description: "下次登录需要输入验证器里的 6 位数字。" });
      await queryClient.invalidateQueries({ queryKey: ["totp"] });
    },
    onError: (err) => toast.error("验证码不正确", { description: errorMessage(err) }),
  });

  const disable = useMutation({
    mutationFn: () => api("/api/auth/totp/disable", { method: "POST", json: { password, code } }),
    onSuccess: async () => {
      setDisabling(false);
      setPassword("");
      setCode("");
      toast.success("两步验证已关闭");
      await queryClient.invalidateQueries({ queryKey: ["totp"] });
    },
    onError: (err) => toast.error("关闭失败", { description: errorMessage(err) }),
  });

  const enabled = Boolean(data?.enabled);

  return (
    <>
      <Card>
        <CardHeader
          icon={ShieldCheck}
          title="登录安全"
          description="给控制台加一道两步验证"
          actions={
            data ? (
              <Badge tone={enabled ? "success" : "neutral"} dot>
                {enabled ? "已开启" : data.pending ? "待确认" : "未开启"}
              </Badge>
            ) : null
          }
        />
        <CardBody className="space-y-3">
          <p className="text-xs leading-relaxed text-fg-muted">
            开启后，登录除了密码还要输入验证器 App（Google Authenticator、1Password、Aegis 等）里的 6 位数字。
            控制台里存着你的 Telegram 会话，这一步值得开。
          </p>
          <div className="flex flex-wrap items-center gap-2">
            {enabled ? (
              <Button variant="secondary" icon={ShieldOff} onClick={() => setDisabling(true)}>
                关闭两步验证
              </Button>
            ) : (
              <Button
                variant="primary"
                icon={KeyRound}
                loading={start.isPending}
                disabled={isLoading}
                onClick={() => start.mutate()}
              >
                {data?.pending ? "重新生成密钥" : "开启两步验证"}
              </Button>
            )}
          </div>
        </CardBody>
      </Card>

      <Dialog
        open={Boolean(setup)}
        onClose={() => setSetup(null)}
        title="设置两步验证"
        description="扫码或手动输入密钥，然后填一个验证码完成开启"
        size="md"
        footer={
          <>
            <Button variant="ghost" onClick={() => setSetup(null)}>
              稍后再说
            </Button>
            <Button
              variant="primary"
              loading={enable.isPending}
              disabled={code.trim().length < 6}
              onClick={() => enable.mutate()}
            >
              验证并开启
            </Button>
          </>
        }
      >
        {setup ? (
          <div className="space-y-4">
            <div className="flex flex-col items-center gap-3 sm:flex-row sm:items-start">
              <div className="rounded-card border border-line bg-white p-2.5">
                <QRCodeSVG value={setup.otpauth_url} size={132} />
              </div>
              <div className="min-w-0 flex-1 space-y-2">
                <p className="text-xs text-fg-muted">用验证器扫描二维码；不能扫码就手动添加这个密钥：</p>
                <div className="flex items-center gap-1">
                  <code className="min-w-0 flex-1 truncate rounded-control bg-surface-2 px-2 py-1.5 font-mono text-xs">
                    {setup.secret}
                  </code>
                  <CopyButton value={setup.secret} />
                </div>
              </div>
            </div>

            <div className="rounded-control border border-warn/30 bg-warn/5 px-3 py-2">
              <p className="text-xs font-medium text-fg">恢复码（只显示这一次）</p>
              <p className="mt-1 text-[11px] leading-relaxed text-fg-muted">
                手机丢了用它登录，每个只能用一次。现在抄下来，存到密码管理器或纸上。
              </p>
              <div className="mt-2 grid grid-cols-2 gap-1 font-mono text-[11px] text-fg sm:grid-cols-4">
                {setup.recovery_codes.map((item) => (
                  <span key={item} className="rounded-sm bg-surface-2 px-1.5 py-1 text-center">
                    {item}
                  </span>
                ))}
              </div>
              <div className="mt-2">
                <CopyButton value={setup.recovery_codes.join("\n")} label="复制全部恢复码" />
              </div>
            </div>

            <Field label="验证器里的 6 位数字" htmlFor="totp-code" hint="填对了才会真正开启两步验证。">
              <Input
                id="totp-code"
                value={code}
                onChange={(event) => setCode(event.target.value.trim())}
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={16}
                className="tracking-[0.35em]"
                placeholder="123456"
              />
            </Field>
          </div>
        ) : null}
      </Dialog>

      <Dialog
        open={disabling}
        onClose={() => setDisabling(false)}
        title="关闭两步验证"
        description="需要密码和一个当前验证码"
        size="sm"
        footer={
          <>
            <Button variant="ghost" onClick={() => setDisabling(false)}>
              取消
            </Button>
            <Button
              variant="danger"
              loading={disable.isPending}
              disabled={!password || code.trim().length < 6}
              onClick={() => disable.mutate()}
            >
              确认关闭
            </Button>
          </>
        }
      >
        <div className="space-y-3">
          <Field label="登录密码" htmlFor="totp-password">
            <Input
              id="totp-password"
              type="password"
              value={password}
              autoComplete="current-password"
              onChange={(event) => setPassword(event.target.value)}
            />
          </Field>
          <Field label="验证码" htmlFor="totp-disable-code" hint="验证器里的 6 位数字，或一个恢复码。">
            <Input
              id="totp-disable-code"
              value={code}
              onChange={(event) => setCode(event.target.value.trim())}
              inputMode="numeric"
              maxLength={16}
              className="tracking-[0.35em]"
            />
          </Field>
        </div>
      </Dialog>
    </>
  );
}
