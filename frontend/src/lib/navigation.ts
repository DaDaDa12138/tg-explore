import {
  ArrowLeftRight,
  FolderTree,
  Gauge,
  HardDrive,
  LayoutDashboard,
  ListChecks,
  Rss,
  Send,
  Settings,
  Stethoscope,
  Users,
  type LucideIcon,
} from "lucide-react";

export interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  description?: string;
}

export interface NavGroup {
  label: string;
  items: NavItem[];
}

export const NAV_GROUPS: NavGroup[] = [
  {
    label: "监控",
    items: [
      { to: "/", label: "概览", icon: LayoutDashboard, description: "实时状态与今日数据" },
      { to: "/deliveries", label: "投递记录", icon: ListChecks, description: "每条消息的投递结果" },
      { to: "/traffic", label: "流量统计", icon: Gauge, description: "账号、规则与宿主机的字节用量" },
    ],
  },
  {
    label: "配置",
    items: [
      { to: "/accounts", label: "账号", icon: Users, description: "登录与账号健康" },
      { to: "/sources", label: "频道分组", icon: FolderTree, description: "分组与来源频道" },
      { to: "/destinations", label: "目标频道", icon: Send, description: "可以发帖的频道" },
      { to: "/routes", label: "转发规则", icon: ArrowLeftRight, description: "来源到目标的映射" },
      { to: "/rss", label: "RSS 订阅", icon: Rss, description: "把关注的频道发布成订阅源" },
    ],
  },
  {
    label: "媒体",
    items: [
      { to: "/library", label: "媒体库", icon: HardDrive, description: "自动上传 → Telegram 频道 → WebDAV" },
    ],
  },
  {
    label: "系统",
    items: [
      { to: "/settings", label: "设置", icon: Settings, description: "代理、传输与外观" },
      { to: "/diagnostics", label: "诊断", icon: Stethoscope, description: "消息、字节与任务检查" },
    ],
  },
];

export const NAV_ITEMS: NavItem[] = NAV_GROUPS.flatMap((group) => group.items);

export function findNavItem(pathname: string): NavItem | undefined {
  if (pathname === "/") return NAV_ITEMS[0];
  return NAV_ITEMS.find((item) => item.to !== "/" && pathname.startsWith(item.to));
}
