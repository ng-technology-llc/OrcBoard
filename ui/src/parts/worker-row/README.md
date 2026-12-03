# 工人一行与原位终端 (worker-row)

本目录提供工人一行（`WorkerRow`）、工人清单（`WorkerRows`）和原位展开的终端块（`TerminalBlock`）。
状态词口径来自 `model/rows.ts` 的 `workerStatus`（#431），读终端只经由 `api/peek.ts` 的 `usePeek`。

## 包含部件与入参说明

### 1. `WorkerRow`

一个工人一行：名字、角色、在做的事、状态词、已持续时长、模型；下面一行现状；
有窗格的工人带「看终端」，展开后终端块在这一行原位出现。

- `agent`：工人数据（`WorkerRowAgent`，是 board 里 Agent 的子集）。
  主要字段：`name`、`pane`（窗格名，没有则不显示「看终端」）、`status`、`anomaly`、`brief`、
  `worker_issue`、`role`、`model`、`for_seconds`、`activity`（工具、最新消息、各自的秒数、`read_seconds`）。
- `open`：终端块是否展开。
- `live`：展开的终端是否在刷新；为 `false` 且 `open` 时显示「已暂停 · 点此继续」。
- `onToggle`：点「看终端」。
- `onResume`：暂停时点「已暂停 · 点此继续」。

### 2. `WorkerRows`

工人清单，管理哪些终端块展开、哪些在刷新。

- `agents`：工人数组。
- `liveLimit`：同时刷新的终端数，默认 3；更早展开的那个显示为暂停。
- `keyOf`：工人的稳定键，默认用窗格名。
- 展开状态保存在本部件里，看板刷新（`agents` 换成新对象）不会丢；工人不在了，它的终端块随之关闭。

### 3. `TerminalBlock`

终端块：窗口最后 15 行非空文字，纯文本显示（标记原样呈现）。
展开且未暂停时约每 2 秒读一次；收起或暂停时不发请求。
读取失败时标题写「无法读取终端 · 以下为 N 秒前的内容」，保留旧文字并换成陈旧样式。

- `pane`：窗格名。
- `live`：是否在刷新。
- `onResume`：点「已暂停 · 点此继续」。

### 纯函数（`format.ts`）

`formatSpan`、`formatAgo`、`atLeastSpan`、`liveLineOf`、`workerDescriptor`、`terminalTail`：时长写法、现状一行、状态词、终端尾部行。

时长起点不精确（行里 `exact` 为假，如看板重启后才第一次见到的远程 agent）时，时长前面写「至少」，如「空闲 · 至少 8 分 47 秒」；工人行、详情状态行、首页两处工人列表都经 `atLeastSpan` 写，不各拼一份。

## 用到它的画面

- 工作台工人栏（`S31k`）
- 项目页工人行（`S30b`）
- 详情侧栏里的工人（`S26a`，只用终端块）
