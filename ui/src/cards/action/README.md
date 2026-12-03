# 待你操作卡 (`cards/action`)

种类 `action` 的卡片：领队交代的事里等待你操作的一项。外观与答题卡一致（左边一条红线），按钮是「已处理」「查看对话 ›」；有下一步的写下一步，有位置的写「第 i 项待办，共 M 项」（#1508）。点「已处理」后原位收成一行「✓ 已处理 · 时刻 · 撤销」。

断线时左线变灰、按钮停用、卡底写原因。依据：卡片种类表 `ui/src/model/cards.ts`（数据来源 `board.projects[*].requests.rows`，计入「待你操作」）。

## 文件

- `ActionCard.tsx`：展示组件，入参全部由调用方给，不发请求。
- `index.tsx`：登记入口，供 `cards/registry.ts` 收集；`<Card kind="action" title=… />` 读出属性渲染。读不出标题时写「（没有标题）」。
- `action.css`：样式。
- `demo.tsx`：部件测试页 `/parts.html#action`。
- `action.test.tsx`、`action.e2e.ts`：单元与端到端用例。

## 入参（`ActionCard`）

| 入参 | 类型 | 说明 |
| --- | --- | --- |
| `title` | `string` | 事项标题（看板的 `shown_title`） |
| `project` | `string?` | 项目名；工作台里可以不传 |
| `since` | `string?` `null?` | 交代的时刻，显示为「N 分钟前」 |
| `now` | `string?` | 现状一句（看板的 `shown_now`） |
| `handledAt` | `string?` `null?` | 已处理的时刻；有值时收成一行 |
| `offline` | `boolean?` | 断线：按钮停用，左线变灰，卡底写原因 |
| `onHandled` / `onView` / `onUndo` | `() => void` `?` | 点按钮时调用；已处理状态的「撤销」 |

「已处理」的写入由调用方负责：调用方收到回调后写回 `handledAt`，卡才会收成一行。

## 计划用到它的画面

- 首页答题区的待你操作块（`screens/home`）
- 待你决定（`screens/inbox`）
- 领队工作台现状栏（`screens/workbench`）
