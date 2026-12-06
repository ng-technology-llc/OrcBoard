# 测试环境规范与隔离防护

本文档说明看板（OrcBoard）单元测试环境的隔离防护机制、假命令设计，以及遇到相关报错时的处理方式。

## 1. 为什么需要防护

看板与本地开发环境高度集成，涉及终端复用器（Herdr）、钥匙串（Keychain）、模型命令行工具、GitHub CLI 以及系统级自动化。为了保证测试的可重复性与安全性，单元测试必须完全与真实外部环境隔离：

- **防止污染真实窗格**：测试中漏打桩的 `herdr` 调用可能会向用户正在工作的 Herdr 窗格发送按键或提示词，甚至关闭窗格。
- **防止读取真实密钥**：钥匙串独立于 `HOME` 目录，未打桩的 `security` 调用或环境中的 `ORCBOARD_DIRECT_KEY` 等变量可能导致测试读取到生产或个人密钥。
- **防止消耗共享配额**：防止测试直接调用 `gh` 或真实模型 CLI（`claude`、`codex`、`agy`、`gemini`）产生费用或消耗配额。
- **防止意外前置终端**：防止 `open -a` 或 `osascript` 将终端窗口弹到前台打扰操作。

## 2. 隔离机制（`tests/_isolation.py`）

所有单元测试在导入 `tests` 包时自动执行运行时隔离（由 `tests/__init__.py` 引入）。无论通过 `./tools/check.sh`、`./tools/check-fast.sh` 还是直接执行 `python3 -m unittest`，均生效以下防护：

1. **状态目录隔离**：将 `HOME` 与 `ORCBOARD_STATE` 重定向至独立的临时目录，测试结束后自动清理。
2. **清除环境中的终端变量**：删除所有以 `HERDR_` 开头的环境变量。
3. **清除密钥类环境变量**：删除 `ORCBOARD_DIRECT_KEY`，以及名称包含 `KEY`、`TOKEN`、`SECRET`、`PASSWORD`、`AUTH` 的变量（如 `ANTHROPIC_*`、`OPENAI_*`、`GH_TOKEN` 等）。
4. **禁止前置窗口**：设置 `ORCBOARD_NO_RAISE=1`。
5. **注入假命令路径**：将 `tools/fake-bin` 插入至 `PATH` 最前端，并配置 `ORCBOARD_FAKE_BIN_LOG` 日志文件。

## 3. 假命令与双层拦截

系统通过进程内与进程外双层机制阻断真实命令的调用：

### 进程内拦截（`tests/_real_model_guard.py`）
测试进程内部对 `subprocess.Popen` 进行包装。当测试代码直接尝试启动以下命令时，会立即抛出 `AssertionError`：
- 模型命令：`claude`、`codex`、`agy`、`gemini`（抛出 `测试调用了真实模型：<命令行>`）
- 外部命令：`herdr`、`gh`、`security`、`open`、`osascript`、`tailscale`、`kill`、`curl`、`ssh`、`launchctl`（抛出 `测试调用了真实命令：<命令行>`）

因为抛出的是 `AssertionError` 而非 `OSError`，产品代码中仅捕获 `OSError` 的保护分支无法将其吞掉，测试会当场失败。

### 进程外假命令（`tools/fake-bin/`）
若子进程内部通过 shell 或二次派生调用外部命令，`tools/fake-bin/` 中的同名假脚本会优先被找到：
- 假脚本向 `$ORCBOARD_FAKE_BIN_LOG` 记录该调用的命令与参数；
- 输出错误提示到 stderr，并以退出码 `97` 退出。

### 吞错防护
即使被测代码吞掉了假命令的退出码 97，`tests/_isolation.py` 注册的 `atexit` 钩子在进程结束时会核查 `$ORCBOARD_FAKE_BIN_LOG`。若日志非空，将打印所有被调用的真实命令并将进程以状态码 `3` 退出，确保隐蔽调用无所遁形。

## 4. 遇到「测试调用了真实命令」时该怎么改

当测试失败并报告 `AssertionError: 测试调用了真实命令：...` 或退出码为 3 时：

1. **严禁放宽拦截**：不得在 guard 或 fake-bin 中删除受控命令，不得放宽判定逻辑。
2. **明确打桩目标**：分析被测逻辑在哪个模块通过何种方式引用了该命令，将桩打在调用方所引用的确切名字上。
   - 若被测代码调用了 `orc.base._herdr._run`，可打桩 `unittest.mock.patch("orc.base._herdr._run", return_value=...)`。
   - 若测试针对特定异常处理，显式提供模拟的返回值或抛出预期的 `OSError` / `subprocess.CalledProcessError`。
