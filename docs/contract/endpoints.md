# 接口与格式说明对照表

本文档记录看板后端接口、请求方法、对应的 JSON Schema 格式说明文件以及调用方。后续单增加新接口格式说明时，在表格末尾追加行。「看板页面」具体是哪些文件在读，用 `git grep <接口路径> -- ui/src` 查，这里不逐个列。

| 接口 | 方法 | schema 文件 | 谁读它 |
|---|---|---|---|
| `/api/conclusion` | GET | `endpoints/conclusion.schema.json` | 看板页面 |
| `/api/issue` | GET | `endpoints/issue.schema.json` | 看板页面 |
| `/api/issues` | GET | `endpoints/issues.schema.json` | 看板页面 |
| `/api/ci` | GET | `endpoints/ci.schema.json` | 看板页面 |
| `/api/resources` | GET | `endpoints/resources.schema.json` | 看板页面 |
| `/api/focus` | POST | `actions/focus.schema.json` | 看板页面 |
| `/api/reply` | POST | `actions/reply.schema.json` | 看板页面 |
| `/api/task` | POST | `actions/task.schema.json` | 看板页面 |
| `/api/models` | POST | `actions/models.schema.json` | 看板页面 |
| `/api/refresh` | POST | `actions/refresh.schema.json` | 看板页面 |
| `/api/answer` | POST | `actions/answer.schema.json` | 看板页面 |
| `/api/answer-dismiss` | POST | `actions/answer-dismiss.schema.json` | 看板页面 |
| `/api/answer-dialog` | POST | `actions/answer-dialog.schema.json` | 看板页面 |
| `/api/brief` | POST | `actions/brief.schema.json` | 看板页面 |
| `/api/paste-image` | POST | `actions/paste-image.schema.json` | 看板页面 |
| `/api/seen` | POST | `actions/seen.schema.json` | 看板页面 |
| `/api/resources/check` | POST | `actions/resources-check.schema.json` | 看板页面 |
| `/api/resources/clean` | POST | `actions/resources-clean.schema.json` | 看板页面 |
| `/api/resources/clean/stop` | POST | `actions/resources-clean-stop.schema.json` | 看板页面 |
| `/api/auto-notify` | POST | `actions/auto-notify.schema.json` | 看板页面 |
| `/api/rail-pin` | POST | `actions/rail-pin.schema.json` | `ui/src/app/Rail.tsx`、`ui/src/screens/workbench/header/LeadSettings.tsx`（#1503） |
| `/api/resources/viewing` | POST | `actions/resources-viewing.schema.json` | 看板页面 |
| `/api/compose/tidy` | POST | `actions/compose-tidy.schema.json` | 看板页面 |
| `/api/compose/hold` | POST | `actions/compose-hold.schema.json` | 看板页面 |
| `/api/peek` | GET | `endpoints/peek.schema.json` | 看板页面 |
| `/api/reply-summary` | GET | `endpoints/reply-summary.schema.json` | 看板页面 |
| `/api/models` | GET | `endpoints/models.schema.json` | 看板页面 |
| `/api/roles` | GET | `endpoints/roles.schema.json` | 看板页面 |
| `/api/asks` | GET | `endpoints/asks.schema.json` | 看板页面 |
| `/api/health` | GET | `endpoints/health.schema.json` | `external` |
| `/api/board` | GET (query) | `endpoints/board-query.schema.json` | 看板页面 |
| `/api/hook/ask` | POST | `actions/hook-ask.schema.json` | 答题钩子（#1379 的 `tools/hooks/ask_card_hook.py`），只限本机 |
| `/api/hook/ask-close` | POST | `actions/hook-ask-close.schema.json` | 答题钩子（#1379），只限本机 |
| `/api/hook/event` | POST | `actions/hook-event.schema.json` | 实时推送钩子（#2224 / #2225），只限本机 |
| `/api/catchup` | GET | `endpoints/catchup.schema.json` | `catch-up` 技能、看板首页 |
| `/api/catchup` | POST | `endpoints/catchup.schema.json` | `catch-up` 技能（`--to-owner` 时标看过） |
| `/api/catchup/shown` | POST | — | 看板首页（画出来后标看过，正文 `{"keys": [...], "via": "board"}`） |
| `/api/events` | GET | — | 看板实时推送通道（SSE 流式接口，约定见 `docs/contract/events.md`，不进 `manifest.json`） |
| `/show/<随机串>/`、`/show/<随机串>/<文件>` | GET | — | 领队发送给 Owner 的只读展示页与静态文件（不进 `manifest.json`，放行规则见 `docs/remote-access.md`） |
| `/api/usage` | GET | `endpoints/usage.schema.json` | #2285 |
| `/api/usage/refresh` | POST | `actions/usage-refresh.schema.json` | #2285 |
| `/api/roles` | POST | `actions/roles.schema.json` | 角色表编辑界面（#2441）；支持 `set`、`reset`、整批 `apply`（#2673）及仅本机的 `agent-add`、`agent-remove`、`top-set`，经领队技能 `roles.py` 带哈希写表（#2440） |
| `/api/push/key` | GET | `endpoints/push-key.schema.json` | 网页推送开启逻辑（#2556），未放密钥时返回 null |
| `/api/push/subscribe` | POST | `actions/push-subscribe.schema.json` | 网页推送开启逻辑（#2556），只对已放行设备 |
| `/api/push/unsubscribe` | POST | `actions/push-unsubscribe.schema.json` | 网页推送开启逻辑（#2556），只对已放行设备 |
| `/api/presence` | POST | `actions/presence.schema.json` | 页面前台心跳（#2557），只对已放行设备 |
| `/api/lead-inspect` | POST | `actions/lead-inspect.schema.json` | 领队异构只读巡检（#250） |
| `/api/lead-monitor` | POST | `actions/lead-monitor.schema.json` | 领队监控处置（暂停派工/合并、恢复、忽略告警、交接，#250） |

