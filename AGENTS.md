# 项目规则

- 回复用户一律用简体中文，不管用户用什么语言输入，也不管当前是哪个模型。代码、命令、路径、文件名、标识符、报错原文保持原样不翻译。

## 这是公开仓库

这个仓库在 GitHub 上是公开的。在这里写下的每个字当场公开，删掉也收不回：文件内容、提交说明、分支名、标签名、工单、评论、合并请求、检查日志。

- 不写：任何人的原话、真名、邮箱、账号名；机器名、内网地址、带用户名的路径；客户名、别的项目和别的仓库的名字；密钥、令牌、密码。
- 要举例就用虚构的：`example.com`、`<用户>`、`<主机>`、「一个令牌」。测试数据一律由程序生成，不拷真实的日志、对话和别处的样本。
- 工单和评论里的出处只写 `来源：R<编号>`。
- 不往工单、评论、合并请求里传图片和截图：图片过不了扫描，写文字结论即可。
- 提交、推送、发文字时各有一道检查。被拦下说明写法有问题：照提示改写再发。不用 `--no-verify`（唯一例外：测试写手提交先写的红测试，做法见「提交前检查与整套检查」；推送不许跳过），不换钩子目录，不绕过 `gh` 和 `git` 的拦截，不在 GitHub 网页上直接改文件。
- 只在分给你的工作树里写。不读凭据文件，不碰正在运行的看板和它的状态目录。
- 发现已经有东西漏出去：立刻停手，告诉领队，不自己悄悄删。

## 界面文字

- 写或改页面文字前读 `docs/design/copy.md`（书面陈述语气，禁用词表在 `config/copy-words.json`）。
- 新增文字不得让 `tools/check_copy.py` 的命中数高于 `origin/main`（没有 `origin/main` 时用 `main`）；`./tools/check.sh` 会跑它。

## 图片与会话稳定性

- 你是 DeepSeek 模型（Codex 配 `deepseek-*`），或者你不确定自己能不能读图：不要用看图工具（image view / Viewed image）打开 PNG、截图或任何图片文件。DeepSeek 读图会让会话报 `Received malformed JSON body` 并永久中断。
- 你是能读图的模型（Claude 系）：可以读截图来核对界面长什么样；评审界面改动时建议看一眼。
- 不管哪种模型，过不过关仍以 `./tools/check.sh`、CI 的 `drive` 任务和测试为准；看图是补充，不是替代。
- 改 `domain/ask_cards.py`、`domain/owner_answers.py`、`domain/asks.py`、`board.py` 里答题卡解析前，先读 `docs/lead-reply-format.md` 和 `docs/lead-questions-file.md`。

## 提交前检查与整套检查

- 提交前（`.githooks/pre-commit`）依次跑隐私闸（`tools/privacy_gate.py`）、密钥闸（`tools/secret_gate.py`）和快检（`tools/check-fast.sh`）：前两道对只改了文档的提交也跑；快检只跑受本次改动影响的测试 + 始终要跑的快检（导入扫描、`check_copy`、契约自检、短时限等待检查、接口清单比对、接口说明拷贝比对），只改了文档时只跑这两项比对。
- 红测试提交例外：仅限测试写手提交先写的红测试，且须在 `git add` 之后先手动跑 `python3 -I tools/privacy_gate.py` 和 `python3 -I tools/secret_gate.py`，两道都退出 0 才可用 `git commit --no-verify`（提交里只含这次写的测试文件和夹具）；推送不许跳过钩子。
- 整套 `tools/check.sh` 只在 CI 上跑（`.github/workflows/ci.yml`）。本机按「交付设定」只跑和改动相关的检查，不跑整套；新页面 `ui/` 的整套是 PR head 上的 `test` 和 `drive` 任务。
- CI 失败看日志：`tools/ci-fails.sh <PR号|run号>` 列出失败的任务、失败用例和报错、unittest 的 FAIL 块，分片一结束就能取。

## 交付设定

- 所有改动都先进 `dev`，一批做完由领队整批发布到 `main`；一张单可以同时改领队技能和看板代码。急修可以直接对 `main` 提合并请求，只限两种：修隐私或安全的口子；修坏了 Owner 日常使用的毛病。急修照样要评审和检查，合入后当天把 `main` 合回 `dev`。
- 实现者只跑和改动相关的检查，完整 drive 交给 CI。该跑哪些，用 `node tools/ci-plan.mjs` 从改动里列出受影响的检查。
- 审查员只采信 PR head 上 CI 的 `drive` job 结果，不在本机重跑完整 drive，只复核和 diff 相关的项。
- 合入后以 `main` 上 push 触发的 CI 为准；main 推送的合并树已在 PR 上整套（full 模式）测过时会跳过 drive，这时以那次 PR 上的整套 drive 结果为准。
- 交付前要跑 webkit-390 的，用 `tools/pw-linux.sh`：和 CI 同版本的 Playwright Linux 镜像里跑，默认 `--project=webkit-390`，参数原样透传。
- 工人不跑 `orcboard restart`、`orcboard stop`、`orcboard autostart`：它们动的是 Owner 的线上看板（macOS 上是 launchd 自启任务，Linux 上是 systemd 用户服务）。自启配置（plist 或单元文件）指向别的检出时，这三个命令在工作树里都会被拦，提示加 `--adopt`，工人不加。要看看板长什么样，照 `docs/readonly.md` 第 3 节做一份只读副本，在自己的端口起；同一份数据已经有看板在用时，第二个看板起不来。
- 工人自己起的 `server.py`（看板副本）或别的长期进程，交 `DONE`/`BLOCKED` 前必须停掉。只按自己启动时记下的 PID 结束，或用 `kill $(lsof -ti tcp:<自己的端口>)`，不用 `pkill -f`。交付前用 `ps -axo pid,etime,command | grep '[s]erver.py'` 核对，自己起的已不在。领队收工人窗口时也查一遍；看到不是自己起的，先确认不是 Owner 或在跑的工人在用，再停。
- 测试不依赖本机装了什么（agy、codex、claude、技能目录下的文件），CI 机器上没有这些：探测要打桩，路径要能注入。
- 改了 `server.py` 的线程、锁或轮询，要用状态副本在自己的端口真起一次服务，确认 `/api/board` 连续取得到、数据在更新；单测用的是桩，测不出死锁。

