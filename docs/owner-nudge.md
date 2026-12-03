# 手机推送提醒（#2203）

待你决定的事项等满 2 小时未看过时，看板通过 `ntfy.sh` 向手机发送一句推送；夜间暂缓到次日早上合并发送，每日设有上限。本功能由 `act/owner_nudge.py` 实现，与看板往 agent 窗格自动发消息（`docs/auto-notify.md`）互相独立，也不修改外部故障告警服务。

## 触发与计数规则

- **数据来源与口径对齐**：每轮从 `poller.catchup()` 读取简报事项，只看 `section == "wait"` 的条目。推送标题里的 `N` 与同一时刻 `GET /api/catchup` 中 `section == "wait"` 的数量一致，对应的界面口径是首页简报顶部的「N 件事等你决定」，不是左栏导航「待你决定」旁边的红数（左栏仅统计待回答的问题）。
- **待推判定**：同时满足以下条件才触发推送：
  1. `section == "wait"` 且非仅「全部」视图项；
  2. `seen_at` 为空（从未通过首页焦点卡或 `catch-up` 技能记为已看过；`seen_at` 非空的事项之后不再推送，但仍计入 `N`）；
  3. `waiting_since` 不为空且距当前时间已满 2 小时（7200 秒）；缺少 `waiting_since` 的事项不触发推送，但仍计入 `N`，计算最长等待小时数时跳过；
  4. 该事项的 `key` 尚未记录在已推集合中（同一事项最多推送一次）。
- **时段与每日上限**：
  - 太平洋时间（`America/Los_Angeles`）`22:00` 至次日 `08:00` 不推送，期间满 2 小时且未看过的事项暂缓至 `08:00` 后第一轮合并为一条推送；
  - 每个太平洋自然日最多发送 `DAILY_LIMIT = 3` 条；当日第 4 条起不发送，仅记录日志；
  - 发送失败时记录日志，不计入当日已发条数，也不将事项标记为已推，下一轮继续重试。

## 推送格式与保密约束

- **请求方式**：仅使用 Python 标准库 `urllib.request` 向 `https://ntfy.sh/<频道名>` 发送 `POST` 请求，超时 `10` 秒，不启动任何外部命令（例如 `curl`）发送请求，避免频道名出现在进程列表里。
- **标题与正文**（不含项目名、仓库名、工单编号）：
  - `Title` 请求头：`等你定：<X> 个项目有 <N> 件`（`X`、`N` 统计当前所有 `wait` 事项），非 ASCII 字符按 RFC 2047 UTF-8 Base64（`=?UTF-8?B?...?=`）编码，保证头值仅含 ASCII；
  - `Priority` 请求头：`low`（与外部故障告警的 `high` 区分）；
  - 正文（单行）：`最早一件已等 <H> 小时`（按当前有 `waiting_since` 的 `wait` 事项取整小时）。
- **频道名不外泄**：频道名仅在发送前读取于内存、发送后立即丢弃，不写入 `state.json`、`board.db`、接口返回、日志文本或异常堆栈。取值命令输出先去首尾空白，必须仅由 `[A-Za-z0-9_-]` 组成且长度为 1–64 字符；格式不合时不发送，日志只记「频道名格式不对」。

## 配置文件与关闭方式

配置文件位于 `~/.config/orcboard/push.json`：

```json
{
  "ntfy_topic_command": "/path/to/ntfy-topic-command"
}
```

- `ntfy_topic_command` 必须是可执行文件的绝对路径；发送前不带参数、不经 shell 直接执行它，从标准输出读取频道名。
- **关闭方式**（任选其一，均不报错）：
  - 删除 `~/.config/orcboard/push.json` 或移除其中的 `ntfy_topic_command`；
  - 使取值命令返回非零退出码或空输出。

## 实例限制、线程与持久化

- **仅线上实例发送**：与 `jobs/usage.py` 一致，仅当 `ORCBOARD_READONLY` 未开启且 `store.state.STATE_PATH` 解析后位于 `~/.local/state/orcboard/` 下（`live` 实例）时才执行推送；只读实例（`readonly`）和副本实例（`copy`）只记录日志，不读取频道名命令也不发 HTTP 请求。
- **后台线程**：非只读实例在 `web/app.py` 的 `main()` 中启动常驻守护线程 `owner-nudge`（间隔 60 秒），已登记到 `common/beats.py` 接受看门监控。取件（`poller.catchup()`）和状态写盘（`store.state.save_tracker`）在持有 `poller.lock` 时完成；执行取值命令与发送 HTTP 请求均在锁外执行。
- **重启持久化**：状态通过 `store/state.py` 读写 `state.json` 中的 `owner_nudge` 键（`pushed`、`day`、`sent`），无记录时不额外写入该键；重启后不重推已推事项，也不重置当日已发计数。
