# 命令调用规范（骨架）

每个命令的条目到换那一块时填；这里先定全产品共用的规矩。原因见 [ADR 0007](../adr/0007-one-entry-per-capability.md)。

## 形状

`orcboard <组> <词> [参数]`

| 块 | 组 |
|---|---|
| 入口和安装 | 不带组，就是今天 `orcboard` 的老词：不带词、`start`、`stop`、`restart`、`status`、`open`、`logs`、`run`、`autostart`、`hooks`、`doctor`、`tunnel`、`ui-build`、`lead`、`lead-loop` |
| 技能自装 | `skills` — 把 OrcBoard 仓库自有技能装到本机 AI 工具目录并查托管状态 |
| 底座 | `term` / `ai` — 终端、各家 AI 的工具表 |
| 防泄露 | `privacy` |
| 派工 | `dispatch` |
| 检查 | `check` |
| 交办 | `owner` |
| 接力 | `relay` |
| 清理 | `clean` |
| 看守 | `watch` |
| 网页 | `web` |

组名已定；每个组的词和条目到换那一块时填。

## 输出

- 默认：给 AI 读的文字行，行首一个小写词加冒号，一行一件事。
- `--json`：标准输出只有一个 JSON 对象，格式在 `docs/contract/` 里有 schema。
- 不往标准输出打进度。进度和提示走标准错误。

## 退出码（全产品一张表）

| 码 | 意思 |
|---|---|
| 0 | 成功 |
| 1 | 查过了，结果是不行（被拒、有命中） |
| 2 | 用法错，或者输入读不了 |
| 3 | 被闸拦下或撞车，要领队处理 |
| 4 | 数据本身不合法（表坏了、文件不合约定） |
| 5 | 外部工具（终端工具、GitHub）出错，可以重试 |

## 失败

- 标准错误第一行：固定的小写词加冒号，后面是一句人看得懂的原因。
- 带 `--json` 时，标准输出给 `{"ok": false, "error": {"code": "<词>", "message": "<原因>"}}`。
- 例外（用法错不出 JSON）：参数解析器报的用法错、`orc.entry.main` 未识别的词，即使带了 `--json` 也只打标准错误（第一行 `usage:`），标准输出保持空，退出码 2。

### `TerminalError` 与退出码

| `TerminalError.kind` | 退出码 | 说明 |
|---|---|---|
| `invalid`、`unsupported` | 2 | 参数不合法或本批次不支持 |
| `gone` | 1 | 终端或 AI 不存在 |
| `readonly` | 3 | 只读实例拒绝写操作 |
| `missing`、`not_running`、`timeout`、`error`（及未列入的种类） | 5 | 外部终端工具缺失、未启动、超时或出错 |

## 会撞车的写入

带上「我看到的那一版」的指纹；和现在的不一样就拒绝，退出码 3。

## 环境变量

一张总表（待填）。默认端口只写一处。

## 每个命令的条目（模板）

- 命令：
- 做什么（一句）：
- 参数：
- 文字输出的行首词：
- `--json` 的 schema：
- 会用到的退出码：
- 会写哪些文件：

### `orcboard term list`

- 命令：`orcboard term list [--project <名>] [--here] [--json]`
- 做什么（一句）：列出终端状态快照，可按项目名称或当前工作区过滤。
- 参数：`--project <名>`（按项目名称过滤）、`--here`（只列出 `HERDR_WORKSPACE_ID` 所在工作区的终端）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`term:`（每行 `term: <ref>\t<name>\t<kind>\t<status>\t<project>`，`None` 和空串写 `-`；没有终端时不输出）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-list.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只读）。

### `orcboard term show`

- 命令：`orcboard term show <target> [--json]`
- 做什么（一句）：按终端编号或 AI 名字查看单个终端的状态与进程信息。
- 参数：`<target>`（终端编号或 AI 名字，必填）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`ref:`、`name:`、`kind:`、`status:`、`project:`、`cwd:`、`group:`、`group_size:`、`shell_pid:`、`foreground:`（`None` 和空串写 `-`；`foreground:` 行只写 `<pid> <name>`，不输出完整命令行）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-show.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只读）。

