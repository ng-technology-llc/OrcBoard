# 看板认的 lead 回复格式

看板禁止从自由对话或简报回复里猜题（见 [0011-no-free-chat-question-guessing.md](adr/0011-no-free-chat-question-guessing.md)）。
「待你回答」卡片与对话框只有两个来源：项目协作目录里的结构化 `questions.json`（见 [lead-questions-file.md](lead-questions-file.md)），以及终端里的工具提问／审批（`AskUserQuestion` 等）。

改 `domain/ask_cards.py`、`domain/owner_answers.py`、`domain/asks.py` 或 `board.py` 里的答题卡或等待列表解析前先读这份说明。文中的示例都是虚构的。

## 总览

| 来源或写法 | 出待答卡 | 看板行为 |
| --- | --- | --- |
| 结构化问题文件 `questions.json`（`status: open` 且 `lead.pane` 匹配） | 是，每道题一张（`file:<id>`） | 由 `lead_questions.py` 与 `domain/ask_cards.py` 解析；文件缺失或读不懂时不退回自由对话出卡 |
| 终端选择题 `AskUserQuestion` | 是，`board.resolve_lead_dialog` / `hook_asks` 生成对话框卡 | 取 `question`、`options[].label`、`options[].description`、`tool_id` |
| 其他终端工具等待（`pending_tool` 非 `AskUserQuestion` 且 `status == "blocked"`） | 否，只显示终端审批提示 | `lead.terminal_approval` 与问题行显示 `lead 在终端等你批准：<工具名>` |
| 「在等你、现在不用回的：」条目 | 否 | `owner_answers.parse_lead_waiting` 解析为非提问的工单阻塞标记（`lead.waiting_owner`） |
| 简报 `operate` 字段 | 否，显示「待你操作」提示 | 仅保留 `headline`、`done`、`next` 与 `operate`；简报不再生成 `asks` 或 `waiting_on_owner` |
| 自由对话里的问句、固定词、grilling 文本或重列行 | 否 | 不出卡、不写 `lead_ask_records`，`/api/reply` 与轮询也不解析聊天写入 `lead_answered` |
| `board.request_recommendation` 生成的补推荐请求 | 否，发回 lead 的输入 | 按 `q`、`title` 或 `question` 拼成请求文本，不新增卡片 |

## 「在等你、现在不用回的：」阻塞列表

`owner_answers.parse_lead_waiting` 只解析领队最新一条消息里的非提问工单阻塞标记，供 `lead.waiting_owner` 与项目概览显示，不出答题卡、不计入待你回答。

- 认得的标题开头：`在等你、现在不用回的：`、`在等你：`、`等你动手：`（支持列表项 `-` / `*` / `+` 或编号、缩进续行及 `#<单号>` 提取）。
- 列表遇到空行、下一个 Markdown 标题或非列表续行时结束；每条结果仅保留去掉 Markdown 修饰后的正文 `text` 与首个 `#<单号>`（`issue`）。

```text
在跑：#117 实现中（第 1 轮）

在等你、现在不用回的：
- #120 借书登记页等你在手机上点一遍
  看完回我一句就行
- **书架标签**的样子等你挑

其余照计划走。
```

## 看板发回 lead 的文字

文字答题卡提交时（仅限 `questions.json` 的 `file:<id>` 题目，`/api/answer` 对缺失可用文件或非 `file:` 标识直接返回 409），看板经 outbox 往领队窗格发回固定格式：

```text
回答 Q5「图书角是否在周末开放」：A（开放）
```

Owner 在支持自行输入且存在推荐项的题目里只回 `ok`、`OK`、`好`、`好的`、`可以`、`行`、`同意` 时，按推荐选项发回；没有推荐或自行填写时按原文发回。

没有推荐时，`domain.asks.request_recommendation` 拼出请求文本：

```text
回答 Q13「图书角的所有藏书都登记在册吗，借书不收费也不限本数是真的吗」：请按 grilling 格式重问这道题，给推荐答案和理由。
```

看板不再从 `/api/reply` 或领队对话记录里解析「回答「Q」：A」去回写 `lead_answered`；`questions.json` 题目的确认状态以文件中的 `status: answered` 和提交 `file:<id>` 时记录的 `lead_answers` 为准。

## 终端选择题

lead 停在 Claude Code 的 `AskUserQuestion` 对话框时，会话记录里能看到 tool_use，
也可能要等对话框关闭后才写入；看板因此同时支持 pending tool 和可见终端解析。

```json
{
  "questions": [
    {
      "question": "今天喝什么？",
      "header": "今天喝什么",
      "multiSelect": false,
      "options": [
        {"label": "茶", "description": "喝茶"},
        {"label": "咖啡", "description": "喝咖啡"},
        {"label": "水", "description": "喝水"}
      ]
    }
  ]
}
```

选了「咖啡」后，会话里的 tool_result 是：

```text
Your questions have been answered: "今天喝什么？"="咖啡". You can now continue with these answers in mind.
```

看板结果：单个问题、非多选时出一张对话框卡，`dialog.question` 是「今天喝什么？」，
`dialog.options` 保留 label 和 description，`tool_id` 用于提交前核对。看板只发送选项对应的
数字键（「咖啡」是 `2`），不发送 `回答 ...` 文字；tool_result 是会话记录，不是新题。
多问题、多选或别的工作在等待终端批准时不出这种卡。
