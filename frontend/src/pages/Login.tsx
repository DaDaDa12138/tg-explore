import { useMemo, useRef, useState, type FormEvent } from "react";
import { ArrowRight, Eye, EyeOff, KeyRound, Lock, ShieldCheck, User } from "lucide-react";
import { ApiError, api, errorMessage } from "../api";
import { Button } from "../components/ui/button";
import { Field, Input } from "../components/ui/input";
import { AlertTriangle } from "lucide-react";
import { cn } from "../lib/cn";

interface LoginPageProps {
  mode: "setup" | "login";
  publicApi: boolean;
}

function passwordScore(value: string): number {
  let score = 0;
  if (value.length >= 8) score += 1;
  if (value.length >= 12) score += 1;
  if (/[0-9]/.test(value) && /[a-zA-Z]/.test(value)) score += 1;
  if (/[^a-zA-Z0-9]/.test(value)) score += 1;
  return score;
}

const STRENGTH = [
  { label: "太短", className: "bg-danger" },
  { label: "偏弱", className: "bg-danger" },
  { label: "一般", className: "bg-warn" },
  { label: "不错", className: "bg-success" },
  { label: "很强", className: "bg-success" },
];

export default function LoginPage({ mode, publicApi }: LoginPageProps) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [reveal, setReveal] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  // The password was right but the account has 2FA on: ask for the code.
  const [needCode, setNeedCode] = useState(false);
  const [code, setCode] = useState("");
  const codeRef = useRef<HTMLInputElement>(null);

  const score = useMemo(() => passwordScore(password), [password]);
  const strength = STRENGTH[score];

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError("");
    if (mode === "setup" && password !== confirm) {
      setError("两次输入的密码不一致");
      return;
    }
    if (password.length < 8) {
      setError("密码至少 8 位");
      return;
    }
    setBusy(true);
    try {
      const body = needCode ? { username, password, code } : { username, password };
      await api(mode === "setup" ? "/api/auth/setup" : "/api/auth/login", { json: body });
      window.location.reload();
    } catch (err) {
      const detail = err instanceof ApiError && err.detail && typeof err.detail === "object" ? (err.detail as { code?: string }) : null;
      if (detail?.code === "TOTP_REQUIRED" || detail?.code === "TOTP_INVALID") {
        setNeedCode(true);
        window.setTimeout(() => codeRef.current?.focus(), 30);
      }
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid min-h-full lg:grid-cols-[1.05fr_1fr]">
      <section className="relative hidden overflow-hidden bg-[hsl(208_45%_10%)] p-12 text-white lg:flex lg:flex-col lg:justify-between">
        <div
          className="pointer-events-none absolute inset-0 opacity-90"
          style={{
            background:
              "radial-gradient(900px 520px at 8% 0%, hsl(199 85% 45% / 0.35), transparent 62%), radial-gradient(700px 420px at 92% 100%, hsl(262 60% 55% / 0.28), transparent 60%)",
          }}
        />
        <div className="relative">
          <div className="flex items-center gap-3">
            <span className="grid h-10 w-10 place-items-center rounded-xl bg-linear-to-br from-[hsl(199_85%_60%)] to-[hsl(262_65%_62%)] text-sm font-bold text-[hsl(208_45%_10%)]">
              TG
            </span>
            <div>
              <p className="text-sm font-semibold">TG Copy</p>
              <p className="text-xs text-white/60">Telegram 频道转发控制台</p>
            </div>
          </div>
        </div>

        <div className="relative max-w-md">
          <h1 className="text-3xl font-semibold leading-tight tracking-tight">
            把频道分组里的内容
            <br />
            稳定地搬到你的频道
          </h1>
          <p className="mt-4 text-sm leading-relaxed text-white/65">
            用 MTProto 用户会话实时监听，断线自动补偿；转发、复制、重传三种模式自动降级，保证不丢内容。
          </p>
          <ul className="mt-8 space-y-3 text-sm text-white/75">
            {[
              "实时事件 + 定时补偿，重启不丢消息",
              "相册按组投递，保留文案与封面",
              "失败自动重试，限流自动退避",
            ].map((item) => (
              <li key={item} className="flex items-start gap-2.5">
                <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-[hsl(199_85%_65%)]" aria-hidden />
                {item}
              </li>
            ))}
          </ul>
        </div>

        <p className="relative text-[11px] text-white/40">自托管 · 单容器部署 · 数据只存在你的服务器</p>
      </section>

      <section className="flex items-center justify-center px-5 py-10">
        <div className="w-full max-w-[400px] rounded-card border border-line bg-surface p-6 shadow-card sm:p-7">
          <div className="mb-6 lg:hidden">
            <span className="grid h-10 w-10 place-items-center rounded-xl bg-linear-to-br from-primary to-chart-4 text-sm font-bold text-primary-fg">
              TG
            </span>
          </div>
          <h2 className="text-xl font-semibold tracking-tight text-fg">
            {mode === "setup" ? "创建管理员账号" : "登录控制台"}
          </h2>
          <p className="mt-1.5 text-sm text-fg-muted">
            {mode === "setup" ? "首次启动，请设置一个用于登录本控制台的密码。" : "使用你在首次启动时设置的管理员账号。"}
          </p>

          {publicApi ? (
            <div className="mt-5 flex items-start gap-2 rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-[11px] leading-relaxed text-warn">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
              正在使用公共 Telegram api_id。它属于第三方应用，可能随时被限流或封禁，正式使用前请换成自己的。
            </div>
          ) : null}

          <form onSubmit={submit} className="mt-6 space-y-4">
            <Field label="用户名" htmlFor="username">
              <div className="relative">
                <User className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-subtle" aria-hidden />
                <Input
                  id="username"
                  className="pl-9"
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                  autoComplete="username"
                  autoFocus
                />
              </div>
            </Field>

            <Field
              label="密码"
              htmlFor="password"
              hint={mode === "setup" ? "至少 8 位，建议混合大小写、数字与符号。" : undefined}
            >
              <div className="relative">
                <Lock className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-subtle" aria-hidden />
                <Input
                  id="password"
                  className="pl-9 pr-10"
                  type={reveal ? "text" : "password"}
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder="至少 8 位"
                  autoComplete={mode === "setup" ? "new-password" : "current-password"}
                />
                <button
                  type="button"
                  onClick={() => setReveal((value) => !value)}
                  className="absolute right-2 top-1/2 grid h-7 w-7 -translate-y-1/2 place-items-center rounded-md text-fg-subtle hover:bg-surface-2 hover:text-fg"
                  aria-label={reveal ? "隐藏密码" : "显示密码"}
                >
                  {reveal ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>
              {mode === "setup" && password ? (
                <div className="mt-2 flex items-center gap-2">
                  <div className="flex flex-1 gap-1">
                    {[0, 1, 2, 3].map((index) => (
                      <span
                        key={index}
                        className={cn(
                          "h-1 flex-1 rounded-full transition-colors",
                          index < score ? strength.className : "bg-surface-3"
                        )}
                      />
                    ))}
                  </div>
                  <span className="text-[11px] text-fg-subtle">{strength.label}</span>
                </div>
              ) : null}
            </Field>

            {needCode ? (
              <Field
                label="两步验证码"
                htmlFor="code"
                hint="输入验证器 App 里的 6 位数字，或一个未用过的恢复码。"
              >
                <div className="relative">
                  <KeyRound className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-subtle" aria-hidden />
                  <Input
                    id="code"
                    ref={codeRef}
                    className="pl-9 tracking-[0.35em]"
                    value={code}
                    onChange={(event) => setCode(event.target.value.trim())}
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={16}
                    placeholder="123456"
                  />
                </div>
              </Field>
            ) : null}

            {mode === "setup" ? (
              <Field label="确认密码" htmlFor="confirm" error={confirm && confirm !== password ? "两次输入的密码不一致" : undefined}>
                <div className="relative">
                  <Lock className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-subtle" aria-hidden />
                  <Input
                    id="confirm"
                    className="pl-9"
                    type={reveal ? "text" : "password"}
                    value={confirm}
                    onChange={(event) => setConfirm(event.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </Field>
            ) : null}

            {error ? (
              <p role="alert" className="rounded-control border border-danger/30 bg-danger/10 px-3 py-2 text-xs text-danger">{error}</p>
            ) : null}

            <Button
              type="submit"
              variant="primary"
              size="lg"
              className="w-full"
              loading={busy}
              disabled={busy}
            >
              {mode === "setup" ? "创建并进入" : "登录"}
              {!busy ? <ArrowRight className="h-4 w-4" /> : null}
            </Button>
          </form>

          <p className="mt-6 text-center text-[11px] leading-relaxed text-fg-subtle">
            密码使用 argon2 哈希保存在本地数据库，不会离开这台服务器。
          </p>
        </div>
      </section>
    </div>
  );
}
