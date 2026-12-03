# 网页推送提醒（#2520）

看板使用本机 VAPID 密钥通过 Web Push（RFC 8291 `aes128gcm` 加密、RFC 8292 ES256 签名）向已开启通知的设备发送提醒。由 `act/web_push.py` 校验密钥路径并经标准输入调起 `act/web_push_send.mjs`（仅使用 Node 内置模块）完成加密、签名和发送。

## 密钥文件

- **路径**：`~/.config/orcboard/web-push.json`（可用环境变量 `ORCBOARD_WEB_PUSH_KEY_FILE` 覆盖）。
- **权限与属主**：文件属主必须为运行看板服务的当前用户，权限必须为 `0600`（不得有任何组或其他人的权限位）。
- **JSON 格式**：必须为 JSON 对象，恰好包含以下三个字符串键：
  - `subject`：以 `mailto:` 或 `https://` 开头；
  - `public_key`：无填充 base64url 编码，解码为 65 字节未压缩 P-256 公钥（首字节 `0x04`）；
  - `private_key`：无填充 base64url 编码，解码为 32 字节 P-256 私钥，且必须与 `public_key` 配对。
- **生成方式**：密钥由部署的人自己生成并写入上面的文件，另行妥善存档（代码不生成、不打印、不外泄密钥）。
- **日志记录**：密钥文件缺失、权限或格式不合格以及转为就绪时，日志仅在状态变化时记录一行中文原因，重复状态不刷屏，日志、命令行、环境变量与接口返回均不包含私钥内容。
- **更换密钥**：更换 VAPID 密钥后，已有设备的推送订阅全部失效，各设备须重新开启通知。

## 订阅与心跳接口

- **接口清单与放行**：`GET /api/push/key`、`POST /api/push/subscribe`、`POST /api/push/unsubscribe`、`POST /api/presence`（契约见 `docs/contract/endpoints.md`）。四个接口沿用 `_host_ok` 与现有 Origin、只读检查，三个 `POST` 均允许已放行远程设备调用，请求体先按契约 `$defs.body`（每层 `additionalProperties: false`）校验，不合格返回 400 且不写订阅、不记心跳；`endpoint` 与钥匙不写入接口回应或日志。
- **获取公钥（`GET /api/push/key`）**：经 `act.web_push.public_key()` 返回 `{"public_key": <公钥或 null>}`，不读取私钥。
- **保存订阅（`POST /api/push/subscribe`）**：接收 `{"subscription": {"endpoint": str, "keys": {"p256dh": str, "auth": str}}}`，经 `store/push_subs.py` 校验 `https://` 与允许的推送服务主机名（`push.apple.com`、`fcm.googleapis.com`、`push.services.mozilla.com`、`notify.windows.com` 及其子域名）、65 字节 `0x04` 开头的 `p256dh` 与 16 字节 `auth`，以临时文件加改名、`0600` 权限写入 `store.state.STATE_PATH` 同目录的 `push-subscriptions.json`。按设备名（远程取 `remote.json` 中的设备名，本机记为「本机」）与 `endpoint` 去重只留最新一份，最多保留 10 台设备（超出时淘汰最早订阅）。
- **移除订阅（`POST /api/push/unsubscribe`）**：接收 `{"endpoint": str}`，删除对应订阅（不存在也返回 `{"ok": true}`）。
- **前台心跳（`POST /api/presence`）**：接收 `{"visible": bool}`，经 `common/presence.py` 在内存中记录各设备最近一次前台状态与时刻；任一设备最近一次记录为 `visible: true` 且距今不超过 `OPEN_SECONDS = 75` 秒时视为正开着看板。

## 推送规则

后台线程 `web-push`（`act/web_push_runner.py`）每 30 秒一轮，判定规则由 `domain/push_rules.py` 决定：