### 新页面 `ui/`

这一节是新页面 `ui/` 检查的唯一说法，与本节其他条目冲突时按这一节执行。

- 实现者、修复工人、测试写手：本机只跑和改动相关的用例（改到的测试文件，加上覆盖改动源码的测试），再加 `cd ui && npm run check`；重检查一并经 `tools/checkq.sh` 排队。整套 Playwright、`ui/e2e` 全部、外壳全套（`ui/e2e/shell*.e2e.ts`）都交给 PR 的 CI。交 `DONE` 时写清哪些在本机跑了、哪些交给了 CI。
- 整套检查以 PR head 上 GitHub CI 的任务结论为准：`test`、`secrets`、`privacy`、`drive 1/4` 到 `drive 4/4`，以及只在一份没通过时才运行的 `drive`。改动或新增的 e2e 在 CI 上零重试连跑 3 遍，遍数不变。
- 评审（高风险单也一样）：完整检查就是上一条那几个任务在本轮被审 head 上的结论，采信它；工人自己贴的 `CHECK` 行照旧不采信。本机只跑对抗测试和跟 diff 相关的测试。CI 还没跑完就等它，不在本机替它跑整套；CI 红了按任务书第 3 类（必需的检查失败）判。
- 只因为 CI 偶发红而做的修复（同一张单，只改测试时序）：复审范围锁在这次改动，不重跑整套。
- 第三条、第四条与领队技能任务书的默认不同，以本节为准：任务书里「高风险一律跑完整检查」不适用于新页面 `ui/`。
- `ui/e2e` 下没有 `*.e2e.ts` 时，`drive` 各项显示跳过，只说明没有可跑的测试，不说明页面被测过。改 `ui/` 的工单自带页面测试，`drive` 真跑到这些测试才算测过。

## 领队技能 `skills/lead/`

- 领队技能的改动和别的改动一样先进 `dev`，随整批发布进 `main`（见「交付设定」第一条）。
- 只用标准库，不加依赖；测试不读已投递副本。
- 「完成」= 合入 `dev`；随下一次整批发布进 `main` 后，才到达已投递副本（`.ng-managed.json` 的 `repository_commit` 到了那次发布的合并提交）。
- 改 `.gitleaks.toml` 要在同一个提交里把它原样拷到 `skills/lead/scripts/gitleaks.toml`：两份逐字节相同，由 `tests/test_contract_gitleaks_copy.py` 比对。
- 改了技能的单，合入后会让所有项目的领队收到一次技能升级的叫醒，单子要在 PR 里写明。

旧仓库的测试没有搬进公开版，测试按工单补；下面提到的某一组没有测试文件时，对应的检查打印「没有测试，跳过」，有测试文件时按下面的规则跑。

检查怎么分流（`tools/ci-plan.mjs`、`tools/check.sh`、`tools/check-fast.sh` 里的同一条规则）：

- 改动只在 `skills/lead/`、`tests/lead/` 里：`test` 任务只跑 `tests/test_contract_*.py`、`check_copy` 和分层检查；`tests/lead` 整组由 `lead-slow` 任务跑（和 `test` 并行）；`drive 1/4` 到 `drive 4/4` 由 `plan` 任务判定没活，整个跳过（SKIPPED），不起测试机。
- 改动不碰上面那些路径、也不碰 `docs/contract/` 和 `tools/contract_check.py`：不跑 `tests/lead`；PR 上 `lead-slow` 由 `plan` 任务判定没活，整个跳过（SKIPPED），不起测试机。
- 碰了 `docs/contract/` 或 `tools/contract_check.py`：两边都跑。
- 改了两边共用的测试工具和底座（`tests/support/`、`tests/__init__.py`、`tests/_*.py`、`orc/`）：两边都跑。
- 领队路径和别的文件一起改：两边都跑（拿不准一律多跑）。
- `main` 的 push 和每天的兜底整套：全跑；`dev`、`ui-a` 的 push 不跑 `lead-slow`（进 `dev` 的每个合并请求已经按改动跑过）。
- 提交前快检：`skills/lead/scripts/<x>.py` 对到 `tests/lead/test_lead_<x>.py`，对不上的跑整个 `tests/lead`；`tests/support/*` 按传递引用只跑相关测试文件，改了 `tests/__init__.py`、`tests/_*.py` 的仍跑整组 `tests/test_*.py` 与 `tests/lead`（改 `orc/` 的提交前不跑整组，由合并请求上的 CI 跑）。
- 清理沙盒（`tests/test_cleanup_sandbox*.py`）看板和领队两边的 PR 都跑：领队那边由 `test` 任务的 lead 分支跑（`tools/check.sh` 的 `LEAD_MODULES`），看板这边照常在根下的测试里跑；CI 上终端例也跑，不跳过。