### `orcboard term read`

- 命令：`orcboard term read <target> --source <visible|recent|recent-unwrapped|detection> [--lines <n>] [--json]`
- 做什么（一句）：按指定来源读取单个终端的屏幕文字。
- 参数：`<target>`（终端编号、AI 名字或 `<machine>/<pane>`，必填）、`--source`（必填，无默认值，取 `visible`、`recent`、`recent-unwrapped`、`detection` 之一）、`--lines <n>`（最近行数，非负整数）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：无（文字输出就是原样屏幕，直接写到标准输出，不加行首词；这是调用规范「行首一个小写词加冒号」的唯一例外）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-read.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只读）。

### `orcboard term send`

- 命令：`orcboard term send <target> <text> [--confirm] [--timeout <秒>] [--json]`
- 做什么（一句）：向终端 AI 发送文本（去掉首尾空白），可选等待其进入 `working` 状态；经看板发的话会进发话记录，经这个命令发的不进（今天领队直接敲 herdr 也不进，这一点不变；本命令不限长度、不记发话记录、不遮密钥）。
- 参数：`<target>`（终端编号、AI 名字，或未带 `--confirm` 时的 `<machine>/<pane>`，必填）、`<text>`（要发送的文字，必填；以 `-` 开头的话会被当成选项，需先写 `--` 再写话，例如 `orcboard term send <target> -- "- 先做 A"`）、`--confirm`（发送后等待进入 `working` 状态，仅限本机目标）、`--timeout <秒>`（默认 60，只在带 `--confirm` 时用于等待）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`sent:`（`sent: <target>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-ack.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。同一个 `timeout:` 词，`wait` 等到超时退出 1、`send` 退出 5：`send` 退出 5 且词为 `timeout` 时话可能已经发出去了（带 `--confirm` 等不到 `working` 时话已进了对方窗口；发话子进程超时时是否发出不确定），这时不要直接重发，先用 `orcboard term read` 查看屏幕确认。失败信息里不带发出去的话（会替换为 `<text>`）。
- 会写哪些文件：无（不写发话记录；经看板发的话才进发话记录，经这个命令发的不进）。

### `orcboard term keys`

- 命令：`orcboard term keys <target> <key> [<key>…] [--json]`
- 做什么（一句）：在单次调用中向终端依次发送一个或多个按键。
- 参数：`<target>`（终端编号、AI 名字或 `<machine>/<pane>`，必填）、`<key>`（至少一个按键名，不含空白，可写多个）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`pressed:`（`pressed: <target> <空格连起来的键>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-ack.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只向终端发送按键）。

### `orcboard term wait`

- 命令：`orcboard term wait <target> --timeout <秒> [--until <状态>]… [--json]`
- 做什么（一句）：等待本机终端 AI 达到指定状态之一，在时限内到达输出状态，超时退出 1。
- 参数：`<target>`（本机终端编号或 AI 名字，必填）、`--timeout <秒>`（必填，非负超时秒数）、`--until <状态>`（期望状态，可写多次，可选 `idle`、`working`、`done`、`blocked`、`unknown`；不写时默认为 `idle`、`done`、`blocked`）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`status:`（到达状态时输出 `status: <状态>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-wait.schema.json`（失败或等到超时时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`timeout`：等到超时仍未到达目标状态，查过了、结果是没到；或 `gone`；注意同一个 `timeout:` 词，`wait` 等到超时退出 1、`send` 退出 5）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、外部命令卡死超时 `timeout`、`error`）。
- 会写哪些文件：无（只读等待）。

### `orcboard term close`

- 命令：`orcboard term close <target> [--whole-group] [--json]`
- 做什么（一句）：关闭本机终端窗格或其所在整组标签页。
- 参数：`<target>`（本机终端编号或 AI 名字，必填）、`--whole-group`（关闭目标所在的整个标签页；标签页里只有一个窗格时默认也会整页关闭）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`closed:`（`closed: <target>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-ack.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`：没有这个终端）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只关闭目标终端窗格或标签页）。

