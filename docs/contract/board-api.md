# 看板前端与服务端数据格式约定

约定版本：1（2026-11-14，#738）

本文档定义看板服务端（`server.py`）与前端页面（`ui/`）之间的数据格式契约。机器可读的 schema 位于 `docs/contract/schemas/`，并通过 `docs/contract/schemas/manifest.json` 注册，由 `tools/contract_check.py` 执行校验。

## 数据格式

| 项 | 标识（id） | schema 文件 | 状态 | 主要用途与约定出处 |
|---|---|---|---|---|
| 看板主数据 | `board` | `board.schema.json` | 现已实现 | 现行 `/api/board` 接口返回格式，覆盖心跳、项目列表、工人、领队、工单概览与交办事项。 |
| 分块数据 | `board-blocks` | `board-blocks.schema.json` | 计划中（等 R11b、R10） | 按「项目 × 区段」拆分的数据块传输格式；`top` 块仅包含心跳与动作能力（`can`），不包含计数；区段包含独立版本号 `v`；条目包含稳定 `key` 与 `reason`。 |
| 发件箱条目 | `outbox-item` | `outbox-item.schema.json` | 计划中（等 R16、R10） | 发送链条目格式；状态遵循附录 E.9 发送链状态表（共 10 种状态）。 |
| 服务健康数据 | `health` | `endpoints/health.schema.json` | 现已实现 | `/api/health` 返回格式，反映各后台常驻线程心跳、大锁占用与存储层状态。 |

### 1. 看板主数据（board.schema.json）

覆盖当前 `/api/board` 返回的完整 JSON 结构（`server.py` 的 `Poller.payload`）。

格式说明拆分为顶层骨架与按块定义的文件，存放于 `docs/contract/schemas/board/`：
- **顶层骨架**（`board.schema.json`）：保留顶层心跳与状态字段，通过 `$ref` 引用各块定义。
- **领队块**（`board/lead.json`）：覆盖领队窗格、模型设置、健康状态与对话等领队信息（`lead`）。
- **工人与工单行块**（`board/rows.json`）：覆盖工单行（`row`）、工人信息（`agent`）与状态枚举。
- **交办事项块**（`board/requests.json`）：覆盖你交代的事（`requests`）与等待回答（`waiting_owner`）。
- **项目与顶层其余块**（`board/top.json`）：覆盖项目主体（`project`）、数据概览（`summary`）与各映射字典。
- **共用小定义**（`board/_common.json`）：覆盖完成记录条目（`done_log_entry`）等通用小定义。

字段规则：所有可能为 `null` 的字段均在 schema 中声明为可空类型；所有页面真实读取的字段均写入 `required`；读取方用 `git grep <字段名> -- ui/src` 查，不在 schema 里标注；页面未读取的字段不列入 `required`。

待你回答的题（`lead.report.asks[*]`）里，后台（`domain/ask_cards.py` 的 `_shown_file_cards`）对文件题另外给出下列可选字段，页面只按这些名字认「已回答待确认」与「领队改写」，没有别的写法：

- `awaiting_confirm`（布尔）：你的回答已发出、等领队确认。此时 `answered` 仍为 `false`，页面按 `awaiting_confirm` 认。
- `confirm_status`（字符串）：送达状态原字，已回答待确认时为「已回答待确认」。
- `sent_answer`（字符串）：已发出的回答原文。
- `sent_at`（字符串，时刻）：回答发出的时刻；页面按它和当前时间算已等待的分钟数，后台不给等待分钟数。
- `reasked`（布尔）：题回到待答，上次的回答仍记着。
- `reasked_reason`（字符串）：`rewritten` 表示领队改写了题目；`lead_spoke` 表示你的回复不是答案、领队之后又说了话。
- `previous_answer`（字符串）：被替下的上次回答原文。
- `previous_answer_at`（字符串，时刻）：上次回答发出的时刻。
- `dismissed`（布尔）：你选了「跳过（领队定）」，这道题不回答（#1768）。题照旧留在 `asks` 里原来的位置，页面在原位写「不回答 · 恢复」并列进「不回答的问题」；它不算待你回答，也不算已回答待确认。恢复后不再带这个字段。
- `dismissed_at`（字符串，时刻）：选「不回答」的时刻；只和 `dismissed` 一起出现。

以上 10 个字段都不在 `required` 里：没有回答记录、也没选不回答的题不带它们。

顶层的 `resources_decide`（整数或 `null`，#2025）是存储清理里待你决定的项数，和 `/api/resources` 的 `decide_count` 是同一个数：由 `web/handler.py` 从看板内存里最近一次检查的结果转述，读 `/api/board` 不触发检查；看板从没检查过时为 `null`。它不在 `board` 里，`board.idle` 的含义不变：`board.idle` 是没有 agent 的工作区名单（空闲工作区卡片也读它），不是存储清理的数。

