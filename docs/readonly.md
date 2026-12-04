# 只读运行模式与白名单机制

本文档说明看板的试运行只读开关、命令白名单、副本启动方式及安全保障机制。

## 1. 只读开关做什么

设置环境变量 `ORCBOARD_READONLY=1` 后，看板实例进入严格的只读模式：

- **禁止终端交互**：禁止向窗格输入、发话或切换焦点（拒绝 `herdr agent prompt`、`send-keys`、`focus`）。
- **禁止清理动作**：禁止关闭窗格或标签页（拒绝 `herdr pane close`、`herdr tab close`）。
- **禁止模型调用**：`infer.call_model` 直接拒绝；`_fetch_agy_models` 返回空列表；`_direct_key` 不读取钥匙串凭据。
- **HTTP 接口防护**：所有 POST 请求直接返回 `403 {"error": "只读实例，不做任何动作"}` 且不读取请求体；凡携带转发头（如 `X-Forwarded-For`、`Tailscale-*`）的请求一律返回 403 拒绝远程访问。
- **页面标记**：页面心跳旁常亮「只读」标记，悬停提示「只读实例：不发话、不清理、不调模型」。

## 2. 命令白名单

只读模式对所有外部子进程执行强制白名单拦截。白名单规则在 `readonly.py` 中统一维护，表外命令一律拒绝并抛出 `ReadOnlyRefused`（继承自 `OSError`）：

| 命令类别 | 允许执行的形状 | 来源与用途 |
|---|---|---|
| `herdr` | `herdr api snapshot` | 读取所有 agent 快照（`orc/base/_herdr.py`） |
| `herdr` | `herdr agent read\|list\|get` | 读取 agent 输出与信息（`orc/base/_herdr.py`、`resources.py:1723`、`:2558`） |
| `herdr` | `herdr pane list\|process-info\|read` <!-- copy-ok: 命令名 --> | 查看窗格与进程状态（`resources.py:2370`、`:2388`、`watcher.py:228`、`orc/base/_herdr.py`） |
| `herdr` | `herdr tab get\|list` | 查看标签页信息（`resources.py:2590`） |
| `git` | `git -C <目录>` 后跟 `status`、`diff`、`diff-tree`、`rev-parse`、`rev-list`、`log`、`merge-base`、`cat-file`、`remote get-url`、`worktree list`、`branch --show-current` | 只读查询仓库状态、分支、提交树与工作树（`watcher.py:584-746`、`resources.py`） |
| `gh` | `gh issue list\|view`、`gh pr list\|view`、`gh run list\|view` | 查询工单、PR 与 CI 运行状态（`watcher.py`、`ci_queue.py`） |
| `gh` | `gh api`（无 `-X`/`--method` 或值为 `GET`；且不含 `-f`/`-F`/`--field`/`--raw-field`/`--input`） | REST 接口只读查询（`watcher.py:312`、`ci_queue.py:730`） |
| 系统监控 | `ps`、`lsof`、`pgrep` | 进程与端口查询（`act/window.py`、`watcher.py`、`resources.py`） |
| 容器查询 | `docker container inspect` | 读取容器标签与配置（`resources.py:2795`） |
| 闲置检查 | `python3 ~/.claude/skills/lead/scripts/audit.py` | 运行领队闲置资源检查脚本（`resources.py:2558`） |
| 领队模型表 | `python3 ~/.claude/skills/lead/scripts/roles.py show\|history --json` | 读领队技能里生效的角色模型表（`roles_view.py:183`） |
| 此刻会用谁 | `python3 ~/.claude/skills/lead/scripts/roles.py now --json` | 读领队技能算出的此刻会用谁（`collect/roles_now.py`） |
| 优先级调整 | `nice -n <prio> <cmd>` | 降低后台检查子命令优先级（`resources.py:800`、`:3087`） |

一律拒绝的命令包括：
`herdr agent prompt|send-keys|focus`、`herdr pane close`、`herdr tab close`、`open`、`osascript`、`claude`、`agy`、`codex`、`security`、`git push`、`git fetch`、`git checkout`、`git worktree add|remove`、`docker stop|rm` 等。

用量采集在只读实例里不运行（两个工具的命令会写它们自己的存储）。

网页推送在只读实例和副本里不发送（规则见 `docs/web-push.md`）。

## 3. 启动与副本制作

### 3.1 副本制作

使用 `tools/readonly_copy.py` 从线上或夹具状态复制一份脱敏的只读配置：

```sh
python3 tools/readonly_copy.py <源 state.json> <目标目录>
```

该工具会：
1. 写入目标目录 `state.json`：源目录有 `state.parts/` 时按主文件标记合并进副本（副本仍是不带标记的单个 `state.json`），将 `auto_notify` 设置为 `{"enabled": false}`（保留其他现有键），并彻底移除 `compose_held`；
2. 写入目标目录 `remote.json`：初始化为 `{"devices": [], "hosts": []}`；
3. 同步副本 `board.db`：若源目录存在数据库，通过 SQLite `.backup` 机制完整复制至目标目录；
4. 输出启动所需的环境变量与启动命令。

### 3.2 启动环境变量