3. **保持测试说真话**：不得依赖「宿主机上碰巧没装该工具」引发的 `FileNotFoundError` 来作为测试通过的条件，所有外部工具依赖必须显式打桩。

## 5. 打桩目标检查（`tools/check_patch_targets.py`）

为避免模块重构拆分后，旧打桩打在无人引用的目标上导致测试失效，`tools/check.sh` 会运行打桩目标检查：
- 目标模块 $M$ 的打桩属性 $N$ 必须满足：
  - (a) $M$ 自身代码中有加载该属性（`ast.Name` 在 `Load` 上下文）；或
  - (b) 其他产品模块通过 $M$ 的导入别名读取了 $M.N$。
- 无效的打桩会被报错拦截；已有历史豁免记录于 `tools/patch_targets_baseline.txt`，该基线只减不增。

## 6. 后台 Python 的 ruff 检查（`tools/check_ruff.py`，#1415）

ruff 只开会导致出错的规则（`pyproject.toml` 的 `[tool.ruff.lint]`：`F`、`E9`、`E722`、`B006`），不开格式和风格类规则。`skills/lead/**` 不查。

- **只拦新增**：`tools/ruff_baseline.txt` 记每个文件、每条规则的现有命中数（不记行号）。某文件某规则的命中数超过基线，或基线里没有而有命中，就失败。
- **只减不增**：本分支的基线不许比合并基点（`origin/main` 或 `main` 与 `HEAD` 的合并基点）上的多。修掉一条命中后，运行 `python3 -I tools/check_ruff.py --update-baseline` 把基线压下来；这个命令从不把新命中写进基线。
- **版本钉死**：`tools/check_ruff.py` 的 `RUFF_VERSION`（当前 `0.17.6`）和 CI 的安装步骤（`.github/workflows/ci.yml` 的 `Install the pinned ruff`）要一起改。
- **本机安装**：`python3 -m pip install ruff==0.17.6` 或 `uv tool install ruff==0.17.6`；也可以用环境变量 `RUFF` 指向可执行文件。找不到 ruff 时检查失败并打印安装命令，不会静默跳过。
- **运行**：`tools/check.sh` 查全仓库（CI 整套也跑它）；`tools/check-fast.sh` 只查本次改到的 `.py`，基线规则照样适用。

## 7. 提交时的隐私闸（`tools/privacy_gate.py`，#2756）

提交前钩子（`.githooks/pre-commit`）依次跑隐私闸（`tools/privacy_gate.py`）、密钥闸（`tools/secret_gate.py`）和快检（`tools/check-fast.sh`）；只改文档的提交也跑前两道闸。无参隐私闸调用 `tree --staged` 扫描暂存区（兼容 `git commit -a` 等临时索引与 UTF-16／含 NUL 文本，不扫未暂存的工作区内容）。新克隆除了设 `core.hooksPath`，还要跑一次 `python3 tools/get_gitleaks.py` 安装固定版本的 gitleaks。提交说明钩子（`.githooks/commit-msg`）先用隐私闸查提交说明、剥除 `refs/heads/` 层级前缀后的分支名以及作者和提交人邮箱，再用密钥闸（`tools/secret_gate.py message`）查提交说明；推送前的密钥闸也扫提交说明、附注标签说明和引用名。扫描本身由 `skills/lead/scripts/privacy_scan.py` 做，输出只有类别、位置和规则序号，不带命中的值。

- **两个模式**：`tools/privacy_gate.py` 顶部的 `CONTENT_MODE` 管文件内容和提交新增的行，`TEXT_MODE` 管提交说明、分支名、标签名、附注标签说明和打标签人姓名，两个都是 `block`（有命中就拦）；改成 `report` 就只打印各类条数，不拦。
- **邮箱**：作者、提交人和附注标签的打标签人邮箱只有 `users.noreply.github.com` 域名或 `noreply@github.com` 才放行，旧仓库也一样。查一段提交（`privacy_gate.py commits <范围> --dest <去处>`）或推送时，去处归一化成「组织/仓库」后整段的 sha256 等于 `LEGACY_REPO_SHA256` 才不查邮箱；不看检出的 `origin`。
- **推送**：只有认得出是本地的去处（`file://` 地址，以及以 `/`、`./`、`../`、`~` 开头或第一个冒号前已出现 `/` 的文件系统路径）不扫；其余网络地址照样扫，带传输前缀（`名字::…`）、认不出的地址写法以及剥开标签后不是提交的引用拒推（退出 2）；推送及提交范围扫描送扫引用名时都会剥除 `refs/heads/`、`refs/tags/`、`refs/remotes/<remote>/` 前缀，附注标签逐层检查说明、打标签人姓名和打标签人邮箱（推往旧仓库只跳过邮箱，姓名照扫；提交作者名与提交人名按约定不扫）。
- **名单缺失算失败**：闸退出 2，提交不了。只有 `git config privacy.rulesOnly true` 时才只跑通用规则，并打印一行注记。

