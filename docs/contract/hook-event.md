# 实时推送钩子与看板之间的接口（#2224 / #2225）

Claude Code 钩子（由 #2225 的脚本转发）通过本接口把领队窗格的生命周期与工具调用事件即时送入看板内存状态（`jobs/live_state.py`），使 `/api/board` 在下一次读取时立即反映领队的状态、状态字与当前工具，不必等待后台 2 秒快速轮询周期。

## 核心原则：只改显示、不触发动作

- **只改显示**：事件只更新内存里的显示覆盖字段，**绝不**向终端发话、不答题、不修改发件箱（`act/outbox.py`）、不读写磁盘、不起任何子进程。
- **不拿大锁**：接入端在任何情况下都不获取 `Poller.lock`。内存状态使用每个实例自己的小锁，仅在更新或读取窗格字典时短时持有。
- **除门以外一律回 `200 {}`**：门拦截的请求回 `403`；通过门之后，无论事件被忽略、格式异常或内部处理抛出异常，回应状态码一律为 `200`、正文恰为 `{}`。
- **没有事件时逐字不变**：不修改 `board.build_board` 输出的看板结构；没有任何钩子事件或事件作废后，`/api/board` 的输出与改前逐字相同。

## `POST /api/hook/event`

### 请求头

| 请求头 | 含义 | 说明 |
|---|---|---|
| `Content-Type` | 内容类型 | 接受 `application/json`（带或不带 `; charset=…`） |
| `X-Herdr-Pane` | 窗格编号 | 例如 `w1:pL1`（来自环境变量 `HERDR_PANE_ID`）；缺失时事件不记 |
| `X-Hook-Sent-At` | 发送时刻 | 脚本启动时的 Unix epoch 秒（小数）；缺省、不可读或比收到时刻晚 5 秒以上时，改用看板收到时刻 |

### 请求体

请求体为 JSON 对象（schema 见 `docs/contract/schemas/actions/hook-event.schema.json` `$defs.body`），允许多余字段：

- `hook_event_name`（string，必填）：钩子事件名
- `session_id`（string，可选）：Claude Code 会话编号
- `transcript_path`（string，可选）：会话记录文件路径
- `cwd`（string，可选）：会话工作目录
- `tool_name`（string，可选）：工具名
- `tool_input`（object，可选）：工具输入参数（转发脚本已按需截短）
- `tool_use_id`（string，可选）：工具调用编号，用于匹配 `PreToolUse` 与 `PostToolUse` / `PostToolUseFailure`
- `agent_id`（string，可选）：子代理编号；非空时视为子代理事件，看板不记
- `turn_id`、`message_id`（string）、`index`（integer）、`final`（boolean）、`delta`（string）：只在 `MessageDisplay` 里有，见下面「正在写的文字」

### 回应

门通过后一律返回 HTTP `200`，`Content-Type: application/json; charset=utf-8`，正文恰为 `{}`。

## 门与请求处理（`web/handler.py`）

- 路由加入 `LOCAL_ONLY_PATHS` 与 POST 允许名单。
- **门（均返回 `403`）**：
  - 非本机 `Host`（`_host_ok` 拒绝）
  - 只读实例（`readonly.ENABLED`）
  - 经过转发头的远程请求（`self.remote is not None`）
  - 携带任意 `Origin` 请求头（包括看板自己的本机 Origin）
- **独立分支（在通用 `Content-Type` 检查与 `int(Content-Length)` 解析之前）**：
  - `Content-Type` 接受 `application/json` 带或不带 `; charset=…`。
  - `Content-Type` 不匹配、`Content-Length` 读不懂（如 `abc`）、超过 4 MiB（4,194,304 字节），或请求体不是合法 JSON 对象（如数组、字符串、截断 JSON）时，不解析或立即中止，设置 `close_connection = True` 并回 `200 {}`。
  - 除门以外的任何异常同样回 `200 {}`。

## 内存状态与事件规则（`jobs/live_state.py`）

### 事件表

