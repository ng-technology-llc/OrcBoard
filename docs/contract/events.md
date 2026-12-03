# 看板到浏览器的推送通道 `GET /api/events`（#2226）

服务端向浏览器推送看板更新、领队实时状态/工具以及领队会话记录变更的 Server-Sent Events（SSE）通道，使页面无需等到下一次轮询即可响应，断线时自动退回轮询并在重连时补齐状态。

本接口为流式长连接，不进入 `docs/contract/schemas/manifest.json` 的 `endpoints` 表（该表按单次 JSON 响应校验）。

## 请求与门

- **路径与方法**：`GET /api/events`
- **访问控制（门）**：与其余 `GET /api/*` 一致（`web/handler.py` 的 `_host_ok` + 跨站检查）：
  - 本机请求须匹配回环 `Host`（或 `ORCBOARD_ALLOWED_HOSTS`）；
  - 经 `tailscale serve` 转发的远程请求须满足白名单设备与主机名校验（非白名单设备回 `403`，只读实例上的远程请求回 `403`）；
  - `Sec-Fetch-Site` 为跨站请求（非 `same-origin` / `none`）回 `403`。
- **不计入 `/api/perf` 请求统计**：`Handler.do_GET` 对 `/api/events` 不包裹 `perf.round_request`，避免长连接拉歪 `http` 线程的耗时统计与计数。

## 响应格式与头部

### 正常连上（HTTP `200`）

不走 `Handler._send()`，不压缩（即使请求带 `Accept-Encoding: gzip`）、不带 `Content-Length`、不分块（`Transfer-Encoding` 不设置），以 `Connection: close` 定界：

- `Content-Type: text/event-stream; charset=utf-8`
- `Cache-Control: no-store`
- `X-Accel-Buffering: no`
- `Connection: close`

连上后服务端立即写出：

1. 重连间隔：`retry: 2000`
2. 初始事件：`event: hello`

之后有事件就立即写出；连续 `web.events.PING_SECONDS`（默认 `15` 秒）无事件写出时，发送一次心跳注释：

```text
: ping
```

### 连接满（HTTP `503`）

当前已有 `8` 条活跃推送连接时，第 `9` 条返回：

- 状态码：`503`
- `Content-Type: application/json; charset=utf-8`
- 正文：`{"error": "推送连接已满"}`

## 事件表

所有 `data` 均为单行 JSON（UTF-8，不转义中文）：

