# OrcBoard

OrcBoard 是配合 Herdr 使用的本地看板，按工作区汇总所有正在运行的编码 agent，并将待你决定、待你回答与待办事项置于每组顶部。

目前还不能独立安装：安装第 3 步要用到还没有公开的技能投递工具。计划是把需要的部分并进本仓库，完成前先看代码和文档。

> 注释和文档里的 `#编号` 指旧的内部仓库，不对应这里的工单。

## 安装

在 macOS 或 Linux（Ubuntu）检出目录中运行：

```bash
./install.sh
```

脚本会检查依赖、链接 `orcboard` 命令、安装 Claude Code 钩子并运行 `orcboard doctor`；完整步骤及 Linux 手工配置见 [docs/setup.md](docs/setup.md)。运行依赖：Python 3.11+、Node.js 20+、`herdr` 0.9.5+，以及 `PATH` 上的 `claude`、`gh`、`git`、`codex`。

## 测试

旧仓库的测试没有搬进公开版，测试按工单补；某一组没有测试文件时，`./tools/check.sh` 打印「没有测试，跳过」，只跑其余检查。

```bash
git config core.hooksPath .githooks   # 每次克隆运行一次，同时启用提交前、提交说明、推送前三个钩子
python3 tools/get_gitleaks.py         # 每次克隆运行一次，安装固定版本的 gitleaks
./tools/check.sh                      # 运行完整检查（同 CI）
python3 -m unittest discover -s tests # 运行 tests/ 下的 Python 单元测试（没有测试文件时 Python 3.12 起退出码 5）
```

新克隆除了设 `core.hooksPath`，还要跑一次 `python3 tools/get_gitleaks.py`，否则提交和推往 GitHub 时会被密钥闸拦截。

前端检查可在 `ui/` 目录运行 `npm run check`。

## 许可与说明

本项目基于 [Apache-2.0 许可证](LICENSE) 公开代码，版权与第三方声明见 [NOTICE](NOTICE) 和 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)，外部贡献说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 运行

```bash
ln -s "$PWD/orcboard" ~/.local/bin/orcboard   # 只需一次

orcboard            # 没在运行就在后台启动，然后打开 http://127.0.0.1:7788
orcboard status     # 另有 start / stop / restart / open / logs [-f] / run（前台运行）
orcboard autostart on   # 由 launchd 在登录时启动，退出后自动重启（off 关闭）
orcboard lead <project>   # 在该 Herdr 工作区新开标签页：以 high 强度启动 Claude Code（Opus 5.5），再运行 /lead
orcboard doctor     # 从头到尾检查这台机器：每项一行 ok: / warn: / missing:
orcboard hooks status   # ~/.claude/settings.json 里四类钩子（PermissionRequest、UserPromptSubmit、实时事件、MessageDisplay 逐字显示）是否都已安装（on / off 安装或移除；--stream 只管逐字显示钩子）
```

`orcboard hooks` 管理 `~/.claude/settings.json` 里的四类 Claude Code 钩子（对整台机器生效，指向主检出）：

- 答题卡钩子：`PermissionRequest`，针对 `AskUserQuestion`（`tools/hooks/ask_card_hook.py`），把问题报给看板，终端里的答题卡照常可用。
- 简报提示钩子：`UserPromptSubmit`（`tools/hooks/catchup_hook.py`），Owner 隔 1 小时以上再说话或询问进度时，提醒模型运行 `catch-up`。
- 实时事件钩子：异步（`tools/hooks/live_event_hook.py`，`"async": true`，`timeout: 2`），覆盖 `UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`PostToolUseFailure`、`Stop`、`StopFailure`，把领队的生命周期和工具事件转发到 `/api/hook/event`。
- 逐字显示钩子：`MessageDisplay`（`tools/hooks/stream_hook.py`，`timeout: 1`，不带 `async`），把终端将要显示的每批文字发到 `/api/hook/event`。它读完输入就 fork 并立即返回，所以不管看板处于什么状态，终端每批只等几毫秒。

`orcboard hooks on` 原地安装或更新全部受管条目，不碰第三方钩子；`orcboard hooks off` 只移除这些受管条目；`orcboard hooks status` 每类打印一行，只有前三类都已安装（实时事件钩子要带 `async: true`）且脚本都存在时才退出 0。缺少逐字显示钩子只会报告，不算失败；它损坏（脚本不在、设了 `async`、`timeout` 不是 1）则算失败。`orcboard hooks on --stream` / `off --stream` 只安装或移除逐字显示钩子，`orcboard hooks status --stream` 只检查它（已安装退出 0，缺失或损坏退出 1）。改动之前，会在原文件旁边留一份 `settings.json.bak-<date>`。读不懂的设置文件不会被覆盖。`./install.sh` 会安装缺少的钩子。没有答题卡钩子时，问题只能在终端里回答。

在新的 Mac 或 Linux（Ubuntu）机器上安装只要一条命令：在检出里运行 `./install.sh`（还没有检出时，用 [docs/setup.md](docs/setup.md#一条命令) 里的 `gh api … > file && bash file` 那一行）。它做完 [docs/setup.md](docs/setup.md) 里的每一步，最后运行 `orcboard doctor`，每项打印一行 `ok:` / `warn:` / `missing:`。

后台服务与终端脱离，关掉终端看板不会停。它的进程号和日志在 `~/.local/state/orcboard/`，和 `state.json` 放在一起（后者记录各窗格何时改变状态、从各窗格读到的模型、任务清单）。用 `ORCBOARD_PORT` 换端口，用 `ORCBOARD_STATE` 换状态文件的位置。看板只应答 `127.0.0.1:<port>` 和 `localhost:<port>`；要用别的名字访问，把 `ORCBOARD_ALLOWED_HOSTS` 设成逗号分隔的 `host:port` 列表，其他 `Host` 一律返回 403。开启自启后，进程由 launchd 管理（`~/Library/LaunchAgents/orcboard.plist`，写入当时的 PATH 和 TMPDIR，以便找到 `herdr`、`gh`、`claude` 和已停用的 codex-p/grok-p 技能留下的运行目录），`start`/`stop`/`restart` 都经过它。Linux 上自启改用 systemd 用户服务（`~/.config/systemd/user/orcboard.service`，带同样的环境快照），开了 linger 就在开机时启动。

## 快捷键

`0` 总览，`1`-`9` 和 `[` `]` 切换项目（按当前的项目顺序：默认按最近活动，也可手动排），`j`/`k` 移动，`Enter` 展开任务，`o` 在 Herdr 里聚焦它的窗格，`r` 把光标放进回复框，`x` 标记完成，`Del` 删除，`u` 撤销。
