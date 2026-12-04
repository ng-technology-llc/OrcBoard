# 从零安装

目前还不能独立安装：安装第 3 步要用到还没有公开的技能投递工具。计划是把需要的部分并进本仓库，完成前先看代码和文档。

按顺序做完这些，最后一节的 `orcboard doctor` 应当逐项都是 `ok:`。
每一步后面的括号是 doctor 里对应的行名，方便对照。

## 一条命令

新 Mac 或 Linux（Ubuntu）上可以不手做下面七节，只跑一条命令。它按第 1–6 节的顺序做，每一步先检查，已经做好的打印「已有，跳过」，最后跑 `orcboard doctor`，退出码与 doctor 一致。可以反复跑。

先准备 gh 并登录（Mac 上；Linux 上用 `sudo apt install gh` 或 [官方安装页](https://github.com/cli/cli/blob/trunk/docs/install_linux.md)，再 `gh auth login`）：

1. 没有 Homebrew 时，先跑官方安装命令（它会自己向你要系统密码）：
   ```bash
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
   ```
2. `brew install gh && gh auth login`

然后跑这一行（用 `gh api` 取脚本）：

```bash
gh api repos/ng-technology-llc/OrcBoard/contents/install.sh -H 'Accept: application/vnd.github.raw' > /tmp/orcboard-install.sh && bash /tmp/orcboard-install.sh
```

先存成文件、取成功了才运行：取不到时 gh 的报错只会打在屏幕上，不会被当成命令执行。

脚本发现自己不在 orcboard 检出里运行时，会把仓库 clone 到 `~/project/orcboard`（已经存在就直接用），然后从那份检出接着做。已经 clone 过的，直接在检出里跑 `./install.sh` 也行。

只有四处要你亲手做，脚本会停下来等：输入 Homebrew 要的系统密码；`claude auth login`（只有没登录 Claude Code 时才会跑，在浏览器里完成）；`gh auth login`（只有没登录时才会跑）；把 modelproxy 的 key 输进钥匙串。

Linux 上脚本不用 Homebrew、不跑 sudo：缺 git、Python 3.11 以上、gh、herdr、Codex 时停下，给出 apt 或官方安装页；技能不在时停下，提示用技能仓库的 `tools/sync_sources.py --install-agent`；PATH 写进 `~/.profile`；开机自启是 systemd 用户服务。要你亲手做的几处：`claude auth login`（没登录时才会跑）；`gh auth login`；配好 Vault 凭据（modelproxy 的 key 从 Vault 取，见第 4 节）；linger 没开时跑一次 `sudo loginctl enable-linger $USER`（脚本最后「还要你手工做的」里会列出）。

安装前按需要设好这几个环境变量，都没有默认值：

- `ORCBOARD_SKILLS_REPO`：技能仓库，写成「组织/仓库」。技能（lead、herdr、account-pool）还没投递到这台机器时必须设，没设会停在第 3 步；已经投递过的可以不设。
- `ORCBOARD_CODEX_BASE_URL`：Codex 用的模型接口地址，见第 4 节。
- `ORCBOARD_AGY_SWAP_REPO`：agy-swap 的仓库，写成「组织/仓库」，只有装 agy-swap 时要，见末尾。

跑完前，脚本会检查当前 GitHub 账号对 `orcboard` 和技能仓库（设了 `ORCBOARD_SKILLS_REPO` 才查）的权限：读不到就停下并说明账号和仓库；只能读、不能写时继续装，最后提醒 lead 开单、提 PR、合并要写权限。

想先看它要做什么，不写任何东西：`./install.sh --dry-run`。

如果要顺便装查 Claude 和 agy 各账号剩余用量的工具（可选），直接跑时在终端里按提示选，或加上 `--with-usage`（`--without-usage` 不装也不问），见末尾「[可选：看板显示各账号剩余用量](#可选看板显示各账号剩余用量)」。

下面的手动七节保留，作参考。

## 1. 装依赖

每样的官方装法：

- Git：`xcode-select --install`（Command Line Tools）。
- Homebrew：官方安装命令，见上面「一条命令」。
- Python 3.11 以上（用到 `tomllib`；`./tools/check.sh` 也会检查）：`brew install python`。
- Node.js 20 以上（编译前端新页面需要）：`brew install node` 或从 [nodejs.org](https://nodejs.org) 安装。
- `gh`：`brew install gh`，然后 `gh auth login`。
- [herdr](https://herdr.dev) 0.9.5 以上：`brew install herdr`，然后安装它的 Claude Code 集成 `herdr integration install claude`。第一次用前先启动一次 Herdr，让它的服务跑起来（之后 `herdr status` 要能连上）。
- Claude Code：官方原生安装 `curl -fsSL https://claude.ai/install.sh | bash`，装到 `~/.local/bin`；`claude` 需在 `PATH` 上。装好后要登录：`claude auth login`。一条命令会先查 `claude auth status --json`，已登录就跳过，没登录才跑登录（在浏览器里完成）。
- Codex CLI：`brew install --cask codex`；`codex` 需在 `PATH` 上（worker 用）。

Linux 上不用 brew、xcode-select：git、Python 3.11 以上、gh 用 `sudo apt install git python3 gh`（系统自带的 Python 要 3.11 以上）或各自的官方安装页；Node.js 20 以上照 [官方安装页](https://nodejs.org/en/download)（apt 自带的版本常常低于 20）；herdr 照 [herdr.dev](https://herdr.dev)；Codex 照 [官方安装说明](https://github.com/openai/codex)；Claude Code 同样用上面的 `curl … | bash`。

对应 doctor 行：`python`、`node`、`herdr`、`herdr server`、`claude`、`gh`、`git`、`codex`、`ui dist`。

## 2. clone 两个仓库，装上 `orcboard` 命令

```bash
mkdir -p ~/project && cd ~/project
git clone https://github.com/ng-technology-llc/OrcBoard.git orcboard
git clone "https://github.com/$ORCBOARD_SKILLS_REPO.git"   # 技能仓库，「组织/仓库」

ln -s ~/project/orcboard/orcboard ~/.local/bin/orcboard
```

`~/.local/bin` 要在 `PATH` 上。doctor 只要求链接指向同一个仓库的某个检出（主检出或某一个 worktree），不要求必须是主检出。

对应 doctor 行：`orcboard link`。

## 3. 投递 skills

lead、herdr、account-pool 等 skills 都由技能仓库的投递工具写进 Delivery Roots（`~/.claude/skills`、`~/.agents/skills` 等），不要手抄。

```bash
cd ~/project/<技能仓库>
python3 tools/bootstrap_mac.py --dry-run   # 先看它要做什么，不写入任何东西
python3 tools/bootstrap_mac.py             # 再来真的：pin 上游、写项目映射、--write 投递、--check 验证
```

`bootstrap_mac.py` 的退出码：0 全部完成，1 某一步失败，2 已投递但还有手工项，3 缺前提。

已经投递过、只想补一次：`python3 tools/sync_skills.py --write`。

Linux 上不跑 `bootstrap_mac.py`：在技能仓库检出里跑一次 `python3 tools/sync_sources.py --install-agent`，它装上 systemd 定时器（`~/.config/systemd/user/ng-skill-sync.timer`），由定时器投递技能。

核对 skills 投递状态要指定 `--repo` 和 `--home`：

```bash
S=~/.ng-skill-sync/sources/<技能仓库>
python3 "$S/tools/sync_skills.py" --repo "$S" --home "$HOME" --check
```

必须指向 `~/.ng-skill-sync/sources/<技能仓库>` 这份副本，不要顺手用某个共享检出：检出落后于它的 `origin/main` 时会读旧 catalog，把已投递的 skills 误报成 misplaced。

`--check` 之外，`python3 "$S/tools/sync_sources.py" --status`（可加 `--json`）能看到后台同步、已投递的提交和 LaunchAgent 状态。

这些命令都由技能仓库提供，不在本仓库；本仓库的 doctor 只调用它们。doctor 在 `~/.ng-skill-sync/sources/` 下找带 `tools/sync_skills.py` 的那个目录，没有或不止一个时打 `warn:`。

投递完后确认这三份在：

- `~/.claude/skills/lead/SKILL.md`
- `~/.claude/skills/herdr/SKILL.md`
- `~/.claude/skills/account-pool/scripts/pool.py`

对应 doctor 行：`skill lead`、`skill herdr`、`skill account-pool`、`lead roles`、`skill sync`、`account pool`（最后一行只看文件在不在，不运行 `pool.py`）。

## 4. 配 Codex（modelproxy + 钥匙串里的 key）

worker 与 lead 的回落都用 `modelproxy` 这个 provider。两处配置：

- `~/.codex/config.toml`：默认 `model_provider`，并在 `[model_providers.modelproxy]` 里定义它；
- `~/.codex/modelproxy.config.toml`：worker 启动时用的 profile。

不要让 CC Switch 接管 Codex，否则它会改写 `config.toml` 的默认提供方：worker 的会话按 profile 用 `modelproxy`，默认方却是它写的 `custom` 时，`codex resume` 恢复 worker 会话会报 `modelProviderMismatch`。

两处都要注意：**同一个 provider 不能同时写 `env_key` 和 `auth`**，Codex 会因此拒绝启动。取 key 走钥匙串时只写 `auth`：

```toml
[model_providers.modelproxy]
name = "Model proxy"
base_url = "https://ai-api.example.com/v1"
wire_api = "responses"

[model_providers.modelproxy.auth]
command = "/Users/<你>/.codex/bin/modelproxy-token"
timeout_ms = 5000
```

`base_url` 是你自己的模型接口地址。用 `install.sh` 装时先设环境变量，写进两份配置的就是它的值：

```bash
ORCBOARD_CODEX_BASE_URL=https://ai-api.example.com/v1 ./install.sh
```

- 没设或为空：缺的那份配置不写，打印一行说明，后面的步骤照常；设好后重跑即可。这时 doctor 会报缺 Codex 配置。
- 值要以 `http://` 或 `https://` 开头，不能带空白、引号或反斜杠；不合规时安装在第 1 步之前停下，什么也不写。
- 两份配置已经在的机器不看这个变量，配置不改。

`command` 必须写绝对路径。Codex 直接执行这个程序、不经 shell，所以 **`~` 不会被展开**（`~/.codex/bin/...` 会当成相对路径拼到 `cwd` 下，于是找不到）。相对路径按 `auth.cwd` 解析，裸命令按 `PATH` 解析；换机器时记得把 `/Users/<你>` 换成本机的家目录。

脚本放在 `~/.codex/bin/modelproxy-token`，是一个可执行程序：它从登录钥匙串取 key 后原样打到 stdout。key 本身只存在钥匙串里，不进仓库、不进配置。

**key 的来源**：钥匙串里名为 `orcboard-proxy-api-key`（账号 `modelproxy`）的通用密码条目，由有权限的人在终端里一次写入：

```bash
security add-generic-password -s orcboard-proxy-api-key -a modelproxy -w
```

（`-w` 后面不带值时会交互式提示输入，凭据不会留在 shell 历史里。）脚本本体就是：

```sh
#!/bin/sh
k=$(/usr/bin/security find-generic-password -s orcboard-proxy-api-key -a modelproxy -w 2>/dev/null) || exit 1
[ -n "$k" ] || exit 1
printf '%s' "$k"
```

记得 `chmod 700 ~/.codex/bin/modelproxy-token`。

### Linux 上：key 从 Vault 取

Linux 没有钥匙串，`install.sh` 在 Linux 上（`uname -s` 为 `Linux`）把第 5、6 步换成从 Vault 取 key，Mac 上的做法不变。看板直连设置的 `key_command` 和 Codex 的 `auth.command` 用的是同一个 `~/.codex/bin/modelproxy-token`，所以两边都不经钥匙串。

**key 在 Vault 里的位置**（只写名字）：project `orcboard`、env `production`、key `MODELPROXY_API_KEY`。

**取 key 脚本怎么取值**：脚本由安装脚本写出，权限 700，里面写死了安装时定下的几样字面值：python3 的绝对路径、`$HOME/.claude/skills/vault-project-secrets/scripts/vault_project_secrets.py` 的绝对路径、上面的位置。运行时它：

- 先去掉调用方环境里的 `CF_ACCESS_CLIENT_ID`、`CF_ACCESS_CLIENT_SECRET`、`VAULT_TOKEN`、`VAULT_ADDR`，固定走 vault-project-secrets 技能自己的凭据文件（Codex 和看板会继承窗格里别的项目导出的这些变量，只有一部分时 Vault 技能直接失败）；
- python3 用隔离模式（`-I`）运行，Vault 子进程加 `-E -s`：当前目录或 `PYTHONPATH` 里同名的 `json.py` 之类不会被导入，取 key 的进程不会执行别人的代码；
- 在同一个 Python 进程里起 `get-key --project orcboard --env production --key MODELPROXY_API_KEY --reveal`，读它输出的 JSON，把 `value` 原样写到标准输出。值不进 shell 变量，也不进任何进程的命令行参数；
- 取不到、`value` 为空、任一步退出非 0 时退出 1，标准输出什么也不打；Vault 的标准错误丢掉。

**安装时覆盖位置**：装之前设这三个环境变量，写进脚本的就是它们的值；脚本运行时不看这些变量，改位置要删掉脚本重装。

```bash
ORCBOARD_VAULT_PROJECT=orcboard ORCBOARD_VAULT_ENV=production ORCBOARD_VAULT_KEY=MODELPROXY_API_KEY ./install.sh
```

project、env 只能用字母、数字和 `-`，首尾要是字母或数字；key 要以大写字母开头、只用大写字母、数字和 `_`。不合规时安装在第 1 步之前停下，说出是哪个变量，什么也不写。

**先 `configure`**：Linux 上第 6 步要 vault-project-secrets 技能已经配好凭据。没配过的，在带着完整凭据的终端里按技能的 `SKILL.md` 跑一次：

```bash
python3 ~/.claude/skills/vault-project-secrets/scripts/vault_project_secrets.py configure
```

**第 6 步做什么、失败了怎么查**：它跑一次不带 `--reveal` 的 `get-key`（值会被换成 `***`），输出丢掉，只看退出码，通过就打「已有，跳过」。`--dry-run` 只打印要做什么，不调用 Vault。

- 停下并说 vault-project-secrets 技能还没投递：这台机器上没有上面那个脚本，先按第 3 节同步技能，再重跑。
- 停下并提到 `configure`：`get-key` 退出非 0。没配过凭据的先 `configure`；配过的用技能的 `check-access` 看令牌有没有权限，再用 `list-keys --project orcboard --env production` 看 key 在不在（只看名字）。改好后重跑 `./install.sh`。

机器级角色设置 `~/.config/lead/roles.local.json` 是可选的；没有时用领队技能自带的默认表；安装脚本不会替你建它；doctor 只用 `roles.py check` 看表是否有效。

对应 doctor 行：`codex config`、`codex profile`、`codex default provider`、`codex auth command`。

doctor 判断 `auth.command` 只看退出码，不读取、不打印、不保存它输出了什么。

要看这台机器真实生效的表，开看板的「工人用的模型」页或跑 `python3 ~/.claude/skills/lead/scripts/roles.py show`；改角色用领队技能的命令，本仓库不再存角色表的拷贝。

## 5. 登录 GitHub

```bash
gh auth login
gh auth status          # 应通过
```

对应 doctor 行：`gh auth`。

## 6. 让看板开机自启

```bash
orcboard autostart on
orcboard status      # 应显示「在运行」
```

launchd 会在 `~/Library/LaunchAgents/orcboard.plist` 写一份你当前环境的快照（`PATH`、`HOME`、`TMPDIR` 等）。换了 Python 位置或搬家了，重跑一次 `autostart on`。

Linux 上是 systemd 用户服务：`autostart on` 写 `~/.config/systemd/user/orcboard.service`（同样带当前环境的快照），再 `systemctl --user enable --now`。linger 没开时，重启后要先登录一次服务才会起；要开机就起，跑一次 `sudo loginctl enable-linger $USER`。从 Mac 经 SSH 转发打开时，浏览器发来的 Host 是 `127.0.0.1:7789`，单元里的 `ORCBOARD_ALLOWED_HOSTS` 要含 `127.0.0.1:7789,localhost:7789`，否则会 403；一条命令装的时候会自动带上。

对应 doctor 行：`launchd plist`、`board running`；Linux 上是 `systemd unit`、`linger`、`board running`。

## 7. 自检

装好后跑 `orcboard hooks on`，把四类 Claude Code 钩子（答题钩子、catch-up 提示钩子、实时推送钩子与逐字显示钩子）装进 `~/.claude/settings.json`（用「一条命令」安装时第 4b 步会自动执行）。逐字显示钩子（`MessageDisplay`）把终端要显示的每批字送给看板，可单独关掉：`orcboard hooks off --stream`，再装回用 `orcboard hooks on --stream`；单独关掉后 `orcboard hooks status` 照样退出 0，重跑 `install.sh` 也不会把它装回去。

打开页面前跑 `orcboard ui-build` 编译前端页面（用「一条命令」安装时第 7b 步会自动执行；不编译时页面只显示「新页面还没编好，看 `orcboard ui-build` 的输出」）。

```bash
orcboard doctor
```

每项一行，`ok:` / `warn:` / `missing:`，后面跟着怎么补。全部 `ok:` 时退出 0；有 `missing:` 退出 1；只有 `warn:` 仍退出 0。

它只读：不改配置、不建任何文件、不启停服务、不打印任何密钥的值。

也正因如此，账号池那一行只检查 `~/.claude/skills/account-pool/scripts/pool.py` 在不在，不运行它：`pool.py status` 自己会在 `~/.local/state/account-pool/` 建状态目录和锁文件，那就不是只读了。要看池里的额度，自己跑 `python3 ~/.claude/skills/account-pool/scripts/pool.py status`。

## 可选：CI 队列页的组织名、池名和机器名

CI 队列页的运行器按组织读，组织名写在 `~/.config/orcboard/ci-pools.json` 的 `org` 里。池名默认用运行器的标签，机器都写「其他机器」；要显示自己的名字和先后，写在同一个文件里：

```json
{
  "org": "example-org",
  "pools": [
    {"label": "pool-a", "name": "甲池"},
    {"label": "pool-b", "name": "乙池"}
  ],
  "machines": [
    {"label": "host-a", "name": "甲机"},
    {"label": "host-b", "name": "乙机"}
  ]
}
```

- `org` 是 GitHub 组织名。没设或不合规时不读运行器，页面写「没有设置组织名」，队列其余部分照常。
- `label` 是运行器在 GitHub 上的标签，不分大小写；`name` 是页面上的名字，不写就用标签。
- 页面按文件里的先后排列。改了不用重启看板，下一轮读取时生效。
- 文件不存在或格式不对时，池名和机器名按没有设置显示。

## 可选：看板显示各账号剩余用量

这是可选功能：看板按这台机器上有没有 `cswap`、`agy-swap` 命令决定显示哪一部分，两个都没有就不显示，只有一个就只显示那一个。

用 `install.sh` 装（也可以先不选，之后重跑加上参数即可）：

- `./install.sh --with-usage`：两个都装
- `./install.sh --with-usage=claude`：只装 `claude-swap`（`cswap`）
- `./install.sh --with-usage=agy`：只装 `agy-swap`
- `./install.sh --without-usage`：不装也不问

装 agy-swap 要先设 `ORCBOARD_AGY_SWAP_REPO`（「组织/仓库」）；没设、又没有现成的 `~/project/agy-swap` 检出时，打印一行并跳过 agy-swap。

手动装（先要有 `uv`：Mac 用 `brew install uv`，Linux 用 `curl -LsSf https://astral.sh/uv/install.sh | sh` 装到 `~/.local/bin`）：

```bash
# claude-swap
uv tool install claude-swap

# agy-swap（私有仓库，需要 GitHub 读权限；先把 ORCBOARD_AGY_SWAP_REPO 设成它的「组织/仓库」）
gh repo clone "$ORCBOARD_AGY_SWAP_REPO" ~/project/agy-swap
uv tool install --from ~/project/agy-swap agy-swap
```

装好后添加账号（看板读到账号后才显示用量）：

- Claude：`cswap add`
- agy：`agy-swap add`
