# 消息与对话列表部件（messages）

本目录提供消息气泡、对话列表与安全富文本渲染部件。

## 包含部件

1. `Message`：单条消息气泡，支持发送者角色区分、题目、发送时间、状态及操作按钮；
2. `MessageList`：可滚动的对话消息列表容器，具备横向防溢出、滚动位置记忆与智能停靠机制；
3. `Markdown`：基于 marked 与 DOMPurify 的富文本渲染组件，支持安全过滤与中西文自动间隔。

## 入参说明

### MessageProps

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `id` | `string` | 否 | - | 消息标识 |
| `sender` | `'user' \| 'agent' \| 'lead' \| 'system'` | 否 | `'agent'` | 发送者身份 |
| `text` | `string` | 否 | - | 消息文本内容（支持 Markdown 语法） |
| `time` | `string` | 否 | - | 发送时间或接收时间字符串 |
| `status` | `'sending' \| 'pending' \| 'delivered' \| 'failed'` | 否 | - | 消息状态 |
| `statusText` | `string` | 否 | - | 自定义状态文本（未提供时按状态显示默认书面词） |
| `title` | `string` | 否 | - | 消息所属的题目（例如：回答「题目」） |
| `isLastUserMessage` | `boolean` | 否 | `false` | 是否为最后一条用户消息（仅最后一条自己的话带颜色） |
| `actions` | `MessageAction[]` | 否 | - | 动作按钮列表（如「撤回」「重新回答」） |
| `isNewDivider` | `boolean` | 否 | `false` | 是否渲染为「◆ 以下为新消息」分割线 |
| `onAction` | `(action: string \| MessageAction) => void` | 否 | - | 动作按钮点击回调 |
| `className` | `string` | 否 | - | 容器自定义样式类名 |
| `children` | `ReactNode` | 否 | - | 自定义子元素（优先于 text 渲染） |

### MessageListProps

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `messages` | `MessageItem[]` | 是 | - | 消息条目数组 |
| `storageKey` | `string` | 否 | - | 会话存储滚动位置键名 |
| `className` | `string` | 否 | - | 容器样式类名 |
| `onAction` | `(messageId: string, action: string \| MessageAction) => void` | 否 | - | 消息条目内动作回调 |
| `emptyText` | `string` | 否 | `'暂无消息'` | 消息为空时的占位文本 |
| `header` | `ReactNode` | 否 | - | 列表顶部固定或附加元素 |
| `footer` | `ReactNode` | 否 | - | 列表底部附加元素 |

### MarkdownProps

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `text` | `string \| null \| undefined` | 是 | - | Markdown 源码字符串 |
| `className` | `string` | 否 | - | 外部样式类名 |

## 用到它的画面

1. **工作台对话时间线**（`ui/src/screens/workbench/conversation/timeline/`）：展示与领队的历史交谈记录、状态演进及新消息分割线；
2. **待你决定**（`ui/src/screens/inbox/`）：在问题卡片与处理上下文内渲染消息对话与题目说明；
3. **详情侧栏**（`ui/src/overlays/detail/`）：在查看特定任务或项目明细时展示相关对话记录与富文本描述。
