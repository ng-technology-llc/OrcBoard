# 经 Tailscale 远程访问看板

在自己的手机、平板上通过 Tailscale 私网打开这台 Mac 上的看板：查看、答题、给领队发消息。数据不出这台 Mac 和 tailnet，不经过任何云服务；没有登录页，不存密码。

## 原理

- 看板仍然只监听 `127.0.0.1:7788`，不对局域网或公网开放。
- `tailscale serve` 在 tailnet 里提供 `https://<mac 名字>.<tailnet>.ts.net`，把请求转给 `127.0.0.1:7788`。转发时它保留原来的 Host，并加上 `X-Forwarded-For`（来源设备的 tailnet 地址）、`X-Forwarded-Host`、`X-Forwarded-Proto` 和 `Tailscale-User-*` 头。
- 看板把带任何转发头（`X-Forwarded-*`、`Forwarded`、`X-Real-IP`、`Tailscale-*`）的请求当作远程请求。远程请求只有同时满足下面三条才放行，否则一律 403（页面、静态文件、接口、粘贴图片都一样）：
  1. 恰好一个 `X-Forwarded-For`，值是一个地址（不带端口，不是列表）；
  2. 这个地址在名单的 `devices` 里；
  3. Host 在名单的 `hosts` 里，或在环境变量 `ORCBOARD_ALLOWED_HOSTS` 里。
- 不带转发头的请求是这台 Mac 自己的访问，行为和以前完全一样。
- 跨站检查照常生效：远程的 POST 必须带 `Origin`，且是名单里的主机名；`Sec-Fetch-Site` 为跨站的请求照旧拒绝。

### 为什么从 tailnet 来的请求伪造不了来源

`tailscale serve` 的反向代理（`ipn/ipnlocal/serve.go`）用 Go `httputil.ReverseProxy` 的 `Rewrite`：Go 在调用 `Rewrite` 前删掉客户端发来的转发头，`addProxyForwardedHeaders` 再用 `Header.Set("X-Forwarded-For", c.SrcAddr.Addr().String())` 把它设为这条连接的来源地址（`Set` 会覆盖任何旧值，只留一个）。这个地址来自 WireGuard 隧道，每台设备的地址由它的密钥决定，别的设备冒充不了；客户端发来的 `Tailscale-User-*` 也会先被删掉再重写。所以名单按设备地址认，而不是按用户：同一个人的设备通常都登录同一个账号，`Tailscale-User-Login` 区分不了设备。

不在防护范围内的：这台 Mac 上的其它进程可以直接连 `127.0.0.1:7788` 并伪造转发头——它们本来就能不经转发直接调用所有接口，本机本来就可信。

如果误开了 Funnel（公网），公网请求的 `X-Forwarded-For` 是公网地址，不在名单里，同样是 403。

## 远程能做什么

| 能做 | 不能做（接口 403，页面置灰或不显示，写「请在电脑上操作」） |
| --- | --- |
| 查看所有页面、终端内容、工单、CI 队列 | 清理闲置资源（会关窗口、停进程）、停止清理 |
| 回答领队的问题、回答屏幕上的对话框 | 在模型设置里写直连地址（`direct`） |
| 改模型设置和角色表（选本机已定义的选项，含整批 `apply`、`set`、`reset`） | 新增或删除角色表 agent、改顶层限制（`agent-add`、`agent-remove`、`top-set`） |
| 给领队发消息、粘贴图片、整理后发送 | |
| 开关「自动通知领队处理异常」 | |
| 标已读、刷新、重新整理简报 | |
| 打开领队发出的只读展示页（`/show/<随机串>/`） | |
| 开启或关闭本设备的通知 | |

远程打开时，页面顶部心跳旁边有「远程访问」标记，悬停可看到是哪台设备。

不可用的情况：

- Mac 合盖或睡眠时看板不可用；Tailscale 连不上这台 Mac 也不可用。
- 没开启通知的设备收不到网页推送：待你决定的新事项只在打开页面时看到；推送规则见 `docs/web-push.md`。

### 只读展示页（`/show/`）

- 领队可把要展示的文件放进 `ORCBOARD_SHOW_DIR`（未设置时默认为 `~/.local/state/orcboard/show`）下的 `<随机串>/` 目录，发出 `https://<mac 名字>.<tailnet>.ts.net/show/<随机串>/` 链接。
- `GET /show/<随机串>/` 返回对应目录下的 `index.html`；`GET /show/<随机串>/<文件>` 返回对应文件；`GET /show/<随机串>` 返回 301 重定向到带结尾 `/` 的地址。
- 和看板其他页面一样先过 `_host_ok`：本机访问需要回环 `Host`；经 `tailscale serve` 转发需要设备地址在 `remote.json` 的 `devices` 里且 `Host` 在允许名单里；只读模式（`ORCBOARD_READONLY=1`）下拒绝所有远程请求（返回 403）。
- 只认扩展名 `.html`、`.png`、`.jpg`、`.jpeg`、`.svg`、`.pdf`、`.txt`、`.css`、`.mp4`，其余返回 404；`.mp4` 支持单段 HTTP Range（206 与 `Content-Range`，起点越界 416，多段或格式不对的 Range 忽略、回整个文件），iPhone Safari 靠它播放；随机串限定为 `[A-Za-z0-9_-]{8,64}`，文件名解码后不允许含 `/`、`..`、以 `.` 开头或含 `\x00`，并校验 `realpath` 确保随机串目录（不为符号链接）和目标文件都不越出目录。
- `/show/` 下的所有回应带 `X-Content-Type-Options: nosniff`；`.html` 与 `.svg` 带只读 `Content-Security-Policy`（禁用脚本、表单提交、`base-uri` 与 `frame-src`）。看板只读不写目录，也不提供上传接口。

