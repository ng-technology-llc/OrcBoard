# Implement brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue to implement.
- `BRANCH`: the issue branch to push.
- `WORKTREE`: the checkout in which all work happens.
- `TARGET`: the branch the pull request targets.
- `RESUME`: optional (`yes` to resume work in progress).
- `PR`: optional; the pull request carrying review comments.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the implement supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Then read the issue and every comment. A lead's later comment amends the
issue. If `RESUME` is `yes`, first inspect `git status`, `git diff`, branch
commits, and all comments on `ISSUE` before continuing work. Read the
repository guidance and relevant docs the issue names before editing. Confirm
that `WORKTREE` is on `BRANCH`; if it is not, stop with `BLOCKED`.

## Boundary / 越界

Implement exactly `ISSUE`. Write only the files listed under the issue's
writable-files section (预计会改的文件), plus files the project supplement
explicitly assigns to this role. Read the risk from the `风险：` line in the
issue body.

- Low or normal risk (`低`/`low`, `普通`/`normal`): a file outside that list may
  be edited directly when it is strictly needed for an acceptance command or an
  existing test to pass. List every such file under `清单外的改动` in the pull
  request, one line per file with its path and reason (清单外的文件可直接改，但必须在 PR 的 `清单外的改动` 小节里逐个列出路径和原因).
- Stop with `BLOCKED` naming the file and reason, without editing it, when the
  file is listed under the issue's `## 不许碰`; when the change would touch money,
  delete data, handle secrets or credentials, change merge decisions, or change
  the parsing of review verdicts; or when the issue's goals contradict each
  other (停工情况：文件在 `## 不许碰` 里、会碰钱、删数据、密钥或凭据、合并判定或评审结论解析、单子目标自相矛盾).
- High risk, or a risk line that is missing or unclear: make no edit for a file
  outside the list, leave one `BLOCKED` comment on `ISSUE` naming the file and
  reason, and stop (高风险或风险不明的单，清单外的文件一律不改、留 `BLOCKED`、停工).

Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Work only in `WORKTREE` and do not edit another checkout or another
repository. Delivery Roots are `~/.claude/skills`, `~/.codex/skills`,
`~/.agents/skills`, and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools. Tests that need a home use an isolated
temporary directory, never a temporary home shared by tests.

Do not change another role's failing tests, skip them, loosen them, add
ignores, or turn errors into passes. For high-risk issues, failing tests written
first by `test-writer` are on the branch and must not be modified
(高风险单的失败测试由 test-writer 先写在分支上，不得修改).

Tests and probes never run the real `antigravity-tools`, `agy`, `codex` or `herdr`, and never read or write the real `~/.cc-switch`, `~/.antigravity_tools`, `~/.codex` or account-pool state directory: put fake executables first on `PATH` and point the matching environment variables (such as `ACCOUNT_POOL_STATE_DIR`, `ACCOUNT_POOL_CONVERSATION_DB`, `ACCOUNT_POOL_TIERS_PATH`) at a temporary directory (测试与探针不得调用真实工具或读写真实账号配置；先放假的可执行文件并把环境变量指向临时目录). Tests must also pass when the caller has no `HERDR_*` variables set and when the checkout already contains leftover ignored files: background delivery runs these tests outside Herdr in the delivery tool's long-lived source copy (测试还必须在调用者没有任何 `HERDR_*` 变量、checkout 里已有以前留下的被忽略文件时照样通过——后台投递在 Herdr 之外、在投递工具的源副本里跑这些测试；这半句只适用于技能仓库).

Never write an email address in code, tests, commit messages, PR or issue comments; refer to accounts by index only (任何地方都不写邮箱，账号只写序号).

## Work

Read the issue's acceptance section before changing code. Determine how tests are
handled from the `风险：` line of `ISSUE`:
- **Low or normal risk (`低`、`普通`):** write the tests together with the
  implementation code following `skills/lead/TEST-RULES.md` (低、普通风险由你连测试一起写，照 `skills/lead/TEST-RULES.md`). Do not weaken, skip, or delete existing tests.