`board.machines`（数组，#2612）是 Herdr 里存的远程机器，按 `herdr machine list` 的顺序，没有存任何机器时为 `[]`。后台 `machines` 线程（`jobs/machines.py`）每 30 秒并行查一遍每台启用的机器（`herdr --machine <label> api snapshot`，每台限时 8 秒），快采集和读 `/api/board` 都不等它；每处重建看板都经 `PollLoop.machines_snapshot()` 带上它。每项的字段：

- `label`、`target`：Herdr 里机器的名字和 SSH 目标。远程窗格号写成 `<label>/<远程窗格号>`（如 `host-a/w1:p2`），写法的唯一出处是 `common/remote_ids.py`。
- `state`：`checking`（启动后还没查完第一圈）、`online`（最近一次成功）、`offline`（最近一次失败）、`disabled`（Herdr 里停用，不去连）。
- `last_ok_at`、`last_try_at`：最后一次连上、最后一次尝试的时刻（UTC，`Z` 结尾，到秒）；从没连上过 `last_ok_at` 为 `null`。
- `seconds`：最后一次成功的耗时（秒，保留两位）。
- `error`：最后一次失败的一行原因（已脱敏，最多 120 字），成功后为 `null`。
- `agent_count`：最后一次连上时的 agent 数；`offline` 时是最后一次连上时的数，从没连上过为 `null`。
- `agents`（#2615）：这台机器上未归属的远程 agent 行，字段与项目 `all_agents` 里的行相同，见下文「远程 agent」。
- `assigned`（#2615）：这台机器上归到本机项目的远程 agent，每项只有 `pane` 和 `project`（工作区号），只指路、不带行。在线时 `agent_count` 等于 `agents` 与 `assigned` 的条数之和。

`machines` 不在 `board` 的 `required` 里（同 `rail_pins`）：没有这个字段的看板当作 `[]`。

#### 远程 agent（#2615）

远程机器上的 agent 也进看板数据，但不进本机快照。

