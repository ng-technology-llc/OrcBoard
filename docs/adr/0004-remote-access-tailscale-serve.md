# 远程访问只走 tailscale serve，按设备地址放行，不做登录页

看板只听本机回环地址。手机、平板经 `tailscale serve` 访问，看板按来源设备的 tailnet 地址查名单放行，不做登录页，不存密码。从别的机器经 SSH 转发过来的请求，算那台机器的本机请求。

## 背景

- 交办人要在手机、平板上看看板、答题、给领队发消息（`docs/remote-access.md:3`）。
- 看板是本机服务，能往终端窗格发字、关窗口、停进程。谁能从外面进来，等于谁能做这些事。

## 决定

- 看板只监听 `127.0.0.1`（`web/access.py:10`），不对局域网或公网开端口。
- 远程只走 `tailscale serve`。带任何转发头（`X-Forwarded-*`、`Forwarded`、`X-Real-IP`、`Tailscale-*`）的请求，都算远程请求（`web/access.py:17-19`、`web/access.py:56-57`）。
- 远程请求三条都满足才放行，否则一律 403（`web/access.py:60-81`）：
  1. 恰好一个 `X-Forwarded-For`，值是一个地址；
  2. 这个地址在名单的设备里；
  3. Host 在名单的主机名里。
- 名单每次请求都重读。文件缺失、为空或读不了，就一个远程请求都不放（`web/access.py:13-15`、`web/access.py:35-40`）。
- 按设备认，不按用户认。不做登录页，不存密码。
- 远程不能做会关窗口、停进程的清理，不能写直连地址，不能增删角色表里的 agent（`docs/remote-access.md:26-35`）。
- 经 SSH 转发过来的请求不带转发头，对面的看板把它当本机请求，功能齐全（`docs/remote-access.md:102`、`docs/remote-access.md:130`）。

## 为什么

- 数据不出这台机器和 tailnet，不经过任何云服务（`docs/remote-access.md:3`）。
- 来源伪造不了。`tailscale serve` 转发前先删掉客户端发来的转发头，再把 `X-Forwarded-For` 设成这条连接的来源地址。这个地址来自 WireGuard 隧道，由设备的密钥决定，别的设备冒充不了（`docs/remote-access.md:16-18`）。
- 不按用户认：同一个人的几台设备通常登录同一个账号，`Tailscale-User-Login` 分不出是哪台设备（`docs/remote-access.md:18`）。
- 误开了 Funnel（公网）也不出事：公网请求的来源地址不在名单里，照样 403（`docs/remote-access.md:22`）。

## 放弃了什么

- 登录页和密码。
- 按 Tailscale 用户放行。
- 让看板直接听局域网或公网地址。

## 后果

- 本机的其它进程可以直连 `127.0.0.1`，并伪造转发头。这不在防护范围内：它们本来就能直接调所有接口，本机本来就可信（`docs/remote-access.md:20`）。
- 「不带转发头 = 本机 = 全部权限」是整套放行办法的前提。这套办法靠 `tailscale serve` 改写转发头；换掉它，放行办法要重新设计。
- 新加一个会关窗口、停进程、动设置的接口时，要想好远程能不能用。