### `orcboard term open`

- 命令：`orcboard term open <name> --cwd <目录> (--here | --project <名>) [--kind <类型>] [--prelude <行>] [--focus] [--timeout <秒>] [--title <标题>] [--json] [-- <命令> [<参数>…]]`
- 做什么（一句）：在当前工作区或指定项目工作区新开标签页，并按需执行前置命令、运行命令行或启动 AI。
- 参数：`<name>`（终端或 AI 名字，必填）、`--cwd <目录>`（工作目录，必填）、`--here` 与 `--project <名>`（工作区二选一，互斥必填：`--here` 使用 `HERDR_WORKSPACE_ID` 所在当前工作区，`--project <名>` 按项目名或工作区编号打开，不新建工作区）、`--kind <类型>`（启动的 AI 类型，如 `claude`、`codex`；未带 `--` 时传空参数列表启动 AI）、`--prelude <行>`（在启动目标命令或 AI 前先在窗格中执行的一行前置命令）、`--focus`（打开后切到前台聚焦，默认不切走焦点）、`--timeout <秒>`（启动超时秒数，默认 `30`）、`--title <标题>`（标签页标题，默认用 `<name>`）、`--json`（输出 JSON 对象）、`-- <命令> [<参数>…]`（可选的启动命令或传给 `--kind` 的 AI 参数列表，允许以 `-` 开头；未带 `--` 且未给 `--kind` 时仅开 shell 窗格）。
- 文字输出的行首词：`opened:`（`opened: <ref>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/term-open.schema.json`（失败时 `docs/contract/schemas/commands/term-error.schema.json`；例外：用法错不出 JSON，即使带了 `--json` 也只打标准错误，第一行 `usage:`，标准输出空，退出 2）。
- 会用到的退出码：0、1（`gone`：新窗格打开后立即消失）、2（用法错、`invalid`、`unsupported`）、3（`readonly`）、5（`missing`、`not_running`、`timeout`、`error`）。
- 会写哪些文件：无（只新建终端标签页并在需要时运行命令或启动 AI；失败时回滚关闭半截标签页）。

### `orcboard lead`

- 命令：`orcboard lead <project> [--hc | --backend <hc|herdr>]`
- 做什么（一句）：在指定项目的工作区（不存在时按主检出新建）启动领队 Claude Code 并发送 `/lead`（若目标后端已有当前领队则启动继任者并发送 `/lead succeed <当前窗格>`）。
- 参数：`<project>`（项目名或工作区编号，必填，可位于选项前后）、`--hc`（等价于 `--backend hc`，与 `--backend herdr` 互斥）、`--backend <hc|herdr>`（显式指定终端后端，支持 `--backend=hc`；优先级为 CLI 参数 > 环境变量 `ORCBOARD_TERMINAL_BACKEND` > 项目协调目录 `dispatch.json` 的 `"backend"` 键 > 默认自动路由）。
- 文字输出的行首词：无（状态与报错直接输出标准错误或标准输出）。
- `--json` 的 schema：无（交互式启动命令，不设 `--json`）。
- 会用到的退出码：0（启动并发送指令成功）、1（读取终端失败、后端配置值非法、项目缺少 Git 仓库或启动或发送失败）、2（用法错、缺少 `<project>`、参数冲突或未知参数）。
- 会写哪些文件：无本地文件（只读项目协调目录 `dispatch.json`，并在目标终端后端新建工作区或标签页）。

### `orcboard lead-loop`