## 补充说明

`/show/<随机串>/<文件>`（#2272）：
- `GET /show/<随机串>/` 返回对应目录下的 `index.html`；`GET /show/<随机串>/<文件>` 返回指定文件；`GET /show/<随机串>` 返回 301 重定向到 `/show/<随机串>/`。
- 目录根每次请求读取环境变量 `ORCBOARD_SHOW_DIR`，未设置时默认为 `~/.local/state/orcboard/show`。看板只读不写盘，不提供上传接口。
- 随机串仅匹配 `[A-Za-z0-9_-]{8,64}`；文件名先拒绝 `\x00` 并 `unquote` 一次，解码后禁止含 `/`、`..` 或以 `.` 开头；`realpath` 校验随机串目录（不为符号链接）及目标文件都在约定目录内。
- 仅允许扩展名 `.html`、`.png`、`.jpg`、`.jpeg`、`.svg`、`.pdf`、`.txt`、`.css`，其余返回 404；`/show/` 下的所有回应带 `X-Content-Type-Options: nosniff`，`.html` 与 `.svg` 带只读 `Content-Security-Policy`（`default-src 'self' 'unsafe-inline' data:; script-src 'none'; form-action 'none'; base-uri 'none'; frame-src 'none'`）。
- 放行规则与看板其他页面一致（经 `_host_ok`：本机回环 `Host`、远程设备名单与 `Host` 名单、只读模式拒绝远程访问）。

`/api/catchup` 与 `/api/catchup/shown`（#2199）：
- `GET /api/catchup[?all=1]` 为只读简报；`all=1` 时在 `items` 中也返回已看过或超过 72 小时的最近完成。
- `GET /api/catchup`（含 `all=1`）与 `POST /api/catchup` 回包均带可选字段 `sig`（16 位十六进制），按 `all=1` 完整内容去掉 `updated_at` 与 `docs/contract/board-age-fields.json` 字段后的 SHA-256 前 16 位算出，与同一时刻 SSE `board` 事件里的 `catchup_sig` 一致。
- `POST /api/catchup`（正文 `{"via": "chat"}`）返回与 `GET` 同一份简报，随后将正文里写入的 `keys` 记为看过。
- `POST /api/catchup/shown`（正文 `{"keys": [...], "via": "board"}`）忽略当前看板不认识的 key，返回 `{"ok": true, "marked": <新增条数>}`；`keys` 超过 200 个返回 400。
- 只读实例对两个 `POST` 返回 403；两个 `POST` 的来源与跨站放行规则与 `/api/reply` 一致。

`/api/ci` 的 `failed[*]`（扫描失败的仓库或运行器列表）除必填的 `repo`（字符串或 `null`，运行器列表那一项为 `null`）、`error` 外，后台（`ci_queue.py`）还给出可选字段 `name`（字符串，这一项的显示名，运行器列表那一项是「运行器列表」）与 `last_good_at`（数字时间戳或 `null`：这一项上次读取成功的时刻，从未读到过为 `null`），两者都不在 `required` 里；页面用 `last_good_at` 写「显示的是 HH:MM:SS 的数据」（`null` 时写「暂无这一项的数据」），并在 `repo` 为空时用 `name` 显示这项名称。

`/api/peek` 的 `source`、`steps`、`revision`（#1418，停靠栏「领队在做什么」用）：`steps` 是转录里的工具调用，按 `tool_use_id` 把调用和结果合成一条，旧的在前，最多最近 30 条；`status` 为 `running`（还没有结果）、`done`、`failed`（结果带 `is_error`，或这一轮已结束而始终没有结果）。`source` 是 `screen` 时（找不到转录、窗格不在快照里，或 agent 没有转录解析器，目前只有 Claude 有）`steps` 为空，页面改读 `text`。`revision` 随条目增减或状态变化变大，两次读到一样就是没有新东西；转录被截短重读后会从 0 重新数，页面按「变了」判断。`screen=0` 不读屏幕、`text` 为空；页面只在有进行中的 `Bash` 条目、或 `source` 为 `screen` 时才带 `screen=1`。