### 名单怎么放

1. 向领队要名单文件和它的 sha256。名单是隐私值，不进任何 git 检出，不贴进 issue、PR 或聊天。
2. 放到 `~/.config/orcboard/privacy-terms.json`，权限改成 600：

   ```sh
   mkdir -p ~/.config/orcboard
   install -m 600 <名单文件> ~/.config/orcboard/privacy-terms.json
   ```

   权限不是 600 时扫描拒绝读，闸退出 2。检查机上不放文件，改用环境变量 `PRIVACY_TERMS`（单行 JSON）。
3. 核对版本：在检出根下跑

   ```sh
   python3 -I skills/lead/scripts/privacy_scan.py names --fingerprint
   ```

   它只打印各类条数和整份名单的 `sha256`。只拿这个 sha256 和领队给的比，一致就放好了；不一致就重新要，不要打开名单逐条对。
4. 试一次：`python3 -I tools/privacy_gate.py; echo $?`，期望退出 0，没有命中时不打印。

### GitHub 检查里的 `privacy` 任务

GitHub 检查里的 `privacy` 任务（`.github/workflows/ci.yml`）在每次事件都会跑，不按改动范围跳过。步骤是先取完整历史、准备 Python 环境，再由 `tools/privacy_sweep.py` 在不带隐私名单、只用通用规则的模式下完成两项检查：按事件定出提交范围扫提交，以及严格扫描当前仓库文件树；两项都干净才通过。

### `config/privacy-examples.txt`

`config/privacy-examples.txt` 是隐私扫描的白名单示例文件（`skills/lead/scripts/privacy_scan.py` 会读取它），用来放行文档里刻意使用的虚构名字、通用词和本仓库自身名字。被拦下时应当改写文本，不得自行往里添加；确实需要新增一行时，得由把它列进「可写的文件」的工单来加。具体放行条件与完整规矩见 `config/privacy-examples.txt` 开头的注释。

## 8. 仓库里没有测试时（#2825）

有没有测试只看磁盘上有没有测试文件，不看退出码；没有就打印「没有测试，跳过」，收不起来照样失败。

- **会跳过的**：`tools/check.sh` 和 `tools/check-fast.sh` 的 Python 测试、`lead-slow`（没有 `tests/lead/**/test*.py`）、`npm run check` 的 `vitest`、`drive` 和真后台、`idle`（没有 `tests/fixtures/e2e/`）、`tools/perf_budget.py`（没有 `tests/fixtures/board_world.py`）。画面目录没有检查文件只提示。
- **加回第一个测试**：Python 放 `tests/test_*.py` 或 `tests/lead/test_*.py`；页面单测放 `ui/` 下的 `*.test.*`；页面用例放画面目录或 `ui/e2e/` 的 `*.e2e.ts`，真后台用例放 `ui/e2e/real/`；工具测试放 `tools/**/*.test.mjs`。放好就自动跑，不用改检查脚本。
- **例外**：`ui/e2e/budget.e2e.ts` 这个文件名被 `tools/ci-plan.mjs` 排除，加回它时要连 `.github/workflows/perf.yml` 一起加回，否则不会跑也不会变红。

## 9. 写测试

本项目写测试或改测试按领队技能的 `skills/lead/TEST-RULES.md` 执行（规矩正文只留在那里，本文件不重抄）。低、普通风险单由写代码的人连测试一起写，评审改坏实现验测试；高风险单（碰隐私、密钥、删数据、发出去收不回的）由测试写手先写。

提交先写的红测试时，因为测试必然失败而无法通过提交前快检，测试写手可在 `git add` 之后先手动运行隐私闸（`python3 -I tools/privacy_gate.py`）和密钥闸（`python3 -I tools/secret_gate.py`），确认两道都退出 0 后，再用 `git commit --no-verify` 仅提交这次新增的测试文件和夹具；`git push` 不得跳过钩子（见 `AGENTS.md`「这是公开仓库」与「提交前检查与整套检查」）。