| `hook_event_name` | 内存状态更新 |
|---|---|
| `UserPromptSubmit` | `status = "working"`，`turn_at = 事件时刻` |
| `PreToolUse` | `status = "working"`（若此前非 `working` 或无 `turn_at`，同时置 `turn_at = 事件时刻`）；更新 `tool`、`what`（复用 `collect.transcript_progress._claude_what`）、`tool_use_id`、`tool_at = 事件时刻`；若该 `tool_use_id` 不在已结束集合中则置 `tool_running = true`，否则为 `false` |
| `PostToolUse` / `PostToolUseFailure` | 将 `tool_use_id` 记入最近 64 个已结束 ID；若当前记录的 `tool_use_id` 与之相同，置 `tool_running = false` |
| `Stop` / `StopFailure` | `status = "done"`，`tool_running = false` |
| `MessageDisplay` | 不进 `jobs/live_state.py`（不在 `RECOGNIZED_EVENTS` 里）：接入端改交 `jobs/live_stream.py`，只更新「正在写的文字」，经 `/api/events` 推 `stream`，规则见下面「正在写的文字」 |

### 乱序与过期

- **乱序时间**：比该窗格当前内存状态 `at` 更早的事件不修改状态（已结束的 `tool_use_id` 仍会记入最近 64 个）。
- **已结束 `tool_use_id`**：每个窗格记录最近 64 个已结束的 `tool_use_id`；`PostToolUse` 先到而 `PreToolUse` 带着同一 ID 晚到时，不置 `tool_running = true`。
- **60 秒作废**：超过 60 秒没有新事件时，该窗格的内存状态作废，显示回到 Herdr 与后台轮询结果。

### 不记的情形

1. 带非空 `agent_id` 的事件（子代理工具调用）。
2. 缺少有效 `X-Herdr-Pane` 请求头。
3. 窗格不在当前领队集合内（如工人窗格、已退位 `-old` 的旧领队）。
4. 看板第一圈轮询完成（产出领队集合）之前到达的事件。
5. 领队集合里已知该窗格的会话记录路径，而事件的 `transcript_path` 与之不同（例如领队窗格里启动的 `claude -p` 继承了 `HERDR_PANE_ID`，其事件不能覆盖领队状态）。

## 正在写的文字（`MessageDisplay`，`jobs/live_stream.py`，#2590）

Claude Code 在领队终端里逐批显示一段回复时发 `MessageDisplay`。`web/handler.py` 的 `_handle_hook_event` 在 `hook_event_name == "MessageDisplay"` 时调 `poller.stream.ingest(pane, body)`，其余事件照旧交 `live.ingest`。门、请求体检查和 `200 {}` 回应与其他事件相同。它只改显示，不进 `/api/board`、`/api/peek`。

### 收下的条件（同时满足）

- 窗格在领队集合（`live.lead_paths()`，只有这一份）里，**且**集合里记着这个窗格的会话记录路径（不是 `None`），**且**事件的 `transcript_path` 规整后与之相同。与 `live_state` 不同：路径未知时也不收，因为领队窗格里起的 `claude -p` 会继承 `HERDR_PANE_ID`，消息写完时发一次 `index 0`、`final true` 的整段文字。
- `agent_id` 为空或没有。
- `message_id`、`turn_id` 是 1–128 字的字符串；`index` 是 0–100000 的整数（布尔不算）；`final` 是布尔；`delta` 是字符串。

不合条件的一律丢掉，回应照旧 `200 {}`，看板里什么都不留、不推 `stream`。

### 拼字与作废

- 每段消息按 `message_id` 一份：同一 `index` 重复到达只认第一次；乱序到达先存着，显示的文字只拼从 0 起连续的那几批，再过 `_clip(text, 4000)`。
- 「写完」：`final` 那批已到且前面各批齐了。单段原始文字累计超过 64 KiB 后不再存新批，只认带 `final` 的那批（到了就算写完，显示的文字早已截到 4000 字）。
- 写完 30 秒后作废；没写完的 60 秒没有新批作废；每个窗格最多留 4 段，多了丢 `started_at` 最早的。作废的那段之后再来的批不收。读快照和收事件时顺手清。
- 每个窗格另记最近 8 个 `turn_id` 各自第一批到达的时刻，给 `turn_started_at`。
- 显示的文字或「写完」状态变了才推一条 `stream`（格式见 `events.md`）。

### 锁

`ingest` 从头到尾持有 `_ingest_lock`；改字典时另持 `_lock`；放开 `_lock`、仍在 `_ingest_lock` 里调推送回调（回调只入队，不碰网络）。接入端各线程并发送来的批因此「改状态 → 推送拿 `seq`」整段串行；`snapshot()`（`hello.stream` 用）只拿 `_lock`。

## 领队集合与合入看板