- **窗格号写法**：`<机器>/<远程窗格号>`，如 `host-b/wZ:p2`；远程工作区号同样写成 `<机器>/<远程工作区号>`。拼法只用 `common/remote_ids.remote_id`。本机和远程有同号窗格（都有 `w3:p1`）时是两行，`pane` 分别是 `w3:p1` 和 `host-c/w3:p1`。
- **归属规则**：后台 `machines` 线程每圈读本机各项目协调目录下 `lead.md` 的 `Worker prefix:`，得到「前缀 → 本机工作区号」表（按修改时间缓存，放进 `Machines.snapshot()` 的 `prefixes`，建板不读盘）。名字形如 `<前缀>-<其余>`、前缀在表里的远程 agent 归到该工作区（`domain/remote.project_of`）；同一前缀出现在两个工作区时两边都不归；`lead-*` 名字一律不归（远程领队不会成为本机项目的领队）；无名 agent 不归。归到项目的行进该项目的 `all_agents`，名字里有单号的再挂到该工单行的 `agents`；其余是**未归属**，放在所在机器的 `board.machines[*].agents`。每个远程 agent 只出现在一处。
- **行的写法**：与本机行用同一个 `domain/workers.agent_row` 算，状态、`needs_you`、`decide`、`alert`、`label` 的公式相同；工单标题和角色按归属工作区查。另带六个可选键（本机行没有）：`machine`（机器名）、`remote`（恒为 `true`）、`machine_offline`（该机最近一次没查通）、`machine_last_ok_at`（该机最近一次查通的时刻，与 `board.machines` 里同一台的 `last_ok_at` 相同）、`project`（归到的工作区号，未归属为 `null`）、`remote_workspace`（远程写法的工作区号，供排查）。未归属的行 `brief` 为空，`role` 只按名字判。
- **状态和状态栏**：`for_seconds` 的起点由 `machines` 线程记：第一次见到时 `exact` 为假，状态变了从变的那一圈起算。模型、上下文、额度读远程窗格的状态栏（`herdr --machine <机器> agent read <窗格> --source detection`）：`working` 每 30 秒、其余每 120 秒、状态变了当圈补读；每台每圈连快照带读屏限时 20 秒，超了的留到下一圈。
- **连不上**：该机的远程行保留最后一次连上时的样子，`machine_offline` 为 `true`，`for_seconds` 按原起点继续涨；不删行、不当成 agent 没了，也不添异常。机器从 Herdr 的机器名单里删掉后，它的行才消失。
- **计入哪里**：归到项目的远程 agent 计入该项目的 `agents`、`working` 和 `summary` 的计数，也进异常与 `anomaly_since`、领队健康里的「工单上有工人」、CI 任务挂的工人，以及读这些看板行的简报和推送。未归属的不计入任何项目和 `summary`。
- **不进哪里**：远程 agent 不进本机快照（`Poller.snap`），所以发话核对、自动通知的快照、自动续跑、清理、会话记录定位都碰不到远程窗格。读远程状态栏只在 `machines` 线程里做，快采集和读 `/api/board` 不因远程多等。
- **发话（#2617）**：`/api/reply` 能发给远程 agent：该机 `state` 为 `online`、且该窗格在该机最后一次快照的 agents 里时，在请求线程里经 `herdr --machine <机器> agent prompt <远程窗格号> <文字>` 发（限时 20 秒，不拿 `Poller.lock`）；机器不是 `online`（或看板不认识这台机器）回 403「这台机器现在连不上，没有发」，窗格不在名单里回 403「这个窗格不在当前快照里，等一轮刷新后再试」。发件箱条目的 `project` 由 `domain/remote.outbox_project` 定：归到有领队的项目时是该项目的工作区号，否则是 `<机器>/`。远程发话 Herdr 接受即 `delivered`、`proof` 为 `a`；任何跑过以后的失败（超时、SSH 断线、远程 Herdr 没起）都当「可能已打字」直接进 `uncertain`（不进 `verifying`、`pending_retry`，看板自己不再发），`screen_tail` 在请求线程里经远程读屏取。发送日志 `sends.jsonl` 对远程多记 `machine`，`pane` 写远程本地号。快采集的放行一律跳过远程条目（远程的 `held_for_idle` 条目由下一条的 `remote-send` 线程发）。`/api/focus` 对远程窗格回 400「远程机器上的窗格不能从看板切过去」，不切窗格、不抬本机终端。只读实例照旧不发话。
- **远程条目挂在哪、谁发（#2622）**：`project` 是有领队的项目的远程条目照旧在那个项目的 `lead.held` 里；`project` 为 `<机器>/` 的挂在 `board.machines[*].held`（结构与 `lead.held` 相同，没有条目时为 `null`）。每条只挂一处。Owner 的「再发一次」「领队收到了」「不发了」（`/api/outbox-retry|confirm|abandon`）对两处的条目一样可用。远程的 `held_for_idle` 条目由后台 `remote-send` 线程发：Owner 点的「再发一次」（带 `retry_of`）、撤回窗口过了的答题和按键、Herdr 确定没打字后到期的重试，不等本机空闲、不进快采集；线程每秒看一圈，每台机器同一时刻最多发一条、按建立先后，各机在线程池里各自限时，一台卡住不拖累别的机器和本机。刚由 `/api/reply` 放进来的条目归请求线程发，不抢；这类条目等了 60 秒还在（请求线程中途出错，一个字没打）就改 `undelivered`、原因「没有发出去」，不调 Herdr。发之前先看该机最近一次状态：不是 `online`（或看板不认识这台机器）就不跑 Herdr，条目直接 `undelivered`，原因「<机器> 连不上，没有发」，Owner 可以等机器连上再点「再发一次」；在线就经 `herdr --machine` 发，失败照上一条进 `uncertain`。`/api/health` 的 `threads.remote-send` 是这个线程的心跳。只读实例不起这个线程。
- **答题（#2618）**：远程 agent 状态是 `blocked` 时，`machines` 线程每圈在该机的任务里读一次它的可见屏（`herdr --machine <机器> agent read <窗格> --source visible`，限时 8 秒，算进该机每圈 20 秒），用本机领队读屏同一个 `screen_dialog.parse` 解析；解析出单选对话框时行带可选键 `dialog`（`tool_id`、`header`、`question`、`options`，与本机领队屏幕对话框逐字相同），不是 `blocked`、解析不出或机器连不上时不带。`/api/answer-dialog` 的 `pane` 可以是远程窗格号：锁里看该机最后一次快照，机器不在线、窗格不在快照里或 `agent_status` 不是 `blocked` 回 409「问题已更新」（不跑 Herdr）；放锁后在请求线程里当场重读远程可见屏，题目变了、屏幕上没有对话框或读不到同样回 409「问题已更新」；核对通过、选项号合法才放一条 `dialog_key` 条目（`text` 为选项号加 1，`question_id` 为 `tool_id`，`project` 由 `outbox_project` 定），照旧先进 5 秒撤回窗口，窗口过后由 `remote-send` 线程发。按下去之前再读一次可见屏：题目变了或没有对话框 → `abandoned`、原因「问题已更新」，读不到 → `undelivered`、原因「读不到屏幕，没有按」，都不按键；Owner 对按键点「再发一次」也先过这一步。按键失败照远程发话进 `uncertain`，不自动重按。

### 2. 分块数据格式（board-blocks.schema.json）

供 R11b 与 R10 使用的按版本增量拉取格式：

