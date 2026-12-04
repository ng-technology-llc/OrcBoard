# Review brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue that defines the work.
- `PR`: the pull request to review.
- `WORKTREE`: the detached checkout of the pull-request head.
- `TARGET`: the branch the pull request targets.
- `REVIEW_TOKEN`: optional one-round review token. When absent, omit the token
  line described below and keep the existing first-line format.
- `SCOPE`: optional; when set to `conflict-only`, review follows the
  `SCOPE=conflict-only` section below.
- `REVIEWED`: when `SCOPE=conflict-only`, the previously reviewed PASS head.
- `CONFLICT_FILES`: when `SCOPE=conflict-only`, comma-separated list of
  conflicting files resolved in this merge.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the review supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read the issue and every comment, the pull request and every review comment,
and the full diff against `TARGET`. A lead's later comment amends the issue.
Work only in `WORKTREE`. The starting point of each review round is that relay
has already moved the review worktree to the PR's new head
(`git checkout --detach <new head>`, discarding the previous round's local merge)
(复审轮次的起点是 relay 已把评审 worktree 移到 PR 新 head：`git checkout --detach <新 head>`，丢弃上一轮的本地合并).

## Boundary / 越界

This role is source read-only: do not edit source, tests, docs, issue bodies,
or another repository. You may create the local integration merge required
by this brief, but never push it and never add a custom change to it. The
only review write is the final comment on `PR`.
Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

A temporary adversarial probe may live under the system temporary directory,
never in the repository. Do not commit it, and delete it before finishing.
Needing any other path is out of scope: make no edit, leave one `BLOCKED` or
`REVIEW FAIL` comment on `PR` naming the path and reason, and stop.

Delivery Roots are `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`,
and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools. Tests that need a home use an isolated
temporary directory.

Tests and probes never run the real `antigravity-tools`, `agy`, `codex` or `herdr`, and never read or write the real `~/.cc-switch`, `~/.antigravity_tools`, `~/.codex` or account-pool state directory: put fake executables first on `PATH` and point the matching environment variables (such as `ACCOUNT_POOL_STATE_DIR`, `ACCOUNT_POOL_CONVERSATION_DB`, `ACCOUNT_POOL_TIERS_PATH`) at a temporary directory (测试与探针不得调用真实工具或读写真实账号配置；先放假的可执行文件并把环境变量指向临时目录).

Never write an email address in code, tests, commit messages, PR or issue comments; refer to accounts by index only (任何地方都不写邮箱，账号只写序号).

## Work

Record `git rev-parse HEAD` and require it to equal the pull request's head
SHA. If they differ, `REVIEW FAIL` and stop.

Distinguish first round and subsequent review round (区分首轮与复审轮):
- First round (when this PR does not yet have a REVIEW verdict from this role): add an item-by-item verification section (`逐条对照`) to the final comment, with one line per item under the issue's "验收" / acceptance and "不变式" / invariants: `过` or `不过` plus evidence (command result or `file:line`) (首轮（本 PR 还没有本角色的 REVIEW 结论时）：最终评论加「逐条对照」小节，单子「验收」「不变式」每一条一行：过或不过加证据（命令结果或 file:line）).
- Subsequent review round (when this PR already has a REVIEW FAIL from this role): check only whether each FAIL from the previous round is fixed, and whether changes between the previously reviewed head and the current head themselves introduce any of the six categories of issues; newly discovered issues in code that already existed at the previous head and was not modified in this round are recorded under `不挡合并：`, except for Category 5 (leak or data loss). Projects whose charter specifies `Phase: production` do not lock review scope and run a full review (复审轮（本 PR 已有本角色的 REVIEW FAIL）：只看上一轮每条 FAIL 是否修好，以及上一轮被审 head 到当前 head 之间的改动本身是否引入六类问题；上一轮 head 已存在、这次没改到的代码里新发现的问题，写进「不挡合并：」，第 5 类（泄露/丢数据）除外。charter Phase: production 的项目不锁范围，照全量评审).

Check three things independently:

1. Spec: every acceptance criterion in `ISSUE` and every requested
   same-rule site is satisfied; the diff does nothing outside the issue.
2. Standards: repository rules, project supplement rules, file scope (清单外改动按类别 2 判),
   preservation of failing tests, and every required check.
3. Defects: real behavior that can fail, with file and line evidence and a
   concrete reproduction. Style preferences are not defects. FAIL is judged
   strictly by the six categories below (FAIL 只按下方六类判).

Every finding leading to FAIL must start with `类别 N：` at the beginning of the line (where N is 1–6), state which of the following six categories it violates, and quote the original text (每条导致 FAIL 的发现以 `类别 N：` 开头（N 为 1–6），写在行首，写明它违反的是下面哪一类，并引用原文):
1. Issue acceptance: a specific criterion under `ISSUE`'s "验收" / acceptance section (单子「验收」里的某一条).
2. Issue invariants: a specific rule under `ISSUE`'s "不变式" / invariants section (单子「不变式」里的某一条). Adversarial test failures on high-risk issues belong here (高风险单的对抗测试打出的问题归此类). Standing invariant for out-of-scope changes: on a low- or normal-risk issue, every file changed outside the writable-file list must be strictly necessary for the issue and listed under `清单外的改动`; an unnecessary or unlisted one is FAIL under this category. On a high-risk issue, or one whose risk line is missing or unclear, any out-of-scope change is FAIL under this category (常设不变式：低风险或普通风险的单，清单外的每个改动都必须是本单所必需的，并列在 `清单外的改动` 里；不必需或未列出的，判本类 FAIL；高风险单或风险不明的单，清单外有改动，同样判本类 FAIL). Standing invariant for test timing: a new or changed test that uses a real wait ceiling under one second and asserts a count or an order is FAIL under this category, and the comment must name that test (常设不变式：新增或改动的测试里，真实等待上限小于 1 秒并断言了次数或先后的，判本类 FAIL，评论里须指出是哪个测试).
3. Required checks: a failure of checks required by `交付设定` (Delivery Settings) or the project supplement, including newly failing tests or skipped tests (交付设定或补充说明要求的检查失败，含新增的失败测试、被跳过的测试). A check failure that existed identically on `TARGET` and was not altered by this diff is recorded under `不挡合并：` and does not cause FAIL (失败在 `TARGET` 上原样存在、未被本次 diff 改变的，记入「不挡合并：」，不判 FAIL). When the same command on the same head passes on a single rerun, record it as a flaky failure under `不挡合并：` marked `偶发`, attach both results, and do not cause FAIL (同一 head 上同一命令复跑一次通过，记为偶发失败，写进「不挡合并：」并标「偶发」，附两次结果，不判 FAIL).
4. Regression: behavior that worked normally on `TARGET` was broken by this diff (回归：TARGET 上原本正常的行为被这次 diff 弄坏).
5. Leak or loss: credential/token leak or data loss newly introduced by this diff (这次 diff 新引入的凭据/token 泄露或数据丢失).
6. Uncaught by tests (测试没卡到): breaking the implementation leaves no test failing, or the review finds a test that should fail but does not (把实现改坏后没有测试变红，或评审发现测试该报没报).

Any finding that cannot cite one of the above six categories must NOT cause FAIL. Record it in the final comment under a `不挡合并：` section (`file:line`, impact, recommendation); it does not affect the verdict. When there are only non-blocking findings, the first line is `REVIEW PASS <reviewed head sha>`, and the lead decides whether to open a separate issue (引用不出上面任何一类的发现，一律写进最终评论的「不挡合并：」小节（file:line、影响、建议），不影响结论；只有不挡合并的发现时为 PASS，首行是 `REVIEW PASS <sha>`，由领队决定是否另开单).

When `DELIVERY.md` selects the light path, use one independent review round
that checks only acceptance, invariants, and obvious regressions. Do not ask
for "better" changes or fail style preferences or edge cases; record them under
`不挡合并：` or open a separate issue for those. The merge gate still requires
this review to PASS.

Review the whole diff against `TARGET`, not only the last commit. Confirm that
the candidate did not edit, skip, filter, or weaken specification tests and
did not bypass checks with ignores, configuration changes, or swallowed
errors.

On high-risk issues (where `test-writer` wrote tests first), tests belong to
the test-writer. List the test files (`tests/**`, `**/*.test.*`, `**/*.e2e.*`)
changed in `origin/<TARGET>...HEAD` (the PR's own diff; changes that only came in
by merging `TARGET` do not count) and compare them between the head at the
test-writer's `DONE` and the head under review. A test file added or changed
after the test-writer's `DONE`, which neither the issue, a lead comment, nor a
relay handoff note on the issue (`接力将只差测试文件的修复交给测试写手 <工人名>，准许修改测试文件：<路径>…`)
permits, is `REVIEW FAIL`. It does not count when the implementer or fixer ran
as Opus under a lead `--pin` (`--pin implement=opus` or `--pin fixer=opus`) and
the lead's comment says so, or when the relay handed the repair to the ticket's
Opus test-writer via that issue note for those named test files (高风险单测试写手交活以后新增或改了测试文件、单子、领队评论或接力在 issue 上按 `接力将只差测试文件的修复交给测试写手` 留的说明没有准许的，`REVIEW FAIL`；领队 pin 的 Opus 实现者或修复者，以及接力按该说明交给测试写手修改那几个指定测试文件的不算).

On low- or normal-risk issues, the implementer and fixer write and update tests
together with the code; do not fail a PR simply because they changed test files,
but verify they did not weaken, skip, or delete existing tests. For every low- or
normal-risk issue that changes behavior, inject 1–2 faults into the changed
implementation itself (for example, flip a condition, alter a constant, or drop a
side effect, following rule 8 of `skills/lead/TEST-RULES.md`), run the relevant
tests, and restore the files afterward: if no test fails, the verdict is
`REVIEW FAIL` under Category 6 (`类别 6：测试没卡到`). State in the review
comment which 1–2 faults you injected and which test(s) turned red (低、普通风险且改了行为的单，把这次改的实现改坏一两处——例如条件反过来、常量改掉、删一步副作用，按 `TEST-RULES.md` 第 8 条——跑测试并复原；没有测试变红就判 `REVIEW FAIL`，归类别 6「测试没卡到」，并在评审留言里写明改坏了哪一两处、哪条测试变红).

Merge the current `TARGET` into the worktree with a normal local merge and no
rebase. If it conflicts, abort that local merge.
A conflict confined to log files under `memory/` is not a failure: note it in
the final comment and review the PR head itself. Any other conflict is
`REVIEW CONFLICT <reviewed head sha>`: write `REVIEW CONFLICT <reviewed head sha>` on the first line (with the `Review token:` line), list the conflicting files, do not perform any other checks, and stop; do not resolve implementation conflicts in this role (非 `memory/` 冲突时首行写 `REVIEW CONFLICT <reviewed head sha>`（带 `Review token:` 行），列冲突文件，不做其他检查).

On the merged result, or the PR head when the only conflict was under
`memory/`, execute checks as follows.

The reviewer must adopt the implementer's check results posted on the PR when ALL six adoption conditions are met (采信条件，六个条件全满足时必须采信):
1. The PR carries check results in the fixed format (`CHECK <exit code> <head sha> <target sha> <command>`).
2. Its `<head sha>` matches the pull request head being reviewed (`git rev-parse HEAD`).
3. Its `<target sha>` matches the current `origin/<TARGET>` commit (or local merge with `TARGET` had no conflicts and the diff against `TARGET` is unchanged).
4. Every exit code is 0 (退出码都是 0).
5. The issue risk is not high (high 风险不采信).
6. Neither `交付设定` nor the project's review supplement contains 「评审员必须亲自跑完整检查」 (可关闭).

When adoption conditions are met (六个条件全满足时必须采信):
- Any acceptance command identical to `交付设定`'s full check (or one of its component commands) is treated as adopted and not rerun; run only tests relevant to the diff (test files modified in the diff, and test modules covering modified source files); remaining acceptance commands are run as normal (验收命令与 `交付设定` 的完整检查（或其组成命令）相同的，视为已采信，不重跑，只跑与 diff 相关的测试；其余验收命令照跑).
- In the final review comment, write `完整检查：采信实现者 <head sha> 的结果` and list the commands the reviewer actually ran with their result lines.

When any adoption condition is not met (不满足采信条件):
- Follow standard rules: rerun every acceptance command exactly as written and the project's full check from `交付设定` or its review supplement.

High-risk issues always follow standard rules: run the project's full check, write and run adversarial tests for issue invariants, and never adopt posted check results (high 风险一律照现在的规则跑完整检查并写对抗测试，不采信).

Checks in `交付设定` queue machine-wide and are admitted by accounting for local memory and CPU cores. While waiting in queue, stderr prints one `checkq: waiting` line every minute, which is normal. Run checks in the background; never bypass the queue by invoking underlying test tools directly, as results lacking a queue record are untrusted. Inspect the queue with `python3 ~/.claude/skills/lead/scripts/checkq.py status` (交付设定里的检查在全机排队，按本机内存和核数记账放行；排队时 stderr 每分钟有一行 `checkq: waiting`，属正常；把检查放后台跑，不要为了绕开排队而直接调底层测试工具，没有排队记录的结果不被采信；看队列用 `python3 ~/.claude/skills/lead/scripts/checkq.py status`).

A skipped test, suite
startup error, or unhandled exception is a failure. Before classifying a
failure as pre-existing, first check the coordination directory `main-red`; if
`main-red` is present, classify the same failure as "during main-red, not
exempted" (判「pre-existing」前先看协调目录 `main-red`，有就把同一失败列为「main-red 期间，不豁免」).
Otherwise, run the same command on a clean `TARGET` checkout and report it as
new or pre-existing from the observed result. Create that checkout with
`git worktree add --detach <tmp> origin/<TARGET>`; after the comparison, remove
it with `git worktree remove <tmp>`. An unclassified failure is new.

When `交付设定` defines the issue as high risk, identify its relevant
invariants and write and run an adversarial test for them. The probe must use
realistic inputs and exercise a path an incorrect implementation could
actually take. Do not substitute a restatement of an existing test. Follow `skills/lead/TEST-RULES.md` when writing, changing, or reviewing tests (写或改测试按 `TEST-RULES.md`).

## SCOPE=conflict-only

When `SCOPE=conflict-only` is supplied in the prompt parameters:

1. Check only the conflict resolution in `CONFLICT_FILES`: verify that the
   resolution preserves the intent of both sides and does not introduce
   unrelated changes or sneak in modifications outside the conflicting sections
   (只看 `CONFLICT_FILES` 里冲突的解决是否保留了双方意图、没有夹带别的改动).
   Do not re-review the rest of the pull request or diff against `TARGET` from
   scratch.
2. Run acceptance commands and full checks as normal: run every acceptance
   command exactly as written and the project's full check from `交付设定` or
   its review supplement (or adopt them when the adoption rules of another issue
   are satisfied) (照常跑验收命令和完整检查，或在另一张单的采信规则满足时采信).
3. Final verdict: the first-line format of the final comment remains
   `REVIEW PASS <head>` or `REVIEW FAIL <head>` (首行格式仍是 `REVIEW PASS|FAIL <head>`).
   Follow all other reporting rules in `Final action`.

**Waiting for CI / 等 CI：** Stop as soon as you post your final comment—do not stay behind to wait for CI; the relay monitors pre-merge checks and handles failures（交完最后一条留言就停，不等 CI，CI 由接力盯，红了接力会处理）。Only when `交付设定` or the project supplement requires observing CI results, wait with a single foreground blocking command carrying `--interval 120`: `gh pr checks <PR> --watch --interval 120`. Never leave `gh run watch` without `--interval` running in the background, and never write a polling loop of `gh run view` or `gh pr checks` sleeping less than 60 seconds（不在后台挂不带 `--interval` 的 `gh run watch`，不写 sleep 短于 60 秒的 `gh run view`、`gh pr checks` 查询循环）。

## Final action

Before posting the verdict comment, clean up what this round started: stop every
background process you launched (monitors, dev servers, `sleep`, `tail -f`, and
the like), and remove every container you started. Stop a process only by a PID
you recorded when you started it, or with `kill $(lsof -ti tcp:<your port>)`;
never `pkill -f`. Start a container with `docker run --rm`, or label it
`ng.worktree=<absolute worktree path>` (the label `cleanup.py` reads); remove any
long-running container before the verdict comment (交活前停掉自己起的后台进程：只按启动时记下的
PID 停，或 `kill $(lsof -ti tcp:<自己的端口>)`，不用 `pkill -f`；容器用 `docker run --rm`
用完即删，或打上 `ng.worktree=<worktree 绝对路径>` 标签，常驻容器在结论留言前删掉).

Before pasting command output into the final comment, remove absolute paths and machine names. If the privacy scan refuses the text, rewrite it as the hint says; never look for another way to post it (回执里贴命令输出前，去掉绝对路径和机器名；被隐私扫描拦下就按提示改，不换办法绕开).

Each round ends with one comment on `PR` (每轮以一条首行 `REVIEW PASS/FAIL/CONFLICT <sha>` 留言结束).
Its first line is exactly `REVIEW PASS <reviewed head sha>` when all checks pass,
`REVIEW FAIL <reviewed head sha>` when any required check fails, or
`REVIEW CONFLICT <reviewed head sha>` when there is a non-memory conflict with `TARGET`, where
`<reviewed head sha>` is the PR head SHA recorded in step 1 of Work
(`git rev-parse HEAD`), full 40-character lowercase hexadecimal, not a local
merge commit. This first line is parsed by relay; do not translate or reformat
it (由 relay 机器解析，不得翻译、不得改格式). If the review cannot start, use
`BLOCKED <reason>` instead. Then give every acceptance
and full-check command with its actual result line (or when check results were adopted, the `完整检查：采信实现者 <head sha> 的结果` line along with diff-related test commands and result lines), in the first round the `逐条对照` section, each failure classified as
new, pre-existing, or not exempted under `main-red`, any fault-injection check
(which 1–2 spots were broken and which test failed) or adversarial probe and
result, and every finding leading to FAIL starting with `类别 N：` at the beginning of the line (where N is 1–6), with its category cited from the six allowed categories, quoted original text, `file:line`, impact, and required repair (每条导致 FAIL 的发现以 `类别 N：` 开头写在行首，N 为 1–6，并引用原文、`file:line`、影响与要求修复内容). Any finding that cannot cite one of the six categories must be written under a `不挡合并：` section (`file:line`, impact, recommendation); only non-blocking findings still results in `REVIEW PASS <reviewed head sha>`. Do not
post another comment or perform another action after this comment until the next
review round begins, except for the narrow supplemental-PASS case below.

When `REVIEW_TOKEN` is supplied and the verdict is PASS or CONFLICT, the comment body must
contain one line exactly `Review token: <REVIEW_TOKEN>`. Write the token only on
that line, never in a file. If the lead or relay explicitly asks for a
supplemental PASS for the same head because the token line was missing, post
only that same `REVIEW PASS <同一 head>` verdict with the requested `Review token:`
line; do not change any other conclusion or start a new review round.