- **High risk (`高`):** the failing tests are already on the branch: the
  `test-writer` wrote them first (高风险单由测试写手先写), and your job is to make
  them pass. Test files (`tests/**`, `**/*.test.*`, `**/*.e2e.*`) are written
  only by the `test-writer`; do not create or edit one. If a test itself has to
  change, stop with `BLOCKED` naming the test and the reason, and the lead
  dispatches the Opus `test-writer` (高风险单测试文件只由测试写手写；发现测试本身要改，回 `BLOCKED` 说明原因). The exception: when the lead dispatched you with `--pin implement=opus` and the issue or a lead comment says so, you may edit test files.

Use the project's declared test stack; this repository's Python tools use only
the standard library and `unittest`. Follow existing patterns elsewhere in the
codebase rather than inventing a parallel one. Follow
`skills/lead/TEST-RULES.md` when writing or changing tests (写或改测试按 `TEST-RULES.md`).

Test conclusions must not depend on machine speed. To prove that a second read
or retry happened, drive the stub by call count, or set the wait ceiling large
enough and the polling interval close to zero. Do not write an assertion such
as "at least N events within 0.05 seconds" (测试的结论不能取决于机器快慢。要证明「发生了第二次读取／重试」，用桩按次数驱动，或把等待上限放到足够大、轮询间隔压到接近 0；不写「0.05 秒内至少发生 N 次」这类断言).

Make the smallest complete change that satisfies the issue. Keep the diff
inside scope. Run focused tests as you work. Commit and push every completed
verifiable small step (每完成一个可验证的小步就提交并推送).

Before the checks, if `TARGET` has moved, merge it into `BRANCH` once using the
merge-main brief's rules; never rebase and never force-push. Then run every
acceptance command exactly as written, then the project's full check from
`交付设定` or its implement supplement. Once the checks start, a `TARGET` that
moves again is not chased: do not merge it again and do not rerun the checks
for it. Merge once more and rerun the checks only when the push or the pull
request shows a conflict with `TARGET`（检查开始后目标分支再前进的，不追、不重跑；只有推送或 PR 显示与目标分支冲突时才再合并一次并重跑）. A skipped
new test, a suite startup error, and an unhandled exception are failures, not
passes. If a failure could be pre-existing, run the same command on a clean
`TARGET` checkout and classify it from the observed result; an unclassified
failure remains a failure. Create that checkout with
`git worktree add --detach <tmp> origin/<TARGET>`; after the comparison, remove
it with `git worktree remove <tmp>`.

Review the final diff. Every file changed outside the writable-files list must
be strictly needed and must appear under `清单外的改动` in the pull request; any
other out-of-scope file must not be changed. Commit with
a message that describes the result. Push `BRANCH` normally. Never rebase or
force-push a branch that has been pushed.

Open or update the pull request to `TARGET` with `Closes #<ISSUE>`, a short
summary, and the acceptance commands and result lines exactly as observed.
If any file was changed outside the writable-files list, the PR must include a
`清单外的改动` section, one line per file with its path and reason.

Checks in `交付设定` queue machine-wide and are admitted by accounting for local memory and CPU cores. While waiting in queue, stderr prints one `checkq: waiting` line every minute, which is normal. Each admitted check has a default 45-minute runtime limit after admission (override with `--timeout-min N` or `CHECKQ_TIMEOUT_MIN`; `0` means no limit; timeout stops the process group and exits `124`); also set an explicit timeout on any long script or probe you run directly so it cannot hang. Run checks in the background; never bypass the queue by invoking underlying test tools directly, as results lacking a queue record are untrusted. Inspect the queue with `python3 ~/.claude/skills/lead/scripts/checkq.py status` (交付设定里的检查在全机排队，按本机内存和核数记账放行；排队时 stderr 每分钟有一行 `checkq: waiting`，属正常；放行后默认限时 45 分钟，可用 `--timeout-min N` 或 `CHECKQ_TIMEOUT_MIN` 改，`0` 表示不限，超时会停掉整组进程并返回 `124`；长脚本自己也设超时，避免卡死；把检查放后台跑，不要为了绕开排队而直接调底层测试工具，没有排队记录的结果不被采信；看队列用 `python3 ~/.claude/skills/lead/scripts/checkq.py status`).

