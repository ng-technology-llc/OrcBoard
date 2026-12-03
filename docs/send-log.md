# 发送记录 sends.jsonl

看板每次把文字发进 agent 窗格、Herdr 接受之后，就往 state 目录追加一行。文件叫 `sends.jsonl`，和 `state.json` 在同一个目录（默认 `~/.local/state/orcboard/`）。只记文字发送；数字键（答题卡选项）不记。

每行是一个 JSON 对象：

- `at`：UTC 时间，精确到秒。
- `pane`：目标窗格。
- `project`：窗格所在的 workspace id（如 `w1`）。
- `source`：发起这次发送的接口。`/api/reply` 是页面发话，`/api/answer` 是答题卡回答；空字符串是看板自己发的额度恢复后的自动消息；`auto-notify` 是看守或接力出问题时的自动通知（#491，范围见 `auto-notify.md`）。
- `text`：发送的文字。先过 `infer.redact` 脱敏（规则见 `docs/redaction.md`），再截到前 200 个字符。

文件超过 512 KB 时改名为 `sends.jsonl.1`，然后从空文件重新写。只保留这一代旧文件。文件权限是 0600，只有运行看板的用户能读。

## 发话的准入规则（#459）

- `/api/reply` 只往当前快照里被识别为 agent 的窗格发字，也就是领队和页面上显示的工人。快照里没有的窗格返回 403「不在当前快照里」；快照里有但不是 agent 的窗格返回 403「不是 agent」。
- `/api/reply`、`/api/answer`、`/api/answer-dialog` 带有 `Sec-Fetch-Site` 且值不是 `same-origin` 或 `none` 时，返回 403「跨站请求，已拒绝」。没有这个头的请求照常处理，例如 curl 和本机脚本。
- `/api/compose/tidy`（#566）只返回整理后的文字，不往窗格打字，也不写 `sends.jsonl`。跨站请求、快照里没有的窗格、不是 agent 的窗格，拒绝规则与 `/api/reply` 相同。真正发出仍走 `/api/reply`，那一次才记入本文件。

## 钩子题的答案（#1381）

`/api/answer-dialog` 的 `tool_id` 以 `hook:` 开头时，答案不往窗格打字，所以不进本文件。入参是 `answers`（键为这道题的题目原文、值为非空字符串）或 `decline`（`chat`、`skip`），格式见 `docs/contract/hook-ask.md`。

- 答案先作为 `dialog_answer` 条目进 5 秒撤回窗口；过了窗口条目进 `verifying`，答案放进登记处，钩子下一次心跳取走，只取一次。
- 核对读领队会话记录里这次提问的 `toolUseResult.answers`，只看答案给出之后写入的行：相同则 `delivered`、证据 `b`；不同则 `abandoned`，原因「终端已先回答：<终端的答案>」；`VERIFY_SECONDS` 内没看到则 `delivered`，证据「钩子已交出」。
- 钩子报 `ask-close by: terminal` 时，还在窗口或还没被钩子取走的条目直接 `abandoned`，原因同上；已取走的 `answers` 条目以会话记录为准。
- `decline` 的条目和 `answers` 走同一套等待：钩子取走后，等过 `VERIFY_SECONDS` 且这段时间钩子没有再发心跳，才 `delivered`，证据「钩子已交出」；间隔内仍是 `verifying`，之后又有心跳说明没送到，不写已送达。`decline` 在会话记录里没有可比对的答案，所以不读会话记录。
- 钩子报 `ask-close by: terminal` 时，已取走但还没 `delivered` 的 `decline` 条目也直接 `abandoned`，原因同上（没有答案时写「没有给出答案」）。
- 领队在终端按 Esc 取消这道题时（#1465），钩子收到终止信号（SIGTERM、SIGINT、SIGHUP），马上报 `ask-close by: cancelled`（不带答案）然后退出 0、不输出。看板收到后：卡立刻消失（不等下一轮轮询）；同一个 id 的迟到心跳不让它回来；之后对这道题的 `/api/answer-dialog` 回 409；还在窗口或还没被钩子取走的条目直接 `abandoned`，原因「领队已取消这道题」（已取走的 `answers` 条目仍以会话记录为准，已取走还没 `delivered` 的 `decline` 同样直接 `abandoned`）。钩子进程被强杀、报不出取消时，仍按心跳超时（`HEARTBEAT_TTL`）兜底。
- 同一道题只有一个活着的答案条目；再点同一张卡返回同一条。
- 放弃的原因写在条目的 `abandon_reason`（#1449，接口字段，格式见 `docs/contract/schemas/outbox-item.schema.json`）：终端先答时为「终端已先回答：<终端的答案>」，其他放弃为对应的原因；只有 `abandoned` 才有。
