import { ScanSearch } from "lucide-react";
import { Button } from "../ui/button";
import { Dialog } from "../ui/dialog";
import { Field, Input, Select, Textarea } from "../ui/input";
import { Switch } from "../ui/switch";
import { Tabs } from "../ui/tabs";
import { cn } from "../../lib/cn";
import type { Destination, FolderInfo, Route as RouteModel } from "../../types";
import { MEDIA, MODES, type FormState, type SpamPreview } from "./shared";

export type RouteFormTab = "basic" | "filter" | "transform";

interface Props {
  open: boolean;
  editing: RouteModel | null;
  form: FormState;
  patchForm: (patch: Partial<FormState>) => void;
  tab: RouteFormTab;
  onTabChange: (tab: RouteFormTab) => void;
  error: string;
  busy: boolean;
  canSubmit: boolean;
  blockReason: string;
  folders: FolderInfo[] | undefined;
  sources: { id: number; title: string }[];
  destinations: Destination[] | undefined;
  duplicate: RouteModel | null;
  accountConnected: boolean;
  preview: SpamPreview | null;
  previewing: boolean;
  onPreview: () => void;
  onSubmit: () => void;
  onClose: () => void;
}

export function RouteFormDialog({
  open,
  editing,
  form,
  patchForm,
  tab,
  onTabChange,
  error,
  busy,
  canSubmit,
  blockReason,
  folders,
  sources,
  destinations,
  duplicate,
  accountConnected,
  preview,
  previewing,
  onPreview,
  onSubmit,
  onClose,
}: Props) {
  return (
    <Dialog
      open={open}
      onClose={onClose}
      title={editing ? `编辑规则 #${editing.id}` : "新建转发规则"}
      description="同一来源到同一目标只能有一条规则"
      size="lg"
      footer={
        <>
          {blockReason ? <span className="mr-auto text-xs text-fg-muted">{blockReason}</span> : null}
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button onClick={onSubmit} loading={busy} disabled={!canSubmit}>
            {editing ? "保存" : "创建"}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        {error ? (
          <p className="rounded-control border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">{error}</p>
        ) : null}

        <Tabs
          items={[
            { value: "basic", label: "范围与目标" },
            { value: "filter", label: "内容过滤" },
            { value: "transform", label: "文案与署名" },
          ]}
          value={tab}
          onChange={(value) => onTabChange(value as RouteFormTab)}
          variant="segmented"
        />

        {tab === "basic" ? (
          <div className="space-y-4">
            <div className="space-y-2">
              <p className="text-xs font-medium text-fg-muted">来源</p>
              <div className="flex gap-2">
                {(
                  [
                    { value: "folder", label: "整个分组" },
                    { value: "source", label: "单个频道" },
                  ] as const
                ).map((item) => (
                  <Button
                    key={item.value}
                    size="sm"
                    variant={form.scope === item.value ? "primary" : "secondary"}
                    onClick={() => patchForm({ scope: item.value })}
                  >
                    {item.label}
                  </Button>
                ))}
              </div>
              {form.scope === "folder" ? (
                <Select value={form.folderId} onChange={(event) => patchForm({ folderId: event.target.value ? Number(event.target.value) : "" })}>
                  <option value="">选择分组…</option>
                  {(folders ?? []).map((item) => (
                    <option key={item.folder_id} value={item.folder_id}>
                      {item.title}（{item.peer_count} 个频道）
                    </option>
                  ))}
                </Select>
              ) : (
                <Select value={form.sourceId} onChange={(event) => patchForm({ sourceId: event.target.value ? Number(event.target.value) : "" })}>
                  <option value="">选择频道…</option>
                  {sources.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.title}
                    </option>
                  ))}
                </Select>
              )}
            </div>

            <Field label="目标频道" hint="只有你拥有发帖权限的频道才会出现在这里">
              <Select
                value={form.destinationId}
                onChange={(event) => patchForm({ destinationId: event.target.value ? Number(event.target.value) : "" })}
              >
                <option value="">选择目标…</option>
                {(destinations ?? []).map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.title}
                    {item.can_post ? "" : "（无发帖权限）"}
                    {item.slowmode_seconds ? `（慢速模式 ${item.slowmode_seconds}s）` : ""}
                  </option>
                ))}
              </Select>
            </Field>

            <div className="space-y-2">
              <p className="text-xs font-medium text-fg-muted">投递方式</p>
              <div className="grid gap-1.5">
                {MODES.map((item) => (
                  <label
                    key={item.value}
                    className={cn(
                      "flex cursor-pointer gap-2 rounded-control border px-3 py-2 text-xs transition",
                      form.mode === item.value
                        ? "border-primary/60 bg-primary-soft/40"
                        : "border-line hover:border-line-strong"
                    )}
                  >
                    <input
                      type="radio"
                      className="mt-0.5 accent-[hsl(var(--primary))]"
                      checked={form.mode === item.value}
                      onChange={() => patchForm({ mode: item.value })}
                    />
                    <span>
                      <span className="block font-medium text-fg">{item.label}</span>
                      <span className="block text-[11px] text-fg-muted">{item.hint}</span>
                    </span>
                  </label>
                ))}
              </div>
            </div>

            <div className="space-y-3 rounded-control border border-line bg-surface-2/30 px-3 py-2">
              <Switch
                checked={form.autoReupload}
                onChange={(value) => patchForm({ autoReupload: value })}
                label="遇到禁止转发的频道时自动降级为重新上传"
                description="关闭后此类消息会标记为失败，可在投递记录中手动重试"
              />
              <Switch
                checked={form.attribution}
                onChange={(value) => patchForm({ attribution: value })}
                label="标注来源频道"
                description="在复制/重新上传的消息末尾追加「📎 来源：频道名」，可点击跳到原帖；转发模式本身自带来源"
              />
              <Switch
                checked={form.dedupe}
                onChange={(value) => patchForm({ dedupe: value })}
                label="跨频道去重"
                description="同一份内容（相同文件或相同文字）已在任一目标投递过时跳过"
              />
              <Switch
                checked={form.includeComments}
                onChange={(value) => patchForm({ includeComments: value })}
                label="连同评论区一起转发"
                description="适用于「频道只发预告、正文在评论区」的频道：把帖子正文与它评论区里的媒体按顺序整组发到目标频道，一条帖子发完才发下一条；评论区的纯文字回复会被丢弃，只转发图片、视频与文件"
              />
            </div>
          </div>
        ) : null}

        {tab === "filter" ? (
          <div className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="包含关键词" hint="逗号分隔，任一命中即转发；留空表示不限制">
                <Input value={form.keywords} placeholder="例如：发布, 更新" onChange={(event) => patchForm({ keywords: event.target.value })} />
              </Field>
              <Field label="屏蔽关键词" hint="命中任意一个就跳过">
                <Input value={form.blocked} placeholder="例如：广告, 抽奖" onChange={(event) => patchForm({ blocked: event.target.value })} />
              </Field>
            </div>

            <div className="space-y-1.5">
              <p className="text-xs font-medium text-fg-muted">只转发这些内容类型</p>
              <div className="flex flex-wrap gap-1.5">
                {MEDIA.map((item) => {
                  const active = form.mediaTypes.includes(item.value);
                  return (
                    <button
                      key={item.value}
                      type="button"
                      onClick={() =>
                        patchForm({
                          mediaTypes: active
                            ? form.mediaTypes.filter((kind) => kind !== item.value)
                            : [...form.mediaTypes, item.value],
                        })
                      }
                      className={cn(
                        "rounded-full border px-2.5 py-1 text-[11px] transition",
                        active
                          ? "border-primary/50 bg-primary/10 text-primary"
                          : "border-line text-fg-muted hover:border-line-strong hover:text-fg"
                      )}
                    >
                      {item.label}
                    </button>
                  );
                })}
              </div>
              <p className="text-[11px] text-fg-subtle">都不选表示不限类型。</p>
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="最小文件（MB）" hint="小于该体积的媒体会被跳过">
                <Input value={form.minMb} inputMode="decimal" placeholder="例如 1" onChange={(event) => patchForm({ minMb: event.target.value })} />
              </Field>
              <Field label="最大文件（MB）" hint="超过该体积的媒体会被跳过">
                <Input value={form.maxMb} inputMode="decimal" placeholder="例如 500" onChange={(event) => patchForm({ maxMb: event.target.value })} />
              </Field>
            </div>

            <div className="space-y-2.5 rounded-control border border-line bg-surface-2/40 px-3 py-2.5">
              <div>
                <p className="text-sm font-medium text-fg">视频质量下限</p>
                <p className="text-[11px] text-fg-subtle">
                  帖子里所有视频都低于门槛时整帖跳过（正文常挂在封面图上，只丢视频会发出「有番号没片」的空帖）；只要有一条视频过关，就只丢不合格的那几条。评论区里的视频按同一门槛逐条过滤。留空表示不限制，尺寸或体积读不到时放行。
                </p>
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="最小分辨率（短边 px）" hint="竖屏 720×1280 的短边是 720">
                  <Input
                    value={form.minVideoPx}
                    inputMode="numeric"
                    placeholder="例如 720"
                    onChange={(event) => patchForm({ minVideoPx: event.target.value })}
                  />
                </Field>
                <Field label="最小视频体积（MB）" hint="小视频通常是预告或低清片段">
                  <Input
                    value={form.minVideoMb}
                    inputMode="decimal"
                    placeholder="例如 10"
                    onChange={(event) => patchForm({ minVideoMb: event.target.value })}
                  />
                </Field>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {[480, 720, 1080].map((px) => (
                  <button
                    key={px}
                    type="button"
                    className="rounded-full border border-line px-2 py-0.5 text-[11px] text-fg-muted transition hover:border-line-strong hover:text-fg"
                    onClick={() => patchForm({ minVideoPx: String(px) })}
                  >
                    {px}p
                  </button>
                ))}
                {[5, 10, 20].map((mb) => (
                  <button
                    key={mb}
                    type="button"
                    className="rounded-full border border-line px-2 py-0.5 text-[11px] text-fg-muted transition hover:border-line-strong hover:text-fg"
                    onClick={() => patchForm({ minVideoMb: String(mb) })}
                  >
                    {mb} MB
                  </button>
                ))}
                <button
                  type="button"
                  className="rounded-full border border-line px-2 py-0.5 text-[11px] text-fg-muted transition hover:border-line-strong hover:text-fg"
                  onClick={() => patchForm({ minVideoPx: "", minVideoMb: "" })}
                >
                  不限
                </button>
              </div>
            </div>

            <div className="space-y-2.5 rounded-control border border-line bg-surface-2/40 px-3 py-2.5">
              <div>
                <p className="text-sm font-medium text-fg">流量上限</p>
                <p className="text-[11px] text-fg-subtle">
                  评论区的帖子可能带着几百 GB 的视频，而「禁止转发」的频道只能下载再上传，等于双向计费。单个视频超过上限就跳过；一个帖子（含评论区）累计过线后，剩下的部分不再转发。只有真正走网络的字节才计数，能直接转发的部分不占额度。留空表示不限制。
                </p>
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="单个视频上限（MB）" hint="超过就跳过，这是最直接压流量的一项">
                  <Input
                    value={form.maxVideoMb}
                    inputMode="decimal"
                    placeholder="例如 200"
                    onChange={(event) => patchForm({ maxVideoMb: event.target.value })}
                  />
                </Field>
                <Field label="单帖流量上限（GB）" hint="含评论区，到顶后这个帖子剩下的不再发">
                  <Input
                    value={form.maxThreadGb}
                    inputMode="decimal"
                    placeholder="例如 5"
                    onChange={(event) => patchForm({ maxThreadGb: event.target.value })}
                  />
                </Field>
              </div>
            </div>

            <Field label="正文正则" hint="高级用法：只转发匹配该正则的消息（不区分大小写）">
              <Input value={form.regex} placeholder="例如 ^【(公告|更新)】" onChange={(event) => patchForm({ regex: event.target.value })} />
            </Field>

            <Switch
              checked={form.requireMedia}
              onChange={(value) => patchForm({ requireMedia: value })}
              label="只要带媒体的消息"
              description="纯文本与纯链接消息会被跳过"
            />

            <div className="space-y-2 rounded-control border border-line bg-surface-2/40 px-3 py-2.5">
              <Switch
                checked={form.blockAds}
                onChange={(value) => patchForm({ blockAds: value })}
                label="拦截广告营销信息"
                description="博彩镜像、多域名刷屏、只有频道链接、引流话术会被跳过，并记入投递记录"
              />
              {form.blockAds ? (
                <>
                  <Field label="判定阈值（3–8）" hint="分数达到阈值才拦；3 最严，8 最松，默认 4">
                    <Input
                      value={form.adScore}
                      inputMode="numeric"
                      placeholder="4"
                      onChange={(event) => patchForm({ adScore: event.target.value })}
                    />
                  </Field>
                  <Field
                    label="关闭的广告规则"
                    hint="逗号分隔，例如 tool, paid, game；规则名见投递记录或 /debug/spam 的 rules"
                  >
                    <Input
                      value={form.adOff}
                      placeholder="tool, paid"
                      onChange={(event) => patchForm({ adOff: event.target.value })}
                    />
                  </Field>
                  <Field
                    label="广告域名白名单"
                    hint="逗号分隔；这些域名不再计入多域名与已知广告域名"
                  >
                    <Input
                      value={form.adAllowDomains}
                      placeholder="example.com, mybrand.cn"
                      onChange={(event) => patchForm({ adAllowDomains: event.target.value })}
                    />
                  </Field>
                </>
              ) : null}
              {editing ? (
                <Button variant="ghost" size="sm" icon={ScanSearch} loading={previewing} onClick={onPreview}>
                  用最近 30 条试跑
                </Button>
              ) : (
                <p className="text-[11px] text-fg-subtle">规则创建后可以在这里试跑，确认不会误伤再启用。</p>
              )}
              {preview ? (
                <div className="space-y-2 border-t border-line/60 pt-2 text-[11px]">
                  <p className="text-fg-muted">
                    最近 {preview.sampled} 条里会拦掉{" "}
                    <span className="font-medium text-fg">{preview.dropped}</span> 条（阈值 {preview.threshold} 分）
                    {preview.enabled ? "" : "；这条规则当前关闭了拦截"}
                  </p>
                  {preview.examples.dropped.length ? (
                    <ul className="space-y-1.5">
                      {preview.examples.dropped.map((item) => (
                        <li key={item.msg_id} className="rounded-sm border border-line/60 bg-surface px-2 py-1.5">
                          <span className="mr-1.5 text-[10px] font-medium text-warn">
                            {item.label} · {item.score} 分
                          </span>
                          <span className="text-fg-muted">{item.text || "（无文字）"}</span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-fg-subtle">这条规则最近的消息里没有广告。</p>
                  )}
                </div>
              ) : null}
            </div>
          </div>
        ) : null}

        {tab === "transform" ? (
          <div className="space-y-4">
            <Field
              label="追加前缀"
              hint="支持占位符：{source} 频道名、{source_username} 用户名、{date} 日期、{time} 时间、{msg_id} 消息 ID、{msg_link} 原帖链接、{size} 视频体积、{duration} 视频时长、{resolution} 分辨率（后三个只在视频帖里有值，其余留空，整行会被去掉）"
            >
              <Textarea
                rows={2}
                value={form.prefix}
                placeholder="例如：【{source}】"
                onChange={(event) => patchForm({ prefix: event.target.value })}
              />
            </Field>
            <Field label="追加后缀" hint="占位符同上，可以换行；例如视频标注用 📦 {size} · ⏱ {duration}">
              <Textarea
                rows={2}
                value={form.suffix}
                placeholder="例如：— 来自 {source}"
                onChange={(event) => patchForm({ suffix: event.target.value })}
              />
            </Field>
            <Switch
              checked={form.silent}
              onChange={(value) => patchForm({ silent: value })}
              label="静默发送"
              description="投递到目标频道时不触发通知铃声"
            />
            <div className="rounded-control border border-line bg-surface-2/40 px-3 py-2 text-[11px] leading-relaxed text-fg-muted">
              前缀会加在正文最前面、后缀加在正文最后面；如果正文太长超过 Telegram 的字数上限，署名会被自动省略，不会导致投递失败。
              写了前缀或后缀的规则会用「复制」而不是「转发」投递，因为转发只能带走原文、带不走这里的文案。
            </div>
          </div>
        ) : null}

        {duplicate ? (
          <div className="rounded-control border border-warn/40 bg-warn/5 px-3 py-2 text-xs leading-relaxed text-warn">
            这个来源到「{duplicate.destination.title}」已经有规则 #{duplicate.id}（
            {MODES.find((item) => item.value === duplicate.mode)?.label}
            ，{duplicate.enabled ? "运行中" : "已停用"}）。请直接在列表里编辑它——再建一条会让每条消息被投递两次。
          </div>
        ) : null}

        {!accountConnected ? <p className="text-[11px] text-warn">账号未连接，规则会在账号恢复后生效。</p> : null}
      </div>
    </Dialog>
  );
}