- 命令：`orcboard lead-loop [-- <claude 参数>…]`
- 做什么（一句）：在 hc 领队窗格内作为常驻外层循环运行 Claude Code：通过底座 `set_labels` 写入 `orc.session_id`，正常退出 `0` 时换新 UUID 更新标签并带 `"/lead"` 原地重启，非零退出或 60 秒内连续正常退出 3 次时熔断停止。
- 参数：`--` 之后原样透传给 `claude` 的参数列表（首轮为 `claude --session-id <uid> <参数…>`；第 2 轮起追加 `"/lead"`）。
- 文字输出的行首词：无（交互式会话输出直接透传 Claude Code；停止或熔断原因走标准错误 `lead-loop: …`）。
- `--json` 的 schema：无（交互式监督循环，不设 `--json`）。
- 会用到的退出码：0（正常结束）、1（60 秒内连续正常退出 3 次触发熔断或启动失败）、127（找不到 `claude`）或沿用 `claude` 的非零退出码。
- 会写哪些文件：无本地文件（仅经 `terminal.set_labels` 更新当前终端的 `orc.session_id` 标签）。

### `orcboard skills install`

- 命令：`orcboard skills install [--dir <目录>] [--json]`
- 做什么（一句）：把 OrcBoard 自有技能（`skills/lead`、`skills/catch-up`）原子安装到本机各 AI 工具目录（或 `--dir` 指定的目录）并写入 `.ng-managed.json` 托管标记；遇到未受 OrcBoard 托管的既有同名目录时拒绝覆盖并给出迁移指引。
- 参数：`--dir <目录>`（把目标根换成这一个目录，不写 `$HOME` 下三处根）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`installed:`（每项 `installed: <路径> (<短提交>)`）。
- `--json` 的 schema：`docs/contract/schemas/commands/skills-install.schema.json`（失败时输出 `{"ok": false, "error": {"code": "<词>", "message": "<原因>"}}`；例外：用法错不出 JSON，只打标准错误，退出 2）。
- 会用到的退出码：0（全部安装成功）、2（用法错或参数不合法）、3（目标位置存在未受 OrcBoard 托管的同名目录，未改动任何文件并给出备份/移出指引）、5（读取检出或写入技能目录失败并回滚）。
- 会写哪些文件：默认写 `~/.claude/skills/{lead,catch-up}`、`~/.codex/skills/{lead,catch-up}`、`~/.agents/skills/{lead,catch-up}` 及各自目录下的 `.ng-managed.json`（含 `managed_by`、`project_commit`、`content_hash`、`installed_at`）；传 `--dir <目录>` 时仅写 `<目录>/{lead,catch-up}`；不碰外部技能目录。

### `orcboard skills sync`

- 命令：`orcboard skills sync [--dir <目录>] [--json]`
- 做什么（一句）：按当前 OrcBoard 检出刷新已受 OrcBoard 托管的自有技能副本并清理源里已删除的旧文件；遇到未托管目录时同样拒绝覆盖并退出 3。
- 参数：`--dir <目录>`（把目标根换成这一个目录）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`synced:`（每项 `synced: <路径> (<短提交>)`）。
- `--json` 的 schema：`docs/contract/schemas/commands/skills-install.schema.json`（失败时输出 `{"ok": false, "error": {"code": "<词>", "message": "<原因>"}}`；用法错退出 2）。
- 会用到的退出码：0（同步成功）、2（用法错或参数不合法）、3（存在未托管同名目录，全部目标一处不动）、5（读取检出或写入失败并回滚）。
- 会写哪些文件：与 `orcboard skills install` 相同，采用临时 staging 目录准备与原子替换，失败回滚。

### `orcboard skills status`

- 命令：`orcboard skills status [--dir <目录>] [--json]`
- 做什么（一句）：只读检查目标根下自有技能的托管标记、已装版本和与当前检出的同步状态。
- 参数：`--dir <目录>`（只检查这一个目录）、`--json`（输出 JSON 对象）。
- 文字输出的行首词：`skill:`（每项 `skill: <路径>\t<状态>\t<托管方>\t<短提交>\t<说明>`）。
- `--json` 的 schema：`docs/contract/schemas/commands/skills-status.schema.json`（失败时输出 `{"ok": false, "error": {"code": "<词>", "message": "<原因>"}}`；用法错退出 2）。
- 会用到的退出码：0（全部目标都已由 `orcboard` 合法托管）、1（查过了，存在缺失或未受 OrcBoard 托管的目录）、2（用法错或参数不合法）、5（无法读取当前检出）。
- 会写哪些文件：无（只读）。
