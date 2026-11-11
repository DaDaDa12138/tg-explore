import type { Tone } from "../../components/ui/badge";
import type { DiskCategory, TrafficDirection } from "../../types";

export const RANGES = [
  { value: "1", label: "24 小时" },
  { value: "7", label: "7 天" },
  { value: "30", label: "30 天" },
];

export const DISK_LABEL: Record<DiskCategory["key"], string> = {
  database: "数据库",
  backups: "数据库备份",
  thumbs: "缩略图",
  media: "临时媒体",
  rss: "RSS 媒体仓库",
  logs: "运行日志",
  other: "其它文件",
};

export const DISK_NOTE: Record<DiskCategory["key"], string> = {
  database: "SQLite 主库与 WAL，随投递记录保留策略增长",
  backups: "自动备份轮转，只保留最近 BACKUP_KEEP 份",
  thumbs: "投递详情里的缩略图",
  media: "下载临时目录，投递结束后会清空",
  rss: "订阅里的小图永久保留，原图按 RSS_ORIGINAL_DAYS 清理",
  logs: "轮转的应用日志，2 MB × 5 份，容器重建也不丢",
  other: "密钥与其它文件",
};

export const DIRECTION_LABEL: Record<TrafficDirection, string> = {
  up: "出站（上传）",
  down: "入站（下载）",
  total: "出站 + 入站",
};

export function quotaTone(ratio: number): Tone {
  if (ratio >= 1) return "danger";
  if (ratio >= 0.8) return "warn";
  return "success";
}
