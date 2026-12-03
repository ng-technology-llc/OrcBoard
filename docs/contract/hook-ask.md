# 答题钩子与看板之间的接口（#1379，答题卡统一 T1）

钩子是 Claude Code 的 `PermissionRequest` 钩子，matcher 为 `AskUserQuestion`。原生提问卡照常出现在终端；钩子同时向看板登记这次提问，每秒心跳并取答案。看板一侧（#1380 T2）和设置安装（T7）都按本文实现，两边不共写文件。

客户端脚本：`tools/hooks/ask_card_hook.py`（只用 Python 标准库）。实测驱动：`tools/hooks/live_check.py`（不进 `tools/check.sh`，CI 机器上没有 claude）。

## 底线

- 任何出错的路径都是「exit 0、不输出」，把提问还给终端。只有看板明确给了 `answers`（allow）或 `decline`（deny）时才往 stdout 写 JSON，其余一律 stdout 为空。
- 交回的 `questions` 和 stdin 里的逐字相同（比对 JSON 序列化结果）；`answers` 的键只用 stdin 里存在的 `question` 原文，值一律字符串。

## 钩子的启动与退出

1. 读 stdin（Claude Code 给的 PermissionRequest 事件）。不是合法 JSON 对象、`tool_name` 不是 `AskUserQuestion`、环境里没有 `HERDR_PANE_ID`（不是 Herdr 里的会话）：exit 0，不输出，不联系看板。
2. 生成 `id`（随机 32 位十六进制）。PermissionRequest 的 stdin 没有 `tool_use_id`，所以卡片身份就是这次钩子进程：一次提问一个编号，重问是新进程、新编号。
3. 看板地址：`ORCBOARD_URL`；没有时取 `http://127.0.0.1:${ORCBOARD_PORT:-7788}`。
4. 向看板登记（见下），之后每秒重发同一个请求，既是心跳也是取答案；同时每秒看一眼 `transcript_path` 的大小，变了就读新增的行。
5. exit 0 的情况：看板回 `track: false`（首次或中途都一样）、看板回 403、首次登记连不上（2 秒内退出）、父进程变了、到 86000 秒、会话记录显示这次提问已结束、已交出答案或 `decline`。
6. 看板中途连不上（登记成功过之后）：不退出、不输出，每 2 秒重试直到 86000 秒上限；看板回来后下一次请求就是重新登记（每次都带全量字段）。
7. 整个脚本包在一层 try 里：任何意外异常 → exit 0、stdout 为空。

## `POST /api/hook/ask`

只限本机、不带 `Origin`；只读实例一律回 403（钩子收到 403 就退出，不重试）。

请求体（每次心跳都带全量字段，同一 `id` 重复发就是心跳，看板按全量字段覆盖登记）：

```json
{
  "id": "<32 位十六进制>",
  "pane": "<HERDR_PANE_ID>",
  "session_id": "<stdin 的 session_id>",
  "cwd": "<stdin 的 cwd>",
  "transcript_path": "<stdin 的 transcript_path>",
  "questions": [ "<stdin 里 tool_input.questions，原样>" ],
  "started_at": "<这次提问的开始时刻，UTC，形如 2026-01-05T09:00:00Z；心跳里不变>"
}
```

回应（HTTP 200）：

| 回应 | 钩子怎么做 |
|---|---|
| `{"track": false}` | exit 0（这个窗格不是任何项目的现任领队） |
| `{"track": true}` | 继续等 |
| `{"track": true, "answers": {"<问题正文>": "<字符串>"}}` | 输出 allow（见下）后 exit 0 |
| `{"track": true, "decline": "<给领队的话>"}` | 输出 deny（见下）后 exit 0 |

- `track` 必须恰为 `true` 才继续，缺省或别的值一律按 `false` 处理。
- `answers` 和 `decline` 同时给时，`answers` 优先。
- `answers` 经过钩子过滤后为空（键都不在 stdin 的 `questions[].question` 里）、`decline` 不是非空字符串：当作没有给，继续等。
- 部分作答照样交出（只带作答了的题）。多选的值是看板拼好的一个字符串（例如 `"单元测试, e2e"`）；钩子遇到非字符串的值时转成字符串，数组用 `, ` 连接。
- 403、其他非 200、读不懂的回应：登记前 → exit 0；登记成功后 → 403 退出，其余当作看板暂时连不上，按 2 秒重试。

### allow（看板给了 answers）

```json
{"hookSpecificOutput": {"hookEventName": "PermissionRequest",
  "decision": {"behavior": "allow",
    "updatedInput": {"questions": <stdin 里原样>, "answers": {"<问题正文>": "<字符串>"}}}}}
```

### deny（看板给了 decline）

```json
{"hookSpecificOutput": {"hookEventName": "PermissionRequest",
  "decision": {"behavior": "deny", "message": "<decline 原话>"}}}
```

领队收到的工具结果就是这句话。

## `POST /api/hook/ask-close`

钩子认出这次提问已经结束时报一次，回 `{"ok": true}`。请求体：

```json
{"id": "<同一个 id>", "by": "board" | "terminal" | "gone", "answers": {"<问题正文>": "<字符串>"}}
```