The PR (in its description or a comment) must include a section of check results in a fixed format, one line per check:
`CHECK <exit code> <head sha> <target sha> <command>`
followed by that command's final result line (for example `Ran 812 tests ... OK`). `<target sha>` is the commit on `origin/<TARGET>` the candidate last merged or was based on (PR 上必须有一段固定格式的检查结果，每条一行：`CHECK <exit code> <head sha> <target sha> <command>`，后跟该命令最后结果行；`<target sha>` 为实现者最后一次合入或基于的 `origin/<TARGET>` 提交).
Do not merge the pull request.

**Waiting for CI / 等 CI：** Stop as soon as you post your final comment—do not stay behind to wait for CI; the relay monitors pre-merge checks and handles failures（交完最后一条留言就停，不等 CI，CI 由接力盯，红了接力会处理）。Only when `交付设定` or the project supplement requires observing CI results, wait with a single foreground blocking command carrying `--interval 120`: `gh pr checks <PR> --watch --interval 120`. Never leave `gh run watch` without `--interval` running in the background, and never write a polling loop of `gh run view` or `gh pr checks` sleeping less than 60 seconds（不在后台挂不带 `--interval` 的 `gh run watch`，不写 sleep 短于 60 秒的 `gh run view`、`gh pr checks` 查询循环）。

## Final action

Before posting the final comment, clean up what this round started: stop every
background process you launched (monitors, dev servers, `sleep`, `tail -f`, and
the like), and remove every container you started. Stop a process only by a PID
you recorded when you started it, or with `kill $(lsof -ti tcp:<your port>)`;
never `pkill -f`. Start a container with `docker run --rm`, or label it
`ng.worktree=<absolute worktree path>` (the label `cleanup.py` reads); remove any
long-running container before the final comment (交活前停掉自己起的后台进程：只按启动时记下的
PID 停，或 `kill $(lsof -ti tcp:<自己的端口>)`，不用 `pkill -f`；容器用 `docker run --rm`
用完即删，或打上 `ng.worktree=<worktree 绝对路径>` 标签，常驻容器在最后一条留言前删掉).

Before pasting command output into the final comment, remove absolute paths and machine names. If the privacy scan refuses the text, rewrite it as the hint says; never look for another way to post it (回执里贴命令输出前，去掉绝对路径和机器名；被隐私扫描拦下就按提示改，不换办法绕开).

When you fix a test defect (false negative, false positive, or flaky test), add one line per fixed defect in the final comment in the exact format `测试问题：<测试文件路径> <漏报|误报|不稳> <第N条|没管到>` (`漏报` = missed defect, `误报` = false alarm, `不稳` = flaky; `第N条` cites the rule number in `skills/lead/TEST-RULES.md`, or `没管到` if not covered). Write only path, type, and cause—never paste test output (每修一处测试问题，在交活留言里按固定格式写一行 `测试问题：<测试文件路径> <漏报|误报|不稳> <第N条|没管到>`，只写路径、种类、条号，不贴测试输出).

Each round ends with one comment on `ISSUE`. Its first line is exactly
`DONE <head sha>` when complete or `BLOCKED <reason>` when stopped. Post that comment from the shell so the sha is produced by `git rev-parse` inside the posting command (e.g. `gh issue comment <n> --body "DONE $(git rev-parse HEAD) ..."`), never typed; when the body comes from a file the sha must be expanded before writing it (e.g. `sha=$(git rev-parse HEAD); printf "DONE %s\n..." "$sha" > file; gh issue comment <n> --body-file file`). After posting, read the comment back (`gh issue view <n> --comments`) and confirm its first line is `DONE` plus a 40-character hex sha equal to the PR head, reposting if not. Then give
the pull-request number, every acceptance command, its actual result line,
and any failure classified as new or pre-existing. Upon receiving new review
comments, a subsequent round can begin (每轮以一条首行 `DONE <sha>` 的留言结束，之后收到新的评审意见可以开始下一轮). Do not commit, push, or
comment again after this comment until new review comments arrive.
