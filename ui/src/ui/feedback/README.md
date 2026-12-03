# 反馈与原位确认部件 (Feedback & InlineConfirm)

本目录提供面向操作的原位确认、失败说明及错误码到通俗文案的映射。

## 设计原则

1. **原位确认**：破坏性操作出现在被点击按钮的原位，明确展示失去什么；支持 Esc 键取消；点后 450 毫秒内同区域点击不生效。
2. **失败说明**：失败写在出错位置，按回包 `code` 显示陈述语气的人话；回包无 `code` 或未知 `code` 时原样展示 `error` 原文。
3. **断线停用**：网络断线时操作按钮置灰停用，并紧邻展示停用原因。
4. **无成功条**：全站无全局成功 toast 提示条，成功仅体现为界面状态原位变化。

## 入参说明

### 1. `Feedback`

| 属性 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `error` | `unknown` | 否 | `undefined` | 错误对象或回包响应体 |
| `code` | `string \| null` | 否 | `null` | 机器可读标准错误码枚举 |
| `message` | `string \| null` | 否 | `null` | 自定义错误文案（优先于自动映射） |
| `onRetry` | `() => void` | 否 | `undefined` | 重试操作回调函数 |
| `className` | `string` | 否 | `undefined` | 自定义类名 |
| `data-testid` | `string` | 否 | `'feedback-error'` | 测试选择器标识 |

### 2. `InlineConfirm`

| 属性 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `message` | `string` | 是 | - | 确认提示文案（说明会失去什么） |
| `confirmText` | `string` | 否 | `'确认'` | 确认按钮文案 |
| `cancelText` | `string` | 否 | `'取消'` | 取消按钮文案 |
| `onConfirm` | `() => void \| Promise<void>` | 是 | - | 确认执行回调函数 |
| `onCancel` | `() => void` | 否 | `undefined` | 取消回调函数 |
| `disabled` | `boolean` | 否 | `false` | 是否禁用操作 |
| `disabledReason` | `string \| null` | 否 | `null` | 禁用原因文案（断线等） |
| `cooldownMs` | `number` | 否 | `450` | 防重复点击冷却时间（毫秒） |
| `children` | `ReactNode` | 是 | - | 默认展示的触发按钮或元素 |
| `data-testid` | `string` | 否 | `'inline-confirm'` | 测试选择器标识 |

### 3. `useAction`

| 配置项 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `onSuccess` | `(data, params) => void` | 否 | `undefined` | 成功回调 |
| `onError` | `(error, code) => void` | 否 | `undefined` | 失败回调 |
| `isOffline` | `boolean` | 否 | 自动检测 | 是否处于离线断线状态 |
| `device` | `DeviceInfo` | 否 | `null` | 设备上下文（包含 remote 等） |
| `cooldownMs` | `number` | 否 | `450` | 防连击冷却时间（毫秒） |

## 用到它的画面

- `screens/resources`（闲置资源）：批量和单项清理的原位确认与结果反馈。
- `screens/workbench`（领队工作台）：发送回复、答题卡交互、关闭工人窗口。
- `screens/project`（项目页）：你交代的事标记完成、删除、撤销。
- `screens/home`（首页）：待你决定快速答题与异常处理。
- `overlays/models`（模型设置）：更换模型时的失败反馈。