- `by: "terminal"`：钩子从会话记录里看到这次提问的 `tool_use`（`input.questions` 与 stdin 的相同）和对应的 `tool_result`，即终端先答（或按了 Esc）。`answers` 取自该记录行的 `toolUseResult.answers`；取消或没有结构化答案时不带 `answers`。起点是钩子启动时文件的大小，之前的旧提问不算。钩子最多尝试 5 次（间隔 2 秒），之后 exit 0。
- `by: "gone"`：钩子自己收尾，没有答案——父进程变了（会话退出）或到了 86000 秒上限。只尝试一次、不重试。
- `by: "board"`：留给看板自己用（看板先答、答案已交出）。钩子交出答案后不再报，看板靠会话记录核对（T3）。钩子本身不发这个值。

## 设置条目（T7 照抄）

装进 `~/.claude/settings.json` 的 `hooks.PermissionRequest`，matcher 为 `AskUserQuestion`，`timeout` 为 86400 秒（24 小时；脚本自己在 86000 秒收尾）：

```json
{
  "hooks": {
    "PermissionRequest": [
      {
        "matcher": "AskUserQuestion",
        "hooks": [
          {
            "type": "command",
            "command": "/bin/sh -c 'python3 \"<主检出>/tools/hooks/ask_card_hook.py\" 2>/dev/null; exit 0'",
            "timeout": 86400
          }
        ]
      }
    ]
  }
}
```

命令写成外壳（`/bin/sh -c`）一层，是因为脚本不在、`python3` 找不到文件时会以 exit 2 结束，而按 Claude Code 的钩子约定 exit 2 是「阻止」。实测（Claude Code 2.1.326，`live_check.py` 场景 5 的对照）：不加外壳、路径写错时，debug 日志记一条 `status code 2` 的错误，但原生卡照常出现、照常可答，提问没有失败；约定没有保证以后的版本也这样，所以外壳照样要加，让这类出错一律是 exit 0。外壳末尾的 `exit 0` 保证无论脚本怎么结束，退出码都是 0；`2>/dev/null` 不让错误输出混进来。脚本只在最后一次性写 stdout，所以脚本中途抛异常时 stdout 为空。外壳不要用 `exec`：钩子要靠父进程变化判断会话没了，外壳作父进程时，Claude Code 取消钩子后脚本能在下一秒发现自己成了孤儿并退出。

## 实测

`python3 tools/hooks/live_check.py`（需要本机装有 claude；临时目录里起交互会话，钩子只配在该目录的 `.claude/settings.local.json`，`ORCBOARD_URL` 指向假看板）逐项验证：卡立即出现、看板答、终端先答、两道题含多选和自己写、`decline` 的工具结果原文、脚本路径写错／脚本中途抛异常／输出半截 JSON 三种情况卡片照常可答、`--permission-mode auto`、`timeout: 86400` 在 debug 日志里的生效值。Claude Code 升级后可重跑。

## catch-up 提示钩子（#2193，`UserPromptSubmit`）

`tools/hooks/catchup_hook.py`（只用 Python 标准库）是 Claude Code 的 `UserPromptSubmit` 钩子，由 `orcboard hooks on|off|status` 与答题钩子、实时推送钩子一并管理（实时推送钩子见 [docs/contract/hook-event.md](hook-event.md)）。与答题钩子不同，**这条钩子不连看板**（不发 HTTP 请求），**只读 stdin 和会话记录文件**。

### 底线与外壳

- 任何情况下退出码恒为 `0`，绝不阻止 Owner 的输入。
- 安装进 `~/.claude/settings.json` 的 `hooks.UserPromptSubmit` 时同样包在 `/bin/sh -c 'python3 "<主检出>/tools/hooks/catchup_hook.py" 2>/dev/null; exit 0'` 外壳里（`timeout: 10`，无 `matcher`），确保脚本缺失或报错时仍是退出 `0`、stdout 为空。

### 在哪些情形不出声（exit 0，stdout 为空）

1. stdin 读不到、不是合法 JSON 对象，或缺少非空字符串 `prompt`。
2. `cwd` 在链接工作树里（向上找到最近的 `.git` 是文件而不是目录）：工人都在工作树里工作，避免误触发。
3. 本句是机器发来的消息：以 `tools/hooks/catchup_hook.py` 里的 `SKIP_RE` 正则或 `asks_ledger.py` 的 `NON_OWNER_PREFIXES` 开头。
4. `~/.claude/skills/catch-up/scripts/catchup.py` 不存在（`catch-up` 技能尚未投递到本机）。
5. 既不匹配问进度的说法（`tools/hooks/catchup_hook.py` 里的 `STATUS_RE` 正则），又未与会话记录里上一条真正的 Owner 发言相隔 ≥ 3600 秒（从 `transcript_path` 尾部按 64 KB 块倒着读，跳过 `isMeta`、`isCompactSummary`、`tool_result` 与上述机器消息；读不到记录或找不到上一条时仅跳过时间间隔判断，不挡问进度触发）。
6. 发生任何异常。

满足触发条件（问进度，或距上一条 Owner 发言 ≥ 3600 秒）时，向 stdout 输出一段纯文本附加上下文，提示模型回答前先运行 `python3 ~/.claude/skills/catch-up/scripts/catchup.py` 看全貌；回复里不贴简报原文，直接答 Owner 这句，有要 Owner 定或卡住要他出手的事一句带上。