## 怎么开

以下命令里的 `tailscale` 指 `/Applications/Tailscale.app/Contents/MacOS/Tailscale`。

1. 确认 tailnet 已开 MagicDNS 和 HTTPS 证书（Tailscale 管理后台 → DNS）。
2. 查这台 Mac 的 tailnet 名字（去掉末尾的点）：

   ```sh
   tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))'
   ```

3. 查手机、平板的 tailnet 地址：在 Mac 上运行 `tailscale status`，每行第一列是地址、第二列是设备名；也可以在手机的 Tailscale App 里点自己的设备查看。IPv4（`100.x.y.z`）和 IPv6（`fd7a:...`）都可以写，建议两个都写。
4. 写名单文件 `~/.config/orcboard/remote.json`（不进仓库，不含密钥；可用环境变量 `ORCBOARD_REMOTE_CONFIG` 指到别处）：

   ```json
   {
     "devices": [
       {"name": "iPhone", "address": "<iPhone 的 IPv4 地址>"},
       {"name": "iPhone", "address": "<iPhone 的 IPv6 地址>"},
       {"name": "iPad", "address": "<iPad 的 IPv4 地址>"}
     ],
     "hosts": ["<mac 名字>.<tailnet>.ts.net"]
   }
   ```

   `name` 只用于页面上的标记；`hosts` 写第 2 步查到的名字，和浏览器地址栏里的一致（默认 443 端口时不带端口）。名单每次请求都重新读，改完立即生效，不用重启看板。
5. 开转发（后台常驻，重启后保留）：

   ```sh
   tailscale serve --bg 7788
   tailscale serve status
   ```

6. 在手机上打开 `https://<第 2 步的名字>/`。返回 403 时，对照第 3 步核对地址和第 4 步的名单。

## 怎么关

- 只停某台设备：把它从 `devices` 里删掉，立即生效。
- 全部停掉：`tailscale serve --https=443 off`（或 `tailscale serve reset` 清掉全部 serve 配置）。
- 名单文件删掉、清空或写坏，都等于不接受任何远程请求；本机访问不受影响。

## 从 Mac 打开另一台机器上的看板（SSH 转发）

另一台机器（例如没有桌面的自建机）上也跑着看板时，在 Mac 上开一条常驻的 SSH 转发，用 Mac 的浏览器打开它。

### 原理

- 对面的看板照旧只监听它自己的 `127.0.0.1:7788`，不对内网开端口。
- Mac 上装一个 launchd 任务（`~/Library/LaunchAgents/orcboard-tunnel.plist`），常驻运行 `ssh -N -L 127.0.0.1:7789:127.0.0.1:7788 <ssh 目标>`：只在 Mac 的回环地址上听 7789，只转到对面的回环地址。Mac 自己的看板占着 7788，所以本地用 7789。
- `KeepAlive` 加 `ThrottleInterval 10`：ssh 断了（对面重启、网络掉线）launchd 每 10 秒重拉一次，恢复后不用重跑命令。`ServerAliveInterval=15`、`ServerAliveCountMax=3` 让死连接约 45 秒内被发现。
- 转发过来的请求不带转发头，对面看板把它当成本机请求，功能齐全。对面要在 `ORCBOARD_ALLOWED_HOSTS` 里允许 `127.0.0.1:7789,localhost:7789`（`install.sh` 会写进单元），否则一律 403。
- 这个任务和 Mac 自己看板的任务（`orcboard`）是两个任务，互不影响。

### 一条命令

先确认 Mac 能免密登录对面（`ssh <ssh 目标> true` 不用输密码就结束；不行就先 `ssh-copy-id <ssh 目标>`），然后：

```sh
orcboard tunnel on <ssh 目标>
```

它先试连一次，不通就停下、原样打印 ssh 的报错，什么也不写；通了就装任务，最多等 15 秒看 `http://127.0.0.1:7789/api/board` 答不答话，答话就打印打开地址 `http://127.0.0.1:7789/`。不自动开浏览器。

- 返回 403：对面单元里缺 `ORCBOARD_ALLOWED_HOSTS`。在对面重跑 `install.sh`，或在对面跑 `ORCBOARD_ALLOWED_HOSTS=127.0.0.1:7789,localhost:7789 orcboard autostart on`。
- 15 秒都没答话：退出码 1，打印转发日志（看板 state 目录下的 `tunnel.log`）的路径和最后几行，任务留着、接着重试。常见原因是对面看板没起来，或 launchd 拉起的 ssh 拿不到 shell 里那个 ssh agent 的钥匙（日志里是 `Permission denied`）。
- 7789 被占用：`orcboard tunnel on <ssh 目标> --local-port 7790`，再打开 `http://127.0.0.1:7790/`（对面的允许主机名也要换成 7790）。
- 看现状：`orcboard tunnel status`，打印任务装没装、本地端口答不答话。

### 怎么关

```sh
orcboard tunnel off
```

卸掉任务、删掉 plist。对面的看板不受影响。

### 跟 Tailscale 那一节的区别

- SSH 转发：在 Mac 上用，请求算对面的本机请求，所有功能都能用（清理闲置资源、改模型设置等也可以）；只有能 ssh 登录对面的人才能用。
- Tailscale：给手机、平板用，请求带转发头，算远程请求，要名单放行，「远程能做什么」表里右边那列用不了。