只读实例须使用非线上路径与非生产端口（默认 7790）启动：

```sh
export ORCBOARD_READONLY=1
export ORCBOARD_STATE="<目标目录>/state.json"
export ORCBOARD_REMOTE_CONFIG="<目标目录>/remote.json"
export ORCBOARD_PORT=7790
python3 server.py
```

### 3.3 启动安全检查

只读实例启动时在创建任何线程前进行前置校验；任一项未满足则退出码为 2 并拒绝启动：
1. `ORCBOARD_STATE` 必须已设置且解析后的路径不得在 `~/.local/state/orcboard/` 线上目录下；
2. `ORCBOARD_REMOTE_CONFIG` 必须已设置且不得为默认路径 `~/.config/orcboard/remote.json`；若文件存在则其 `devices` 列表必须为空；
3. `ORCBOARD_PORT` 必须已设置且不能为 7788；
4. 若副本 `state.json` 存在，`auto_notify` 必须存在且 `enabled` 为 `false`；`compose_held` 必须不存在或为空。

## 4. `rec-bin` 记录型代理

`tools/rec-bin/` 提供了命令代理薄壳（覆盖 `herdr`、`gh`、`git`、`ps`、`lsof`、`pgrep`、`claude`、`agy`、`codex`、`security`、`open`、`osascript`）。

将 `tools/rec-bin` 置于 `PATH` 最前端后，每次调用均往 `$ORCBOARD_REC_LOG` 追加一行 JSON 记录（包含调用时刻、`argv`、`cwd`、是否在白名单中）。代理支持三种运行模式：
1. **真实透传模式**：设置了 `ORCBOARD_REC_REAL_PATH` 且命令在白名单内时，在指定的路径中查找真实命令并透传执行；
2. **夹具模式**：设置了 `ORCBOARD_REC_FIXTURES` 时，按照夹具目录回放固定输出；
3. **拒绝模式**：若未在白名单内或无对应配置，以退出码 97 退出，并在标准错误输出 `rec-bin: refused`。

## 5. 闲置资源

闲置资源模块（`resources.py`）在只读开关开启时，提供执行器层面的双重保护：

### 5.1 执行器保护闸

- **子进程执行器**：`Resources._run` 经 `readonly.guard_runner` 包装。开关关闭时原样透传执行；开关开启时每次调用前均经 `readonly.check_exec` 校验，不在白名单内的命令抛出 `ReadOnlyRefused`（继承自 `OSError`）。`resources.py` 各处现有的 `except OSError` 会将其作为普通失败处理，不中断服务，底层执行器调用次数为 0；
- **进程终止执行器**：`Resources._kill` 经 `readonly.guard_kill` 包装。开关开启时仅放行信号 0（用于探活），发送其他信号（如 `SIGTERM`）均抛出 `ReadOnlyRefused`，底层 `kill` 执行器调用次数为 0。

### 5.2 放行与拒绝的命令

- **放行的读命令**：
  - `herdr agent list|get`、`herdr pane list|process-info`、`herdr tab get`；
  - `git -C <目录>` 的 `rev-parse`、`worktree list`、`status`、`merge-base`、`rev-list`、`cat-file`、`diff-tree`、`log`、`branch --show-current`；
  - `gh pr list`；
  - `ps`、`lsof`、`pgrep`；
  - `docker container inspect`；
  - 前缀带有 `nice` 的上述只读命令。
- **一律拒绝的变动操作**：
  - 关闭标签页：`herdr tab close`；
  - 关闭窗格：`herdr pane close`；
  - 删除工作树：`git worktree remove`；
  - 停止与删除容器：`docker stop`、`docker rm`；
  - 终止进程：发送非 0 信号（`SIGTERM`、`SIGKILL`）。

### 5.3 `audit.py` 放行与约定

- 闲置资源检查通过 `[sys.executable, str(AUDIT_SCRIPT)]`（即 `~/.claude/skills/lead/scripts/audit.py`）启动；
- 白名单仅在解释器为 Python 且第一个参数精确匹配 `AUDIT_SCRIPT` 时放行，其他任何 Python 脚本或命令行调用一律拒绝；
- `audit.py` 脚本文件头已明确声明「列出……而不改变它们」（without changing them）；
- 注意 `audit.py` 自身启动的子命令（如在途单 #702 中通过 `PATH` 前置的 `gh` 计数包装 `tools/gh-count/gh`）作为其子进程运行，不经过看板的执行器闸门，因此其只读性由 `audit.py` 自身的约定保障，该包装无需且不加入看板白名单。

### 5.4 页面与接口表现

- 开关开启时，`/api/resources` 查询与检查依然正常完成并展示列表；
- 页面点击清理时，HTTP POST 请求已被只读模式拦截并返回 403；
- 若出现非 POST 途径调用清理，执行器保护闸也将阻止任何变动操作，实现第二道保险。

## 6. 后续工作

以下功能依重构计划由后续工单承接：
- **R5**：将 `ORCBOARD_CONFIG` 配置文件校验接入 `readonly.startup_problems`；
- **R6**：状态备份脚本改用 `sqlite3 .backup`。