- **推哪些**：与首页简报（`GET /api/catchup`）里「待你决定」（`section == "wait"`）完全相同的事项，经 `web/views.py` 的 `push_inputs()` 在 `poller.lock` 内取出；只在「全部」里显示的事项（`all` 为真）和已经看过的事项（有 `seen_at`）不推。
- **什么算同一件事**：事项 `key` 去掉末尾版本段后的部分；「待你操作」类事项用完整 `key`。同一件事留在待你决定期间最多推一次。
- **离开后再回来会再推**：每轮先按本轮的待你决定收窄已推记录；一件事离开待你决定后从记录里删除，之后再回来时视为新事项，会再推一次。取件出错的一轮整轮跳过，不收窄、不改已推记录；看板刚启动时，在看板建好、首次读完 GitHub（之前项目名还是工作区标签）、第一次快轮询读完领队的问题和交办文件（重启后慢速采集可能先完成，那时看板上还没有这些事）三件都做到之前，也按取件出错处理。
- **多快**：新事项最晚在下一轮（约 30 秒）推出。
- **正开着看板**：任一设备正开着看板时不推，关掉后（心跳超过 75 秒）下一轮再推。
- **夜里**：太平洋时间 22:00–08:00 不推，08:00 以后把仍待你决定的事一起推出。
- **合并与间隔**：一轮里有多件新事项时合成一条；两条推送至少间隔 10 分钟，间隔内新来的事项等间隔满后合并推出。
- **锁屏文字**：一件时标题为「<项目名>：<标题>」，正文为「待你决定」或「待你操作」；多件时标题为「N 项待你处理」，正文列出前三件，其余写「另有 N 项」。
- **发送与重试**：逐台发给 `store/push_subs.py` 里的全部订阅（发送在 `poller.lock` 外）；回 404 或 410 的订阅被删除；至少一台成功才记为已推，全部失败时下一轮重试。没有密钥或没有订阅时不发送、不记已推。
- **状态保存**：已推记录和上次发送时刻写入 `state.json` 的 `web_push` 键，重启后不重推已推事项，10 分钟间隔照常计算。
- **只有线上实例推**：只读实例和副本实例整轮跳过，从不发送。
- **日志**：只记设备名、状态码和成功台数，不记 `endpoint`、订阅钥匙和标题；同一种不能发送的原因连续出现时只记一行。

## 点开去向

推送带一个去向（`url`），三种：一件待你回答或待你操作的事是 `/#inbox/<目标>`，点开落到那张卡；领队回复是 `/#leads/<项目 id>`，打开那个领队的对话；同时有多件是 `/#inbox`。service worker（`ui/public/sw.js`）只接受 `/#` 开头的去向，别的一律换成 `/#inbox`。点通知时已有看板窗口就聚焦它，并发消息让页面把地址换成那个去向（`ui/src/app/sw-messages.ts`）；没有看板窗口就新开一个，直接打开那个去向。

## 怎么开、怎么关

每台设备各自开，允许了通知的设备都推。

- iPhone（iOS 16.4 以上）：先用 Safari 打开看板地址（例如 `https://board.example.com/`）→ 分享 → 添加到主屏幕 → 从主屏图标打开 → 首页点「开启通知」→ 允许。直接在 Safari 里打开时首页只写「从主屏图标打开看板后才能开启通知」。
- Mac：浏览器打开看板首页，点「开启通知」→ 允许。
- 关闭：在系统设置里关掉这个应用或网站的通知（iPhone：设置 → 通知 → OrcBoard；Mac：系统设置 → 通知里对应的浏览器，或浏览器的网站设置）。

开启后每次打开页面都会把本设备的订阅再交一次给后台，订阅丢了或看板换了公钥会自动重订（`ui/src/app/push.ts` 的 `syncPush()`）。

## 正开着看板怎么算

看板页面在前台、最近 5 分钟内有过操作（点按、按键、触摸或滚轮，不计 `scroll` 事件以免自动滚动误报；页面打开和切回前台各算一次），页面就每 30 秒向后台报一次心跳 `POST /api/presence {"visible": true}`。转到后台或 5 分钟没有操作时，页面立即报一次 `{"visible": false}` 后停发。后台 75 秒没收到 `visible: true` 的心跳就算关了（`common/presence.py` 的 `OPEN_SECONDS`）。自动化浏览器（`navigator.webdriver` 为真，例如领队线上核对用的无头浏览器）不报心跳，不算开着。心跳失败时页面不提示、不重试。
