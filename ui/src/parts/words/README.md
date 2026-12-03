# 状态词与文本细节部件 (words)

本目录提供状态词、时间展示与进行中星标组件。

## 包含部件与入参说明

### 1. `StatusWord`

展示五档状态词与其对应规范记号（● ▲ ◆ ✓ ✻ ○ –）。

- `status`：状态字符串或 `StatusDescriptor`，内部自动匹配五档映射表。
- `tone`：指定色彩档位（`red` | `amber` | `blue` | `green` | `doing` | `wait` | `end`）。
- `mark`：指定图形记号。
- `word`：状态词文本。
- `offline`：布尔值；断线时色彩转灰并保留图形记号。
- `className`：自定义样式类名。

### 2. `TimeText`

时间与时刻展示组件，内部调用 `model/time.ts`。

- `at`：固定时刻（格式化为时钟刻度 `HH:MM` 或日期）。
- `since`：起始时间点（相对时长如 `刚刚`、`N 分钟前`，定时更新且不触发外部重渲染）。
- `mode`：强制模式（`clock` | `ago`）。
- `prefix`：前缀文本。
- `suffix`：后缀文本。
- `now`：基准时间输入（用于测试或固定时钟）。

### 3. `Star`

进行中动画记号 `✻`。

- `spin`：是否旋转（默认为 `true`），重画时不重启动画。

## 用到它的画面

- 外壳导航与顶栏 (`shell`)
- 首页概览 (`home`)
- 待你决定列表 (`inbox`)
- 领队工作台 (`workbench`)
- 项目工单清单 (`project`, `issues`)
- CI 队列 (`ci`)
- 成果看板 (`outcomes`)
- 角色模型 (`roles`)
