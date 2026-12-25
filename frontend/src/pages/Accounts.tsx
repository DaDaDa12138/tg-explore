import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { LogIn, UserRound } from "lucide-react";
import { api, errorMessage } from "../api";
import { useAccount } from "../providers/account-provider";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { ConfirmDialog, Drawer } from "../components/ui/dialog";
import { useClearUrlState, useUrlPatch, useUrlState } from "../lib/use-url-state";
import { EmptyState, Spinner } from "../components/ui/feedback";
import { PageHeader } from "../components/ui/page-header";
import { toast } from "../components/ui/toast";
import { AccountCard } from "./accounts/account-card";
import { LoginDrawer } from "./accounts/login-drawer";
import { SOURCE_ISSUE_CATEGORIES, SourceIssuesPanel } from "./accounts/source-issues-panel";
import type { Account, HideUnreadableResult, SensitiveContentResult, SourceIssueCategory } from "../types";

export default function AccountsPage() {
  const { accounts, selectedId, select, loading } = useAccount();
  const queryClient = useQueryClient();
  const [loginOpen, setLoginOpen] = useState(false);
  const [confirm, setConfirm] = useState<Account | null>(null);

  // Deep links: ?account=ID selects the account; ?issues=<category> opens the
  // read-issue workbench for it. Everything inside the drawer is URL state too,
  // so a filtered list survives reload and can be shared.
  const [accountParam, setAccountParam] = useUrlState("account");
  const [issuesParam] = useUrlState("issues");
  const patchUrl = useUrlPatch();
  const clearIssueParams = useClearUrlState(["issues", "iq", "ifolder", "ireason", "ipage"]);
  const accountParamId = accountParam ? Number(accountParam) : undefined;
  const accountParamValid =
    accountParamId !== undefined &&
    Number.isInteger(accountParamId) &&
    accounts.some((item) => item.id === accountParamId);
  const accountParamInvalid = Boolean(accountParam) && !loading && accounts.length > 0 && !accountParamValid;
  const drawerAccountId = accountParamValid ? accountParamId : selectedId;
  const drawerAccount = drawerAccountId ? accounts.find((item) => item.id === drawerAccountId) : undefined;
  const issuesCategory: SourceIssueCategory = SOURCE_ISSUE_CATEGORIES.includes(issuesParam as SourceIssueCategory)
    ? (issuesParam as SourceIssueCategory)
    : "active";
  const drawerOpen = Boolean(issuesParam) && !accountParamInvalid && Boolean(drawerAccount);

  useEffect(() => {
    if (accountParamValid && accountParamId !== undefined && accountParamId !== selectedId) {
      select(accountParamId);
    }
  }, [accountParamValid, accountParamId, selectedId, select]);

  async function reconnect(id: number) {
    try {
      await api(`/api/accounts/${id}/reconnect`, { method: "POST" });
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      toast.success("已触发重连");
    } catch (err) {
      toast.error("重连失败", { description: errorMessage(err) });
    }
  }

  async function enableSensitive(id: number) {
    try {
      const result = await api<SensitiveContentResult>(`/api/accounts/${id}/sensitive-content`, {
        method: "POST",
      });
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      await queryClient.invalidateQueries({ queryKey: ["sources"] });
      await queryClient.invalidateQueries({ queryKey: ["folders"] });
      toast.success("已开启敏感内容", {
        description: result.cleared ? `${result.cleared} 个频道将重新探测` : "稍后会自动重新读取",
      });
    } catch (err) {
      toast.error("开启失败", { description: errorMessage(err) });
    }
  }

  async function togglePause(account: Account) {
    const next = !account.paused;
    try {
      await api(`/api/accounts/${account.id}/${next ? "pause" : "resume"}`, { method: "POST" });
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      toast.success(next ? "账号已暂停" : "账号已恢复");
    } catch (err) {
      toast.error(next ? "暂停失败" : "恢复失败", { description: errorMessage(err) });
    }
  }

  async function hideUnreadable(id: number) {
    try {
      const result = await api<HideUnreadableResult>("/api/sources/hide-unreadable", {
        json: { account_id: id },
      });
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      await queryClient.invalidateQueries({ queryKey: ["sources"] });
      await queryClient.invalidateQueries({ queryKey: ["folders"] });
      toast.success(`已隐藏 ${result.hidden} 个频道`, {
        description: "没有删除任何数据；在频道列表里重新启用就会回到探测队列",
      });
    } catch (err) {
      toast.error("隐藏失败", { description: errorMessage(err) });
    }
  }

  async function remove(account: Account) {
    try {
      await api(`/api/accounts/${account.id}`, { method: "DELETE" });
      await queryClient.invalidateQueries({ queryKey: ["accounts"] });
      toast.success("账号已移除");
    } catch (err) {
      toast.error("移除失败", { description: errorMessage(err) });
    } finally {
      setConfirm(null);
    }
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="Telegram 账号"
        description="会话以 Fernet 加密保存在本地数据库；请只登录自己的账号"
        actions={
          <Button icon={LogIn} onClick={() => setLoginOpen(true)}>
            添加账号
          </Button>
        }
      />

      {loading ? (
        <div className="flex items-center gap-2 text-sm text-fg-muted">
          <Spinner /> 加载账号…
        </div>
      ) : !accounts.length ? (
        <Card>
          <EmptyState
            icon={UserRound}
            title="尚未绑定账号"
            description="用二维码或手机号登录你的 Telegram 账号（支持两步验证）。"
            action={
              <Button size="sm" icon={LogIn} onClick={() => setLoginOpen(true)}>
                添加账号
              </Button>
            }
          />
        </Card>
      ) : (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {accounts.map((account) => (
            <AccountCard
              key={account.id}
              account={account}
              active={account.id === selectedId}
              onSelect={() => {
                if (accountParam) setAccountParam("");
                select(account.id);
              }}
              onReconnect={() => void reconnect(account.id)}
              onEnableSensitive={() => void enableSensitive(account.id)}
              onHideUnreadable={() => void hideUnreadable(account.id)}
              onTogglePause={() => void togglePause(account)}
              pauseBusy={false}
              onRelogin={() => setLoginOpen(true)}
              onRemove={() => setConfirm(account)}
            />
          ))}
        </div>
      )}

      {accountParamInvalid ? (
        <div
          role="status"
          className="rounded-control border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          链接中的账号 #{accountParam} 不存在或已移除，请从下面选择一个账号。
        </div>
      ) : null}

      <Drawer
        open={drawerOpen}
        onClose={() => {
          clearIssueParams();
        }}
        width="lg"
        title={drawerAccount ? `读取异常 · ${drawerAccount.display_name || drawerAccount.phone}` : "读取异常"}
        description="按来源查看最近记录的读取结果；点击行内链接进入频道、规则或投递记录。"
      >
        {drawerAccount ? (
          <SourceIssuesPanel
            account={drawerAccount}
            category={issuesCategory}
            onCategoryChange={(next) => patchUrl({ issues: next, ipage: "" })}
          />
        ) : null}
      </Drawer>

      <LoginDrawer open={loginOpen} onClose={() => setLoginOpen(false)} />

      <ConfirmDialog
        open={Boolean(confirm)}
        onClose={() => setConfirm(null)}
        onConfirm={() => (confirm ? void remove(confirm) : undefined)}
        title="移除这个账号？"
        description={
          confirm
            ? `账号 ${confirm.display_name || confirm.phone} 的会话、分组与转发规则都会一并删除，已投递的消息不受影响。`
            : undefined
        }
        confirmText="移除"
      />
    </div>
  );
}
