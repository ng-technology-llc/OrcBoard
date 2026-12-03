# 可打字框部件 (ComposeBox)

`ComposeBox` 是全站统一的可打字框核心部件。基于试点二验证的架构规范实现，统一提供输入法组字保护、回车发送与换行规则、草稿按窗格隔离持久化与外部并入（`appendDraft`）、以及移动端手机键盘贴底能力。

## 入参 (Props)

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `onSend` | `(text: string) => void \| Promise<void>` | **必填** | 发送动作回调，传入已去除首尾空白的提交文本 |
| `placeholder` | `string` | `'输入要发送的消息…'` | 输入框占位提示文本 |
| `multiline` | `boolean` | `true` | 是否允许多行：`true` 时按 Enter 发送，Shift+Enter 换行；`false` 时按 Enter 直接单行发送 |
| `pane` | `string` | `undefined` | 窗格标识：用于草稿按窗格隔离存储、页面刷新留存及 `appendDraft` 并入 |
| `disabled` | `boolean` | `false` | 是否禁用输入框与发送按钮 |
| `className` | `string` | `''` | 容器自定义 CSS 类名 |
| `id` | `string` | `'compose-box'` | 输入框 DOM 元素 ID |
| `autoFocus` | `boolean` | `false` | 挂载后是否自动聚焦 |
| `showSendButton` | `boolean` | `true` | 是否展示右侧主发送按钮 |
| `sendButtonText` | `string` | `'发送'` | 发送按钮文本 |
| `ariaLabel` | `string` | `'输入要发送的消息'` | 输入框无障碍标签说明 |
| `rows` | `number` | `multiline ? 2 : 1` | 输入框初始可见行数 |

## 胶囊发送框 (ComposeCapsule)

聊天页的发送框（宽屏 `screens/workbench/conversation/compose`、手机 `screens/workbench/phone/PhoneCompose.tsx`）共用 `ComposeCapsule`（#1638）：
白底整圆角浮起，手机 52 高、宽屏 56 高（最宽 720 居中）；左边「＋」菜单（「添加图片」走 `POST /api/paste-image`，和粘贴图片同一条路；「润色」开关项记在本机、所有领队共用，见 `tidy-pref.ts`），
中间是本部件 `ComposeBox`，右边 44 的圆形发送键（空框灰底停用，有字黑底白箭头）；字多了长高，圆角收成 26。
整理中右边换成「✻ 取消整理」。回车提示只在输入框有焦点时看得见（位置一直留着，免得点发送时胶囊挪动、点击落空）；触屏不给提示。
发什么、整理不整理由调用方管：回车走 `onSend`，点发送键走 `onSendClick`。测试帮手见 `ui/e2e/support/compose-menu.ts`。

## 用到它的画面

全站共 8 处输入场景统一采用本部件：

1. **工作台对话回复输入框** (`ui/src/screens/workbench/conversation/compose`，S31c)
   - 多行模式，绑定领队窗格 `pane`，支持打字留存、轮询不抢字与回车发送。
2. **工作台「你交代的事」自主填写输入框** (`ui/src/screens/workbench/side/requests`，S31l)
   - 单行或多行模式，按窗格存储待发送交办事项。
3. **答题卡自主填写回答框** (`ui/src/cards/ask`，S19)
   - 答题卡底部「自行填写回答」输入框，支持输入法平滑输入并按回车提交答卷。
4. **工单搜索与筛选框** (`ui/src/screens/issues`，S25b)
   - 单行模式，回车即时触发搜索提交，输入法拼音组字期间不误发请求或误清空。
5. **详情侧栏快捷回复框** (`ui/src/overlays/detail`，S26b)
   - 向指定工人或领队快速发话，支持快捷按键与草稿记忆。
6. **项目页「你交代的事」自主输入框** (`ui/src/screens/project/requests`，S30d)
   - 项目层级交办事项录入，具备回车发送与组字安全。
7. **待你决定卡自主回答输入框** (`ui/src/screens/inbox`，S27b)
   - 跨项目集中待办列表中的自主输入通道。
8. **首页答题区输入框** (`ui/src/screens/home`，S28b)
   - 首页聚焦卡片的自主答复区域。

## 核心设计与不变式

- **DOM 不受控设计**：输入内容保存在原生 DOM 状态中，避免因 React 轮询重画触发输入框销毁或光标跳动。
- **组字保护三道防线**：结合组件内部 `compositionstart`/`compositionend` 状态、键盘事件 `isComposing` 与 `keyCode === 229`，三者任一为真即拦截回车提交，彻底杜绝选字时误发。
- **手机键盘贴底**：结合 CSS `position: sticky; bottom: 0` 与 `env(safe-area-inset-bottom)` 边距，确保在 iPhone 390×430 软键盘压缩视口下，输入区域与最新一条消息始终完整可见。
- **不变式**：代码内严禁除 `as const` 以外的一切类型断言；部件严禁反向引用画面层代码。
