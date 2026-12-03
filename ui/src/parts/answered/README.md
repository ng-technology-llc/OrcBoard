# 已回答段 (`parts/answered`)

答完的题收成一行，不再占一张大卡。段默认折起，写成「○ 已回答，待领队确认 N 项 ▸」；不回答的题单列一段「不回答的问题 N 项 ▸」。

已回答、不回答各折成一行。清单四层用 `parts/list` 的 `GroupedList`。

## 入参（`AnsweredSection`）

| 入参 | 类型 | 说明 |
| --- | --- | --- |
| `answered` | `AnsweredItem[]` | 已回答的题；`phase` 是 `sending`（发送中）、`queued`（待送达）、`awaiting-lead`（待领队确认） |
| `dismissed` | `DismissedItem[]` | 不回答的题，告诉领队按建议办 |
| `screenId` | `string?` | 展开记忆的命名空间，缺省 `answered` |
| `offline` | `boolean?` | 断线；本段不画按钮，目前不用 |
| `sectionTitle` | `ReactNode?` | 区标题，缺省不写 |

两段只列出，不带按钮：重新回答、催领队确认、恢复在首页和聊天页的答题卡上。

空状态写「没有已回答或不回答的问题」。

## 计划用到它的画面

- 首页答题区（已回答，待领队确认一行）
- 待你决定（已回答、不回答各折成一行）
- 领队工作台对话里的答题卡区