- **领队集合同步（`jobs/poll.py`）**：每圈 `tick()` 建完看板后，在 `Poller.lock` 内把「现任领队窗格 → 会话记录路径（找不到时为 `None`）」通过原子引用替换交给 `self.live`。
- **合入唯一出处（`live_lead_fields`）**：`web/views.py` 的 `payload()` 对每个项目的领队调用 `live.live_lead_fields(pane, now, board_lead, herdr_since, transcript_tool_at)` 覆盖显示字段，不改 `self.board`：
  - **状态覆盖**：仅当看板算出的 `board_lead["status"]` 为 `working`、`idle`、`done` 之一，且没有 `quota`、`inferred_wait`、未在等待后台任务，且内存状态 `at` 晚于 `herdr_since` 时，覆盖 `status`、`label`（使用 `domain.lead.LEAD_LABEL`）和 `for_seconds`（`working` 从 `turn_at` 算，`done` 从 `at` 算）。`blocked`、推断状态、`needs_you` 和 `alert` 一律不改。
  - **工具覆盖**：仅当内存 `tool_at` 晚于 `transcript_tool_at` 时，覆盖 `activity` 的 `tool`、`what`、`tool_running`、`tool_seconds`；`said`、`said_seconds`、`read_seconds` 仍沿用会话记录值。

## 怎么装（#2225）

客户端脚本 `tools/hooks/live_event_hook.py`（只依赖 Python 标准库，另经仓库根目录导入同样只依赖标准库的底座 `orc.base.terminal`）由 `orcboard hooks on|off|status` 统一管理：

- **脚本行为**：
  - 经底座 `terminal.current_ref()` 读当前窗格，读不到或去空白后为空时直接退出 `0`，不发起任何网络连接；否则从 stdin 读钩子 JSON。
  - 只转发 `hook_event_name`、`session_id`、`transcript_path`、`cwd`、`tool_name`、`tool_use_id`、`agent_id`，以及 `tool_input` 中 `_claude_what` 用得到的 6 个键（`command`、`description`、`file_path`、`notebook_path`、`url`、`query`；每个字符串按字符截到前 2000 字）；不转发 `tool_response`、`prompt`。
  - 看板地址在运行时读取：`ORCBOARD_URL`，没有时取 `http://127.0.0.1:${ORCBOARD_PORT:-7788}`。
  - 携带 `Content-Type: application/json`、`X-Herdr-Pane`、`X-Hook-Sent-At`（脚本启动时的 `time.time()`），不带 `Origin`，POST 到 `/api/hook/event`；整个请求 0.5 秒超时，**绝不往 stdout/stderr 写任何字**，任何异常都退出 `0`。
- **设置条目**：装进 `~/.claude/settings.json` 的 `UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`PostToolUseFailure`、`Stop`、`StopFailure` 六个事件（不设 `matcher`），每组条目恰为：

```json
{
  "type": "command",
  "command": "/bin/sh -c 'python3 \"<主检出>/tools/hooks/live_event_hook.py\" 2>/dev/null; exit 0'",
  "timeout": 2,
  "async": true
}
```

- **命令与安装规则**：
  - `orcboard hooks on` 按 `live_event_hook.py` 标记识别已有条目并整条原地替换（位置不变），在 `UserPromptSubmit` 下与 `catchup_hook.py` 共存，别人的钩子条目原样保留；改前留一份 `settings.json.bak-<日期>` 备份。
  - `orcboard hooks off` 只删除带标记的条目；`orcboard hooks status` 要求六个事件都在、都是 `async: true` 且脚本文件存在才退出 `0`。
  - `install.sh` 第 4b 步按 `orcboard hooks status` 退出码决定是否执行 `orcboard hooks on`，重跑安装脚本会自动补装。`tools/doctor.py` 的 `answer hook` 一行保持只查 `PermissionRequest` 答题钩子。
  - 会话中途改动设置文件时，Claude Code 监听设置变更并在约 1 秒后热重载，当前运行中的会话下一回合即可触发新钩子，无需重启会话。

### 第四类：逐字显示钩子（#2591）

客户端脚本 `tools/hooks/stream_hook.py`（只依赖 Python 标准库，子进程另经仓库根目录导入同样只依赖标准库的底座 `orc.base.terminal`）装在 `MessageDisplay` 上，把终端要显示的每批字送给看板，同样由 `orcboard hooks on|off|status` 管。

- **为什么是「立刻返回」**：`MessageDisplay` 是同步钩子，终端等钩子返回才显示这一批；`"async": true` 对它不起作用，http 写法看板卡多久每行就晚多久。所以脚本读完输入就 fork、父进程立刻退出，子进程在后台发。
- **脚本行为**：
  - 父进程只做两件事：读完 stdin（最多 4 MiB，超出的整批丢掉不发）；`os.fork()` 后父进程 `os._exit(0)`（fork 失败也退出 `0`）。父进程不 import `json`、`http.client` 与 `orc.base.terminal`。当前窗格由子进程经底座 `terminal.current_ref()` 读取，判空后退出（不在 Herdr 内的会话多一次轻量 `fork`）。
  - 子进程：`os.setsid()`，把 0、1、2 号描述符换成 `/dev/null`；`terminal.current_ref()` 去空白后为空就退出 `0`，不发起任何网络连接；解析 JSON，只转发 `hook_event_name`、`session_id`、`transcript_path`、`turn_id`、`message_id`、`index`、`final`、`delta`、`agent_id`（不转发 `cwd`、`prompt_id`、`scratchpad_dir`）；携带 `Content-Type: application/json`、`X-Herdr-Pane`，不带 `Origin`，POST 到 `/api/hook/event`；看板地址同上（`ORCBOARD_URL`，没有时 `http://127.0.0.1:${ORCBOARD_PORT:-7788}`）；整个请求 1 秒超时，任何出错都退出 `0`，**绝不往 stdout/stderr 写任何字**。
