# 界面（Web 前端）

前端是一个 Vite 7 + React 19 + Tailwind 4 + React Router 8 的单页应用，构建产物放在 `frontend/dist`，由后端直接托管。
它不是一个「能用的表单集合」：这一轮把壳层、原语、页面都按控制台的标准重做了一遍，
目标是在 1440×900 的桌面和 390×844 的手机上都不需要横向滚动、都不出现「挤在一起」的表格。

## 1. 设计令牌

颜色、圆角、阴影都写在 `frontend/src/index.css` 的 HSL 变量里，亮暗两套只换变量不换类名。
Tailwind 只把它们映射成语义名（`bg-surface` `text-fg-muted` `border-line` `shadow-card` …），
组件里**不写裸色值**，否则换主题时一定会漏。

| 变量 | 用途 |
| --- | --- |
| `--bg` / `--surface` / `--surface-2` | 页面底色 / 卡片 / 次级块（表头、代码块） |
| `--fg` / `--fg-muted` / `--fg-subtle` | 正文 / 次要说明 / 时间戳与占位 |
| `--primary` / `--primary-soft` | 品牌蓝与选中底色；亮色约 `199 85% 34.7%`、暗色 `199 85% 63%`，对白底/深底都 ≥4.5:1 |
| `--success` / `--warn` / `--danger` / `--info` | 状态色，Badge、图表、进度条共用 |
| `--chart-1` … `--chart-6` | 图表序列色；`CHART_COLORS` 按顺序取 |
| `--border` / `--border-strong` | 分隔线与轻描边（不承担控件边界对比度） |
| `--border-control` / `--border-control-hover` | 输入框/选择器的边界；对相邻底色 ≥3:1（WCAG 1.4.11） |
| `--qr-bg` / `--qr-fg` | 二维码岛的固定白底与深灰前景，不随亮暗主题反转 |
| `--radius-card` (14px) / `--radius-control` (9px) | 卡片与控件圆角 |
| `--tg-shadow-card` / `--tg-shadow-lift` / `--tg-shadow-pop` | 卡片 / 悬停抬升 / 浮层（由 `@utility shadow-card` 等消费；亮暗两套值） |
| `--ring` | `:focus-visible` 的焦点环 |

正文与状态文字按 WCAG AA 的 4.5:1 选取，输入框边界与焦点指示按 1.4.11 的 3:1 选取；
`backend/tests/test_theme_contrast.py` 会解析这两套变量并逐对断言，改色不能只靠肉眼。
亮色的品牌蓝因此比早期版本更深（`--primary` 从 55% 降到 34.7%），换来白底上的可读性。

两套主题都声明了 `color-scheme`，滚动条、原生控件（select、checkbox）才会跟着变深。
`.glass` 是顶栏与手机底栏的毛玻璃层（半透明 + `backdrop-filter`）。
Tailwind 4 把主题变量收进 `@theme`；阴影因为要随亮暗切换，单独放在 `:root` / `.dark`
的 `--tg-shadow-*` 里，避免构建时把深色值折叠进 `:root`。

动效只有四条 keyframes：`fade-up`（路由切换）、`slide-in-right`（抽屉）、
`slide-in-bottom`（手机弹层）、`pulse-dot`（实时状态点），时长 140–240ms。
`@media (prefers-reduced-motion: reduce)` 里全部关掉，不给前庭敏感的用户添麻烦。

## 2. 组件清单

`frontend/src/components/ui/` 下都是自己维护的薄封装，导出名稳定，页面不直接依赖第三方原语。

| 组件 | 说明 |
| --- | --- |
| `Button` | `primary` / `secondary` / `ghost` / `danger` / `subtle`，`size` 含 `icon`、`icon-sm`，支持 `loading` 与 `icon` |
| `Card` / `CardHeader` / `CardBody` / `CardFooter` | 统一的卡片骨架，header 支持 `icon`、`actions` |
| `Badge` / `StatusDot` | 六种 tone；`dot` 画圆点，`pulse` 呼吸 |
| `Dialog` / `Drawer` / `ConfirmDialog` | Radix Dialog 之上封装；手机全屏 sheet，footer 带 safe-area |
| `DropdownMenu` | Radix DropdownMenu；`items` 支持 `icon`、`danger`、`divider`、`checked` |
| `Tooltip` | Radix Tooltip，160ms 延迟，`bare` 模式不额外包一层布局 |
| `Tabs` | Radix Tabs，`underline` 与 `segmented` 两种外观，支持 `count` |
| `Switch` | Radix Switch，带 `label` 与 `description` |
| `Table` / `Th` / `Td` / `Tr` | `scrollable` 时横向滚动 + 容器内纵向滚动（表头不吸顶） |
| `StatCard` | 指标卡，支持 `spark`（Sparkline）与 `delta` |
| `Avatar` | 按名字哈希取渐变，中文取末两字、拉丁取首字母，可挂在线点 |
| `Skeleton` / `SkeletonList` / `SkeletonCard` | 加载态 |
| `EmptyState` / `ErrorState` | 空态与错误态，列表页统一 skeleton → empty → error |
| `ProgressBar` / `PageHeader` / `Input` / `Select` / `Field` / `CopyButton` | 常规控件 |

图表在 `frontend/src/components/charts/`：`AreaChart`（双序列渐变面积 + 悬停十字线）、
`Donut`（中心数值 + 图例）、`Sparkline`。全部手写 SVG，不引入 recharts / chart.js。
`BarChart` 与 `ChartLegend` 已在早前版本删除，本文档不再保留这两个名字。

