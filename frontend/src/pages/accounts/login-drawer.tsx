import { FormEvent, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { QRCodeSVG } from "qrcode.react";
import { KeyRound, QrCode, RefreshCw, ShieldCheck, Smartphone } from "lucide-react";
import { api, errorMessage } from "../../api";
import { Button } from "../../components/ui/button";
import { Drawer } from "../../components/ui/dialog";
import { Field, Input } from "../../components/ui/input";
import { Spinner } from "../../components/ui/feedback";
import { Tabs } from "../../components/ui/tabs";
import { toast } from "../../components/ui/toast";
import type { LoginResult, LoginStartResult, QrSession } from "../../types";

const CODE_TYPE: Record<string, string> = {
  app: "Telegram 应用内消息",
  sms: "短信",
  call: "语音电话",
  flash_call: "闪信电话",
  email: "邮箱",
  fragment: "Fragment",
};

const QR_STATUS: Record<string, string> = {
  waiting: "等待扫码确认",
  password_required: "已扫码，需要两步验证密码",
  authorized: "登录成功",
  expired: "二维码已过期",
  error: "登录失败",
};

type Step = "phone" | "code" | "password";

/**
 * The login drawer: QR first (fastest), phone + code + optional 2FA password second.
 *
 * All transient login state lives here so the page below never re-renders while a
 * QR code is polling every two seconds.
 */
export function LoginDrawer({ open, onClose }: { open: boolean; onClose: () => void }) {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState<"qr" | "phone">("qr");
  const [step, setStep] = useState<Step>("phone");
  const [phone, setPhone] = useState("");
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [hint, setHint] = useState<string | null>(null);
  const [codeType, setCodeType] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const [qrId, setQrId] = useState<string | null>(null);
  const [qrSeed, setQrSeed] = useState<QrSession | null>(null);
  const [qrPassword, setQrPassword] = useState("");

  const qrQuery = useQuery({
    queryKey: ["qr-login", qrId],
    queryFn: ({ signal }) => api<QrSession>(`/api/accounts/login/qr/${qrId}`, { signal }),
    enabled: Boolean(qrId),
    refetchInterval: (query) => {
      const state = query.state.data;
      if (state && (state.status === "authorized" || state.status === "expired" || state.status === "error")) return false;
      return 2000;
    },
  });

  const qr = qrQuery.data ?? qrSeed;

  useEffect(() => {
    if (qr?.status !== "authorized") return;
    void (async () => {
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      toast.success("账号已登录");
      onClose();
      resetQr();
    })();
  }, [qr?.status, queryClient, onClose]);

  const qrExpires = useMemo(() => {
    if (!qr?.expires_at) return null;
    const stamp = new Date(/[zZ]|[+-]\d{2}:\d{2}$/.test(qr.expires_at) ? qr.expires_at : `${qr.expires_at}Z`);
    return stamp.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }, [qr?.expires_at]);

  function resetPhone() {
    setStep("phone");
    setPhone("");
    setCode("");
    setPassword("");
    setHint(null);
    setCodeType(null);
    setError("");
  }

  function resetQr() {
    setQrId(null);
    setQrSeed(null);
    setQrPassword("");
  }

  function closeLogin() {
    if (qrId) void api(`/api/accounts/login/qr/${qrId}`, { method: "DELETE" }).catch(() => undefined);
    onClose();
    resetPhone();
    resetQr();
  }

  async function startQr() {
    setBusy(true);
    setError("");
    try {
      const session = await api<QrSession>("/api/accounts/login/qr", { method: "POST" });
      setQrSeed(session);
      setQrId(session.login_id);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function submitQrPassword(event: FormEvent) {
    event.preventDefault();
    if (!qrId) return;
    setBusy(true);
    setError("");
    try {
      const session = await api<QrSession>(`/api/accounts/login/qr/${qrId}/password`, {
        method: "POST",
        json: { password: qrPassword },
      });
      setQrSeed(session);
      await qrQuery.refetch();
      if (session.status === "authorized") {
        await queryClient.invalidateQueries({ queryKey: ["accounts"] });
        toast.success("账号已登录");
        onClose();
        resetQr();
      }
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function startLogin(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await api<LoginStartResult>("/api/accounts/login/start", { json: { phone } });
      setCodeType(result.code_type ?? null);
      setStep("code");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function submitCode(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result = await api<LoginResult>("/api/accounts/login/verify-code", { json: { phone, code } });
      if (result.status === "password_required") {
        setHint(result.hint ?? null);
        setStep("password");
      } else {
        await finishPhone();
      }
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function submitPassword(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api<LoginResult>("/api/accounts/login/verify-password", { json: { phone, password } });
      await finishPhone();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function finishPhone() {
    await queryClient.invalidateQueries({ queryKey: ["accounts"] });
    toast.success("账号已登录");
    onClose();
    resetPhone();
  }

  return (
    <Drawer open={open} onClose={closeLogin} title="登录 Telegram 账号" description="扫码最快；也可以输入手机号接收验证码">
      <div className="space-y-4">
        <Tabs
          items={[
            { value: "qr", label: "二维码登录", icon: QrCode },
            { value: "phone", label: "手机号登录", icon: Smartphone },
          ]}
          value={tab}
          onChange={(value) => {
            setTab(value as "qr" | "phone");
            setError("");
          }}
          variant="segmented"
        />

        {error ? (
          <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">{error}</p>
        ) : null}

        {tab === "qr" ? (
          <div className="space-y-3">
            {!qrId ? (
              <>
                <div className="rounded-control border border-line bg-surface-2/40 px-3 py-2 text-[11px] leading-relaxed text-fg-muted">
                  打开手机 Telegram → 设置 → 设备 → 扫描二维码。二维码约 30 秒自动刷新，扫码后如开启了两步验证，需要输入密码。
                </div>
                <Button className="w-full" icon={QrCode} loading={busy} onClick={startQr}>
                  生成二维码
                </Button>
              </>
            ) : (
              <>
                <div className="flex flex-col items-center gap-3 rounded-control border border-line bg-qr-bg p-4">
                  {qr?.url ? (
                    <QRCodeSVG value={qr.url} size={188} level="M" />
                  ) : (
                    <div className="grid h-[188px] w-[188px] place-items-center">
                      <Spinner />
                    </div>
                  )}
                  <p className="text-[11px] text-qr-fg">
                    {qr ? QR_STATUS[qr.status] ?? qr.status : "准备中…"}
                    {qrExpires ? ` · 有效期至 ${qrExpires}` : ""}
                  </p>
                </div>

                {qr?.status === "password_required" ? (
                  <form onSubmit={submitQrPassword} className="space-y-2">
                    <Field label="两步验证密码" hint={qr.hint ? `密码提示：${qr.hint}` : undefined}>
                      <Input
                        type="password"
                        value={qrPassword}
                        autoFocus
                        onChange={(event) => setQrPassword(event.target.value)}
                        placeholder="账号的两步验证密码"
                      />
                    </Field>
                    <Button className="w-full" icon={ShieldCheck} loading={busy} disabled={!qrPassword}>
                      完成登录
                    </Button>
                  </form>
                ) : null}

                {qr?.status === "expired" || qr?.status === "error" ? (
                  <Button className="w-full" icon={RefreshCw} onClick={() => void startQr()}>
                    重新生成二维码
                  </Button>
                ) : null}

                <Button variant="ghost" className="w-full" onClick={closeLogin}>
                  取消
                </Button>
              </>
            )}
          </div>
        ) : null}

        {tab === "phone" && step === "phone" ? (
          <form onSubmit={startLogin} className="space-y-3">
            <Field label="手机号（含国际区号）" hint="验证码会发送到该账号的 Telegram 应用内消息">
              <Input
                value={phone}
                placeholder="+8613800138000"
                autoFocus
                onChange={(event) => setPhone(event.target.value)}
              />
            </Field>
            <Button className="w-full" icon={Smartphone} loading={busy} disabled={!phone.trim()}>
              发送验证码
            </Button>
          </form>
        ) : null}

        {tab === "phone" && step === "code" ? (
          <form onSubmit={submitCode} className="space-y-3">
            <p className="text-xs text-fg-muted">
              验证码已发送{codeType ? `（${CODE_TYPE[codeType] ?? codeType}）` : ""}，请查看 Telegram 或邮箱。
            </p>
            <Field label="验证码">
              <Input
                value={code}
                className="font-mono tracking-[0.3em]"
                placeholder="12345"
                autoFocus
                onChange={(event) => setCode(event.target.value)}
              />
            </Field>
            <div className="flex gap-2">
              <Button type="button" variant="ghost" className="flex-1" onClick={() => setStep("phone")}>
                返回
              </Button>
              <Button className="flex-1" loading={busy} disabled={!code.trim()}>
                验证
              </Button>
            </div>
          </form>
        ) : null}

        {tab === "phone" && step === "password" ? (
          <form onSubmit={submitPassword} className="space-y-3">
            <p className="text-xs text-fg-muted">该账号开启了两步验证，请输入密码。</p>
            <Field label="两步验证密码" hint={hint ? `密码提示：${hint}` : undefined}>
              <Input
                type="password"
                value={password}
                autoFocus
                onChange={(event) => setPassword(event.target.value)}
              />
            </Field>
            <Button className="w-full" icon={KeyRound} loading={busy} disabled={!password}>
              完成登录
            </Button>
          </form>
        ) : null}
      </div>
    </Drawer>
  );
}