- **设置条目**：`MessageDisplay` 一组（不设 `matcher`），条目恰为（`-I -S` 让 Python 启动快：本机 `python3 -c pass` 中位 9.1 ms，加 `-I -S` 3.7 ms；不写 `async`）：

```json
{
  "type": "command",
  "command": "/bin/sh -c 'python3 -I -S \"<主检出>/tools/hooks/stream_hook.py\" 2>/dev/null; exit 0'",
  "timeout": 1
}
```

- **命令**：
  - `orcboard hooks on` / `off` 四类一起装 / 卸；`orcboard hooks on --stream` / `off --stream` 只装 / 只卸逐字显示钩子，另三类一个字不动。按 `stream_hook.py` 标记识别、整条原地替换，别人的 `MessageDisplay` 条目原样保留，改前留备份。
  - `orcboard hooks status` 打四行；逐字显示钩子没装时那一行写「没装（`orcboard hooks on --stream` 装上）」，不影响退出码；装了但脚本不在、`timeout` 不是 1、带了 `async`、命令读不懂时退出非 0。`orcboard hooks status --stream` 只打这一行：装好退出 `0`，没装或装坏退出 `1`。
  - `install.sh` 第 4b 步只看不带 `--stream` 的 `hooks status` 退出码：单独关掉逐字显示钩子的机器重跑不会装回去；四类全没有的新机器照旧全装；另三类有一类坏了时跑 `hooks on`，四类一起装回（包括单独关掉的逐字显示钩子）。

**实测复核**（Claude Code 2.1.332，Linux，交互式会话，2026-11-30）：临时目录里 `orcboard hooks on --stream --settings <临时设置文件>` 写出条目（命令里的主检出路径换成实现分支的检出），`tmux` 里起 `env HERDR_PANE_ID=test:<组名> ORCBOARD_PORT=<端口> claude --setting-sources project --settings <临时设置文件> --model claude-haiku-5-5 --debug-file <日志>`，让它回 30 行。看板一侧用计划附录 A 的 `rec_server.py`（只记录收到的请求和时刻、回 `200 {}`），挂住用 `kill -STOP` 停住它（连接进内核队列、永不回应），没起就是端口没人听；没用真的 `server.py` 副本，因为它会去调真实的 `herdr`。

- **每批钩子耗时**（debug 日志 `Hooks: MessageDisplay [...] finished with status 0 (Nms)`）：
  - 看板正常：30 条，最小 5、中位 6、最大 16 ms；
  - 看板挂住：30 条，最小 5、中位 6、最大 14 ms；复跑一次（同时每 50 ms 采样进程）30 条，最小 5、中位 6、最大 17 ms；
  - 看板没起：30 条，最小 5、中位 6、最大 14 ms。