### 2.1 可访问性

- **跳转主内容**：壳层第一个可聚焦元素是「跳到主内容」，`<main id="main" tabIndex={-1}>` 接收焦点。
- **实时区域有边界**：`StatusBar` 的 WebSocket 连接状态是 `role="status" aria-live="polite"`；
  登录错误与 `ErrorState` 是 `role="alert"`。队列数字、限流倒计时不放进 live 区，避免每秒播报。
- **图表有替代文本**：`AreaChart` 与 `Donut` 的容器是 `role="img"` 并带可见数据的摘要；
  `Sparkline` 只是指标卡的装饰趋势线，`aria-hidden="true"`。
- **键盘焦点可见**：`Button`、`Tabs` 不再用 `outline-hidden` 压掉全局 `:focus-visible`；
  输入框用 `border-control` + `ring-primary/75`，聚焦时边界和环都达到 3:1。
  Radix 的 Dialog/Drawer 容器保留 `focus:outline-hidden`（焦点陷阱由 Radix 管理，容器本身不是可操作控件）。
- **二维码固定白底**：扫码依赖真实白底，`login-drawer.tsx` 用 `bg-qr-bg` / `text-qr-fg`，
  不跟随暗色主题变成深底浅码。

## 3. 壳层与断点

| 断点 | 布局 |
| --- | --- |
| ≥ 1024px | 左侧栏 248px（可折叠到 76px，折叠后只剩图标 + tooltip），顶栏含面包屑、状态条、账号切换、主题、命令面板 |
| 768–1023px | 侧栏保留，状态条隐藏，表格逐步收起次要列 |
| < 768px | 侧栏变抽屉（左滑 268px），底部固定四项导航（概览 / 规则 / 投递 / 更多），内容区 `pb-24` 让出底栏高度 |

顶栏是 `sticky` + `.glass`，滚动时内容从它下面穿过；`StatusBar` 把「WS 是否在线、几个账号在线、
账号限流倒计时、待投递与最老等待、24 小时失败数」压成一行胶囊，只在 `xl` 以上展开。
命令面板是 `Ctrl/⌘+K`，输入即跳页、跳规则。

列表页在窄屏换卡片：投递记录与来源频道各有 `md:hidden` / `sm:hidden` 的卡片列表，
复选框、状态徽章、错误摘要、行内菜单都在，功能不比表格少。

## 4. 页面地图

| 路由 | 页面 | 要点 |
| --- | --- | --- |
| `/login` | 登录 / 首启 | 建管理员、TOTP、密码登录 |
| `/` | 概览 | 四张指标卡（含 24h 迷你曲线）、24 小时面积图、成功率环图、实时事件流、最近投递 |
| `/deliveries` | 投递记录 | 状态页签、目标/来源筛选、搜索、批量重试、CSV 导出、详情抽屉（缩略图、时间线、评论进度、t.me 深链） |
| `/routes` | 转发规则 | 卡片列表、新建/编辑（内容过滤含「拦截广告」与试跑）、跳详情 |
| `/routes/:id` | 规则详情 | 管道条（来源 → 账号 → 目标）、四张指标卡、24 小时流量、投递策略分布、来源健康表、最近投递、失败列表 |
| `/sources` | 频道分组 | 分组列表 + 频道表（状态筛选、排序、搜索、多选批量启用/停用、无法读取原因） |
| `/accounts` | 账号 | 头像、会员与传输档、限流环、暂停开关、敏感内容提示、二维码/手机号登录 |
| `/destinations` | 目标频道 | 候选频道、发帖权限、慢速模式、24 小时吞吐 |
| `/settings` | 设置 | 代理与测速、TOTP、备份下载 |
| `/traffic` | 流量统计 | 本周期下载/上传/合计、配额进度、按账号与按规则排行、24 小时/7 天/30 天曲线、宿主机总量与校准 |
| `/diagnostics` | 诊断 | 日志（级别筛选、跟随尾部）、任务、消息查询 |

## 5. 为什么用 Radix，而不是自己写

原来的 Dialog / Dropdown / Tabs / Switch 都是手写的，问题集中在可访问性与边界：
下拉菜单没有方向键、没有 portal，会被 `overflow` 裁掉；tabs 没有 roving tabindex；
原生 `<dialog>` 在 iOS Safari 上滚动锁不可靠。

Radix 提供的是**行为**（焦点陷阱、`aria-*`、键盘、portal、滚动锁），样式仍由我们的令牌控制，
所以外观没有被第三方主题绑架。`@tanstack/react-virtual` 只用在投递记录的长列表上。

## 6. 许可证

| 来源 | 许可证 | 我们做了什么 |
| --- | --- | --- |
| `@radix-ui/*`、`@tanstack/react-virtual` | MIT | 作为依赖使用 |
| `morethanwords/tweb`（Telegram Web K） | GPL-3.0 | **只借鉴交互与排版**，没有复制代码 |
| `iyear/tdl` | AGPL-3.0 | 只借鉴「预演」这个产品思路，没有复制代码 |
| `jarvis2f/telegram-files` | MIT | 借鉴「即时预览」的思路（缩略图 + 深链） |
| `hicocos/tg-vault` | MIT | 借鉴任务管理的状态划分 |
