# 命令调用规范（骨架）

每个命令的条目到换那一块时填；这里先定全产品共用的规矩。原因见 [ADR 0007](../adr/0007-one-entry-per-capability.md)。

## 形状

`orcboard <组> <词> [参数]`

| 块 | 组 |
|---|---|
| 入口和安装 | 不带组，就是今天 `orcboard` 的老词：不带词、`start`、`stop`、`restart`、`status`、`open`、`logs`、`run`、`autostart`、`hooks`、`doctor`、`tunnel`、`ui-build`、`lead` |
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