| `event:` | `data` | 何时发 |
|---|---|---|
| `hello` | `{"rev": <整数>, "live": {"<窗格>": {"seq": <整数>, "status": "...", "label": "...", "for_seconds": <整数>, "activity": <同 lead.activity 或 null>}}, "stream": {"<窗格>": [{"id": "<message_id>", "turn": "<turn_id>", "text": "...", "final": <布尔>, "started_at": "<时刻>", "updated_at": "<时刻>", "turn_started_at": "<时刻>", "chat_turn": <整数或 null>, "via": "you" 或 "event" 或 null}, …]}}` | 每次连上时立即发（`live` 以窗格为键，内容与 `live` 事件相同但不含 `pane` 字段；`stream` 以窗格为键，是各领队正在写、还没作废的消息，按 `started_at` 排，内容与 `stream` 事件相同但不含 `pane`、`seq`；没有时为 `{}`） |
| `board` | `{"rev": <整数>, "sig": "<16 位十六进制>", "catchup_sig": "<16 位十六进制>"}` | 后台每圈 `Poller.tick()` 建完看板后（`jobs/poll.py`），`rev` 在进程内递增。仅在至少有 1 条推送连接时计算两个指纹：`sig` 是这一圈 `poller.board`（`/api/board` 回包里的 `board` 一层，不含外层 `updated_seconds` 等字段）按 `docs/contract/board-age-fields.json` 在任意深度剔除随时间增长的秒数字段后，`json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 的 UTF-8 SHA-256 前 16 位；`catchup_sig` 用同一算法计算同一时刻 `_build_catchup(include_all=True)` 去掉 `updated_at` 后的结果。`sig` 不变说明这一圈看板除了时长读数外没有变化；`catchup_sig` 和 `/api/catchup` 回包的 `sig` 相等说明简报没变 |
| `live` | `{"pane": "<窗格>", "seq": <整数>, "status": "...", "label": "...", "for_seconds": <整数>, "activity": <同 lead.activity 或 null>}` | `jobs/live_state.py` 接入一条领队事件、且 `live_lead_fields` 结果发生变化时；`seq` 在本进程内递增 |
| `chat` | `{"pane": "<窗格>"}` | 领队会话记录文件大小（`st_size`）或修改时间（`st_mtime_ns`）变化时 |
| `stream` | `{"pane": "<窗格>", "seq": <整数>, "id": "<message_id>", "turn": "<turn_id>", "text": "...", "final": <布尔>, "started_at": "<时刻>", "updated_at": "<时刻>", "turn_started_at": "<时刻>", "chat_turn": <整数或 null>, "via": "you" 或 "event" 或 null}` | `jobs/live_stream.py` 收下一批领队 `MessageDisplay`（见 `hook-event.md`）、且这段消息显示的文字或「写完」状态变了时，以及看板补上这段的 `chat_turn`、`via` 时（见下文）；`seq` 与 `live` 共用同一个进程内递增数，但不改 `hello.live` 里的 `seq`；不节流 |

## `stream` 的字段

- `id`、`turn`：这段消息的 `message_id`、`turn_id`。
- `text`：从 `index` 0 起连续到达的各批 `delta` 拼起来，再过 `collect/transcript_formats.py` 的 `_clip(text, TURN_AGENT_LIMIT)`（4000 字），与会话记录读出的领队消息走同一个函数。
- `final`：最后一批已到、且前面各批都齐了。
- 三个时刻都是 UTC ISO 8601、毫秒、`Z` 结尾：`started_at` 是这段第一批到达的时刻；`updated_at` 是显示的文字最近一次变长或写完的时刻；`turn_started_at` 是同一窗格同一 `turn_id` 第一批到达的时刻（每个窗格记最近 8 个回合，不随段作废），页面靠它判断这段之前的领队消息是不是同一回合。
- `chat_turn`、`via`（#2633）：这段属于会话记录里的哪一个回合、来源是什么，和这段的正式消息在 `/api/peek` 的 `chat[]` 里带的 `turn`、`via` 相同（`turn` 见 `schemas/endpoints/peek.schema.json`）。取法：这段第一批到达钩子入口时，看板对这位领队的会话记录做一次 `os.stat`、记下文件长度（只 stat、不读）；之后在入口之外读会话记录，取结束位置不超过那个长度的最后一条输入（Owner 的话、事件）所开的回合序号和来源，补上后再推一次这段（`text`、`final` 不变，`seq` 照常递增）。读到之前两个字段都是 `null`；读不到就一直是 `null`。不拿任何时刻比。页面按 `chat_turn` 认换下这段的正式消息（同一回合、以这段文字开头的领队消息），标题直接用 `via`（`event` 出「主动汇报」）。
  - 已知局限：第一批到得比会话记录里这一回合的输入还早时，这段会落到上一回合（实测 213 个回合起头没出现过，输入最少早 0.428 秒）；会话记录换了文件，序号会从小数重新开始，页面只拿它和同一窗格、同一时刻的气泡比。
- **顺序**：同一段消息推出的 `stream` 按 `seq` 看，`text` 只会变长或不变，`final` 一旦为 `true` 不会再推出没写完的那版（改状态和推送在 `jobs/live_stream.py` 的接入锁里串行）。
- **作废**：写完 30 秒后、没写完 60 秒没有新批、或同一窗格超过 4 段时丢掉 `started_at` 最早的那段；作废不推事件，`hello.stream` 里不再有它，正式消息照旧来自会话记录。

## `chat` 节流与文件监控

- **路径来源**：后台每圈将「现任领队窗格 → 会话记录路径」交给 `jobs/live_state.py`，`web/events.py` 从 `live_state` 读取，不直接获取 `Poller.lock`。
- **按需监控**：仅在至少存在 `1` 条活跃推送连接时，后台线程每 `250 ms` 对这些文件执行一次 `os.stat`；没有连接时不 stat 文件、也不把任何事件放进队列。
- **节流规则（同一窗格 500 ms 内最多发 1 次）**：
  - 窗口内第一次检测到变化时立即发出 `chat`；
  - 500 ms 窗口内后续再次发生的变化合并为窗口结束时的一次发出（不丢弃最后的变化）。

## 连接上限、背压、断线释放与补齐

- **并发上限**：最多同时保持 `8` 条连接；第 `9` 条回 `503 {"error": "推送连接已满"}`。
- **单连接队列上限**：每个连接各自一个有界队列，最多缓存 `256` 条未写出的消息；队列满时服务端主动关闭该慢连接并清理其名额，不影响其他连接接收事件。
- **对端断开及时释放**：发送循环每次等待条件变量最多 `0.5` 秒（不超出 `1` 秒上限），醒来后用 `select` 检查对端套接字，可读且读到 `0` 字节即判定对端已关闭并立即退出让出名额，不必等到 15 秒心跳写失败；写失败（`BrokenPipeError`、`ConnectionResetError`、`TimeoutError` / `OSError`）同样退出并释放名额。
- **服务停止与清理**：`web.events.close_all()` 唤醒并结束当前全部连接并释放名额，之后的新连接照常受理。
- **断线补齐**：没有连接期间不排队补发历史 `live`、`board` 或 `stream` 事件；页面重连时通过 `hello` 里的当前 `rev`、当前各领队 `live` 覆盖状态和正在写的 `stream`，并重新拉取看板与对话记录即可补齐。

## 不变式

- **唯一状态口径**：`live` 与 `hello.live` 中的领队状态、状态字与当前工具均经 `jobs/live_state.py` 的 `live_lead_fields` 算出，与同一时刻 `/api/board` 的覆盖逻辑一致。
- **不拿 `Poller.lock`**：接入连接、生成 `hello`、`live` 与 `stream` 推送及 `chat` 监控均不获取 `Poller.lock`，`jobs` 层不反向引用 `web` 层（经回调接入）。
- **既有接口不变**：开启或关闭推送时，`/api/board`（不增加 `rev`/`seq` 字段）与 `/api/peek` 的返回格式与内容均不变。
