import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { TriangleAlert } from "lucide-react";
import { api, errorMessage } from "../../api";
import { fmtBytes } from "../../lib/format";
import { Button } from "../../components/ui/button";
import { Dialog } from "../../components/ui/dialog";
import { Field, Input, Select } from "../../components/ui/input";
import { toast } from "../../components/ui/toast";
import type { CalibrateResult, TrafficDirection, TrafficOverview, TrafficSettingsResult } from "../../types";

export function QuotaDialog({
  open,
  onClose,
  data,
}: {
  open: boolean;
  onClose: () => void;
  data: TrafficOverview;
}) {
  const client = useQueryClient();
  const [quotaGb, setQuotaGb] = useState("");
  const [direction, setDirection] = useState<TrafficDirection>("up");
  const [resetDay, setResetDay] = useState("1");

  // Seed from the server each time the dialog opens, so a cancelled edit is dropped.
  useEffect(() => {
    if (!open) return;
    setQuotaGb(data.quota.bytes ? String(Math.round((data.quota.bytes / 1024 ** 3) * 100) / 100) : "");
    setDirection(data.quota.direction);
    setResetDay(String(data.cycle.reset_day));
  }, [open, data]);

  const save = useMutation({
    mutationFn: () =>
      api<TrafficSettingsResult>("/api/traffic/settings", {
        method: "PUT",
        json: {
          quota_gb: Number(quotaGb) || 0,
          quota_direction: direction,
          reset_day: Math.min(31, Math.max(1, Number(resetDay) || 1)),
        },
      }),
    onSuccess: async () => {
      onClose();
      await client.invalidateQueries({ queryKey: ["traffic"] });
      toast.success("配额已保存");
    },
    onError: (error) => toast.error("保存失败", { description: errorMessage(error) }),
  });

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="配额与计费周期"
      description="按云厂商面板填写：额度、计费方向、每月重置日期。"
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button loading={save.isPending} onClick={() => save.mutate()}>
            保存
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <Field label="月流量额度（GB）" hint="填 0 表示不设配额，只统计">
          <Input
            type="number"
            min={0}
            step="0.1"
            value={quotaGb}
            onChange={(event) => setQuotaGb(event.target.value)}
            placeholder="例如 1000"
          />
        </Field>
        <Field label="计费方向" hint="多数 VPS 只计出站；不确定就看厂商面板的用量口径">
          <Select value={direction} onChange={(event) => setDirection(event.target.value as TrafficDirection)}>
            <option value="up">出站（上传）</option>
            <option value="down">入站（下载）</option>
            <option value="total">出站 + 入站</option>
          </Select>
        </Field>
        <Field label="每月重置日" hint="短月按当月最后一天算；改动会让本周期重新开始">
          <Input
            type="number"
            min={1}
            max={31}
            value={resetDay}
            onChange={(event) => setResetDay(event.target.value)}
          />
        </Field>
      </div>
    </Dialog>
  );
}

export function CalibrateDialog({
  open,
  onClose,
  host,
}: {
  open: boolean;
  onClose: () => void;
  host: TrafficOverview["host"];
}) {
  const client = useQueryClient();
  const [hostGb, setHostGb] = useState("");

  useEffect(() => {
    if (open) setHostGb("");
  }, [open]);

  const calibrate = useMutation({
    mutationFn: () =>
      api<CalibrateResult>("/api/traffic/calibrate", {
        method: "POST",
        json: { host_total_gb: Number(hostGb) || 0 },
      }),
    onSuccess: async (payload) => {
      onClose();
      await client.invalidateQueries({ queryKey: ["traffic"] });
      toast.success("已按面板数值校准", {
        description: "本周期按 " + fmtBytes(payload.target) + " 计，样本 " + fmtBytes(payload.measured),
      });
    },
    onError: (error) => toast.error("校准失败", { description: errorMessage(error) }),
  });

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="按厂商面板校准"
      description="填厂商面板显示的本周期用量，差值记作本周期偏移。"
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button loading={calibrate.isPending} disabled={!host.available} onClick={() => calibrate.mutate()}>
            校准
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        {!host.available ? (
          <p className="flex items-start gap-2 rounded-control bg-warn/10 px-3 py-2 text-xs text-warn">
            <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
            还没有宿主机样本，先安装采集脚本再校准。
          </p>
        ) : null}
        <Field label="面板显示的本周期用量（GB）" hint={"当前宿主机实测 " + fmtBytes(host.cycle.measured)}>
          <Input
            type="number"
            min={0}
            step="0.01"
            value={hostGb}
            onChange={(event) => setHostGb(event.target.value)}
            placeholder="例如 412.5"
          />
        </Field>
      </div>
    </Dialog>
  );
}
