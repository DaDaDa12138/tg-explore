import type { MediaKind, Route as RouteModel, RouteFilter } from "../../types";

export const MODES = [
  { value: "forward", label: "转发", hint: "服务端直接转发，零带宽、最快；受「禁止转发」限制" },
  { value: "copy", label: "复制", hint: "以目标频道身份发送，不显示来源；同样受禁转发限制" },
  { value: "reupload", label: "重新上传", hint: "下载后重新上传，可绕过禁转发；耗带宽，>2GB 需 Premium" },
] as const;

export type Mode = (typeof MODES)[number]["value"];

export const MEDIA: { value: MediaKind; label: string }[] = [
  { value: "text", label: "纯文本" },
  { value: "photo", label: "图片" },
  { value: "video", label: "视频" },
  { value: "audio", label: "音频" },
  { value: "voice", label: "语音" },
  { value: "gif", label: "动图" },
  { value: "document", label: "文件" },
  { value: "link", label: "链接" },
];

/** What the advert filter would drop in the last deliveries of one route. */
export interface SpamPreview {
  sampled: number;
  dropped: number;
  kept: number;
  threshold: number;
  enabled: boolean;
  examples: {
    dropped: { msg_id: number; score: number; label: string; text: string }[];
    kept: { msg_id: number; score: number; text: string }[];
  };
}

export interface FormState {
  scope: "folder" | "source";
  folderId: number | "";
  sourceId: number | "";
  destinationId: number | "";
  mode: Mode;
  autoReupload: boolean;
  attribution: boolean;
  dedupe: boolean;
  includeComments: boolean;
  keywords: string;
  blocked: string;
  mediaTypes: MediaKind[];
  requireMedia: boolean;
  minMb: string;
  maxMb: string;
  minVideoPx: string;
  minVideoMb: string;
  maxVideoMb: string;
  maxThreadGb: string;
  regex: string;
  blockAds: boolean;
  adScore: string;
  adOff: string;
  adAllowDomains: string;
  prefix: string;
  suffix: string;
  silent: boolean;
}

export const EMPTY_FORM: FormState = {
  scope: "folder",
  folderId: "",
  sourceId: "",
  destinationId: "",
  mode: "forward",
  autoReupload: true,
  attribution: true,
  dedupe: true,
  includeComments: false,
  keywords: "",
  blocked: "",
  mediaTypes: [],
  requireMedia: false,
  minMb: "",
  maxMb: "",
  minVideoPx: "",
  minVideoMb: "",
  maxVideoMb: "",
  maxThreadGb: "",
  regex: "",
  blockAds: true,
  adScore: "4",
  adOff: "",
  adAllowDomains: "",
  prefix: "",
  suffix: "",
  silent: false,
};

export function splitList(value: string) {
  return value
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export function mbToBytes(value: string) {
  const number = Number(value);
  if (!value.trim() || Number.isNaN(number) || number <= 0) return null;
  return Math.round(number * 1024 * 1024);
}

export function bytesToMb(value: unknown) {
  if (typeof value !== "number" || !value) return "";
  return String(Math.round((value / (1024 * 1024)) * 10) / 10);
}

export function gbToBytes(value: string) {
  const number = Number(value);
  if (!value.trim() || Number.isNaN(number) || number <= 0) return null;
  return Math.round(number * 1024 * 1024 * 1024);
}

export function bytesToGb(value: unknown) {
  if (typeof value !== "number" || !value) return "";
  return String(Math.round((value / (1024 * 1024 * 1024)) * 10) / 10);
}

export function videoFloorLabel(filter: RouteFilter | null | undefined) {
  const px = Number(filter?.min_video_short_side ?? 0);
  const bytes = Number(filter?.min_video_bytes ?? 0);
  const cap = Number(filter?.max_video_bytes ?? 0);
  if (!px && !bytes && !cap) return null;
  const parts: string[] = [];
  if (px) parts.push("短边 " + px + "px 起");
  if (bytes) parts.push(Math.round((bytes / (1024 * 1024)) * 10) / 10 + " MB 起");
  if (cap) parts.push("单个不超过 " + Math.round((cap / (1024 * 1024)) * 10) / 10 + " MB");
  return parts.join(" · ");
}

export function formFromRoute(route: RouteModel): FormState {
  const filter = route.filter_json ?? {};
  const transform = route.transform_json ?? {};
  return {
    scope: route.folder ? "folder" : "source",
    folderId: route.folder?.folder_id ?? "",
    sourceId: route.source?.id ?? "",
    destinationId: route.destination.id,
    mode: route.mode,
    autoReupload: route.auto_reupload,
    attribution: route.attribution,
    dedupe: route.dedupe,
    includeComments: route.include_comments,
    keywords: (filter.keywords ?? []).join(", "),
    blocked: (filter.blocked_keywords ?? []).join(", "),
    mediaTypes: filter.media_types ?? [],
    requireMedia: Boolean(filter.require_media),
    minMb: bytesToMb(filter.min_bytes),
    maxMb: bytesToMb(filter.max_bytes),
    minVideoPx: filter.min_video_short_side ? String(filter.min_video_short_side) : "",
    minVideoMb: bytesToMb(filter.min_video_bytes),
    maxVideoMb: bytesToMb(filter.max_video_bytes),
    maxThreadGb: bytesToGb(filter.max_thread_bytes),
    regex: filter.regex ?? "",
    blockAds: filter.block_ads !== false,
    adScore: String(filter.ad_score ?? 4),
    adOff: (filter.ad_off ?? []).join(", "),
    adAllowDomains: (filter.ad_allow_domains ?? []).join(", "),
    prefix: transform.prefix ?? "",
    suffix: transform.suffix ?? "",
    silent: Boolean(transform.silent),
  };
}

/** "source → destination", used where a rule needs a name in a sentence. */
export function routeLabel(route: RouteModel) {
  const from = route.folder ? route.folder.title : route.source?.title ?? "单频道";
  return `${from} → ${route.destination.title}`;
}
