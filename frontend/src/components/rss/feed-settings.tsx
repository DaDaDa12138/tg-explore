import { fmtBytes } from "../../lib/format";
import type { RssSubscription } from "../../types";
import { Field, Input, Textarea } from "../ui/input";
import { Switch } from "../ui/switch";
import type { Draft } from "./shared";

/** Switches and numeric limits for one subscription; saving happens in the panel. */
export function RssFeedSettings({
  draft,
  data,
  limitMb,
  patch,
}: {
  draft: Draft;
  data: RssSubscription;
  limitMb: number;
  patch: (values: Partial<Draft>) => void;
}) {
  return (
    <>
      <div className="space-y-3 rounded-control border border-line bg-surface-2/30 px-3 py-2">
        <Switch
          checked={draft.enabled}
          onChange={(value) => patch({ enabled: value })}
          label="启用订阅"
          description="关闭后订阅地址立刻返回 404，条目仍保留在数据库里，重新打开即可恢复"
        />
        <Switch
          checked={draft.includeMedia}
          onChange={(value) => patch({ includeMedia: value })}
          label="附带媒体下载"
          description={
            data.original_days
              ? "原图会先存到本机（保留 " + data.original_days + " 天），阅读器随时能取；视频不落盘，按需从 Telegram 流式读取"
              : "阅读器可以按需下载原图/视频（支持 Range 断点续传），流量从 Telegram 实时读取，不额外占用磁盘"
          }
        />
        <Switch
          checked={draft.blockAds}
          onChange={(value) => patch({ blockAds: value })}
          label="过滤广告帖"
          description="命中博彩/引流话术的帖子不写入订阅（与转发规则的广告过滤相互独立）"
        />
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="标题" hint="留空则用频道名自动生成">
          <Input value={draft.title} maxLength={255} onChange={(event) => patch({ title: event.target.value })} />
        </Field>
        <Field label="语言" hint="RSS 的 language 字段，例如 zh-cn、en">
          <Input value={draft.language} maxLength={16} onChange={(event) => patch({ language: event.target.value })} />
        </Field>
        <Field
          label="最多条目"
          hint={"订阅窗口的条数（1–1000）；条目本身按 " + (data.retention_days ?? 30) + " 天保留，滚出窗口的旧条目仍可用 ?before= 回补"}
        >
          <Input
            type="number"
            min={1}
            max={1000}
            value={draft.maxItems}
            onChange={(event) => patch({ maxItems: event.target.value })}
          />
        </Field>
        <Field
          label="单个附件上限（MB）"
          hint={"超过上限的附件不提供下载，正文照常输出；服务器上限 " + Math.floor(limitMb) + " MB"}
        >
          <Input
            type="number"
            min={0}
            max={Math.floor(limitMb)}
            step={1}
            value={draft.mediaMb}
            onChange={(event) => patch({ mediaMb: event.target.value })}
          />
        </Field>
      </div>

      <Field
        label="描述"
        hint={"当前单个附件上限 " + fmtBytes(Math.min(data.media_max_bytes, data.media_max_bytes_limit))}
      >
        <Textarea
          rows={2}
          maxLength={1024}
          value={draft.description}
          onChange={(event) => patch({ description: event.target.value })}
        />
      </Field>
    </>
  );
}