- **屏幕晚多少**（看板正常，每行「出现在屏幕上的时刻 − 看板收到含这一行的那批的时刻」，计划附录 A `analyze.py`）：中位 −0.005 s、最小 −0.009 s、最大 0.015 s。
- **30 行显示跨度**（只作参考，主要看模型出字快慢）：正常 3.35 s、挂住 3.14 s（复跑 8.97 s）、没起 3.36 s；不装钩子对照 3.43 s。
- **送到的内容**：看板正常时收到 30 批，全是 `POST /api/hook/event`，`index` 0–29 齐全、恰一个 `final: true`；各批 `delta` 按 `index` 拼起来 2791 字，和会话记录里那段逐字相同；请求体只有规定的键，头带 `X-Herdr-Pane`、`Content-Type: application/json`，没有 `Origin`。
- **会话记录**：四组装钩子的和不装对照的 `grep -c -i hook` 都是 6，`hook_non_blocking_error` 都是 0，钩子没往会话里加任何内容。
- **残留进程**：挂住复跑时每个子进程在 1 秒超时后自己退出（30 个子进程，活着最长 0.97 s），最后一批之后 0.95 s 起就没有 `stream_hook.py` 进程，2 秒后为 0；其余各组在最后一行出现后约 5 秒用 `ps` 查也为 0。

## 实测复核（#2225，Claude Code 2.1.332）

用 `claude -p --model haiku --setting-sources project --settings '<内联 JSON>' --debug-file <文件> --include-hook-events --output-format stream-json --verbose`（`HERDR_PANE_ID=w2:p1`，看板副本端口 `9925`、`ORCBOARD_URL` 经记录代理转到 `9925`；每轮分三次调用 `sleep 1`）在三种看板状态及不装钩子对照下实测：

- **每个钩子进入后台耗时**（`moved to the background (Nms)`，领队裁定阈值：中位 ≤ 5 ms、最大 ≤ 20 ms）：
  - 看板正常第 1 次：`[3, 6, 1, 1, 0, 1, 1, 1]` ms（最小 `0 ms`、中位 `1.0 ms`、最大 `6 ms`）
  - 看板正常第 2 次：`[3, 6, 0, 0, 1, 1, 0, 1]` ms（最小 `0 ms`、中位 `1.0 ms`、最大 `6 ms`）
  - 端口没人听：`[2, 1, 1, 0, 0, 1, 1, 0]` ms（最小 `0 ms`、中位 `1.0 ms`、最大 `2 ms`）
  - 挂住 socket（accept 并读走字节不回应）：`[3, 1, 0, 1, 0, 1, 1, 1]` ms（最小 `0 ms`、中位 `1.0 ms`、最大 `3 ms`）
- **工具调用准备时间**（`[Stall] tool_dispatch_start … permissionDecisionMs=N`）：
  - 看板正常第 1 次 `[4, 2, 1]`（中位 `2 ms`）、第 2 次 `[5, 1, 1]`（中位 `1 ms`）；端口没人听 `[4, 1, 2]`（中位 `2 ms`）；挂住 `[4, 2, 1]`（中位 `2 ms`）；不装钩子对照 `[4, 3, 1]`（中位 `3 ms`）。装与不装中位数差 `-1 ms` 至 `-2 ms`。
- **三处报错计数**（看板正常、端口没人听、挂住、不装对照）：
  - 会话记录 `hook_non_blocking_error`：均为 `0`；
  - `stop_hook_summary.hookErrors`（会话记录与 stream-json）：均为 `0`；
  - `--include-hook-events` 输出中的 `hook_no_verdict` 与 `stop-hook-error`：均为 `0`。
- **事件与会话记录**：看板正常时副本收到 `UserPromptSubmit`、3 次 `PreToolUse`、3 次 `PostToolUse`（均返回 `200 {}`，头带 `X-Herdr-Pane: w2:p1` 与 `X-Hook-Sent-At`；单回合 `claude -p` 结束时 CLI 退出会取消异步 `Stop`）。会话记录与不装钩子相比仅多出 Claude Code 自带的 `system/stop_hook_summary`（`hookErrors: []`、`hasOutput: false`），没有任何钩子添加的内容。
- **Stop 到达与记录写出时间差**（持久 `--input-format stream-json` 会话 3 个回合）：Stop 到达副本相对记录 `timestamp` 分别为 `+46.2 ms`、`+33.7 ms`、`+34.1 ms`（相对磁盘写出分别为 `-5.9 ms`、`+21.1 ms`、`+21.9 ms`）。
- **会话中途改设置**：修改 `.claude/settings.local.json` 后约 1 秒日志打印 `Settings changed from localSettings, updating app state`，同一会话下一回合直接触发全部 4 个钩子（各 `1ms`），无需重启。