- **心跳块（top）**：仅包含 `updated_seconds`、`collected_seconds`、`started_seconds`、错误信息与当前设备允许的操作能力列表 `can`（供 R3b 权限判断）。`top` 块不输出任何汇总数字。
- **项目与区段分块**：按「项目 × 区段」建立索引，区段包括 `rows`、`all_agents`、`lead`、`glance`、`requests`、`done_log`、`asks`、`actions`、`anomalies`。每个数据块附带独立版本号 `v`。内容未变更时版本号保持不变；前端请求携带本地版本号，服务端仅返回发生变更的分块。
- **条目计数规范**：计数统一由前端 `countsOf` 函数统计，服务端不直接输出计数值。`asks`（待你回答）、`actions`（待你操作）、`anomalies`（异常）三类数据块必须输出带有稳定 `key` 与说明原因 `reason` 的条目。对于发件箱中的「不确定」与「未送达」条目，`actions` 块中各自输出一条记录，原因分别为「这句话可能没送到」与「这句话没送到」，并附带窗格最后 12 行屏幕输出与三个可选动作（`resend`、`received`、`drop`）。

### 3. 发件箱条目格式（outbox-item.schema.json）

供 R16 发送链与 R10 状态统计使用，严格遵循重构计划附录 E.9 发送链状态表：

- **状态标识（10 种）**：
  - `withdraw_window`（撤回窗口）：答案提交后 5 秒内可撤回。在暂存条中显示，不计入待你操作。
  - `held_for_idle`（等领队空闲）：领队处于忙碌或已有暂存内容时进入等待队列，领队空闲满 3 秒后合并放行。不涉及题目，不计入待你操作。
  - `sending`（发送中）：放行后写入发送编号并提交执行。
  - `pending_retry`（待送达）：确定未打字的情况，30 秒后自动重试，最多重试 3 次。
  - `verifying`（核对中）：等待目标窗格产生送达证据，最长等待 120 秒。
  - `uncertain`（不确定）：无法确定是否送达，仅由用户人工确认。原位展示窗格屏幕末尾 12 行，提供「再发一次」「领队收到了」「不发了」三个选项。计入一条待你操作，原因「这句话可能没送到」。
  - `undelivered`（未送达）：终态。对话消息计入待你操作，原因「这句话没送到」；问题答案退回待你回答。
  - `withdrawn`（已撤回）：终态。答案退回待你回答；对话不计入。
  - `abandoned`（已放弃）：终态。答案退回待你回答；对话不计入。
  - `delivered`（已送达）：终态。答案进入已回答待确认；对话不计入。
- **条目属性**：包含条目编号 `id`（前端生成用于去重）、放行发送编号 `send_id`、项目 `project`、目标窗格 `pane`、发送类型 `kind`、关联问题 `question_id`、当前状态 `status`、状态变更时间 `status_at`、重试次数 `attempts`（最多 3 次）、重发关联 `retry_of`、送达证据 `proof`（`a` 本进程调用成功、`b` 窗格对话出现相同内容、`owner` 人工确认）以及屏幕内容 `screen_tail`。可选的放弃原因 `abandon_reason`（#1449）：只有 `abandoned` 才有，其余为空；钩子题被终端先答时为「终端已先回答：<答案>」。

### 4. 服务健康数据（endpoints/health.schema.json）

覆盖 `/api/health` 接口返回的数据结构（`web.health.health_payload`）：

- **不拿大锁**：该接口独立计算，绝不拿 `poller.lock`。
- **顶层状态**：
  - `ok`：布尔值。当且仅当所有线程无 `stalled` 且大锁未被持有超过 300 秒时为 `true`。
  - `threads`：各后台常驻线程运行状态字典（键为线程名），包含 `state`（`ok`、`stalled`、`waiting`）、`step`（当前步名）、`step_seconds`（当前步耗时）、`since_round_end_seconds`（距上一轮结束秒数）、`limit_seconds`（当前步或等待限值）。
  - `lock`：大锁状态，包含 `holder`（持有线程名或 `null`）与 `held_seconds`（持锁秒数）。
  - `store`：存储层状态（`store.db.status()`）。
  - `started_seconds`：服务启动以来的秒数。
- **保护原则**：接口不输出调用栈与本地文件路径；调用栈仅写入服务日志。

## 格式变更规则

1. **格式可以直接修改**：格式可以直接改，页面类型从格式说明生成，对不上就编不过。任何前端页面需要读取的数据变更（包括新增字段、类型调整或字段重构），在同一工单内同步更新对应的 schema 文件，并在 `docs/contract/examples/` 对应的示例文件中补充示例数据。
2. **修改必填项或结构调整**：删除已有字段、变更字段类型、或修改 `required` 必填项列表时，递增该 schema 顶层的 `x-schema-version` 版本号。
3. **自动化校验**：提交前必须通过 `python3 -I tools/contract_check.py --self-test` 检查所有 schema 与示例的自洽性。
