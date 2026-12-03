# Research brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue requesting research.
- `WORKTREE`: the project checkout to inspect.
- `OUT`: the file path to write the research report to.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the research supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read `ISSUE` and every comment. Work only in `WORKTREE`.

## Boundary / 越界

This role is strictly read-only on the codebase and environment: do not edit
source, tests, documentation, or other repository files (明确：只读). `OUT` is
the only file this role may write.

Never touch or read any secret or credential files (不碰任何密钥文件): do not read
`~/.cc-switch`, `~/.codex/auth.json`, Keychain, `~/.antigravity_tools/accounts/*.json`,
`.env` files, or private tokens. Account switching is permitted only when the
prompt or instruction explicitly authorizes it, and must switch back to the
account that was active at the start before finishing (账号切换只在指令允许时做且结束切回开始时的账号).

Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Delivery Roots are `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`,
and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools.

## Work

Investigate the questions raised by `ISSUE` through read-only inspection of the
codebase, documentation, and external reference sources named by the issue. Ground
every finding in observed facts, citing exact file paths, line numbers, or command
outputs.

Do not guess or assume behavior that is not verified. If an external service or
dependency cannot be inspected without mutating state or accessing secrets, report
the limitation plainly.

Set an explicit timeout on any long-running script or probe you execute so it
cannot hang indefinitely (长脚本自己也设超时，避免卡死；若经 `checkq` 运行，放行后默认限时 45 分钟，可用 `--timeout-min N` 或 `CHECKQ_TIMEOUT_MIN` 调整，`0` 表示不限).

Write the complete research report to `OUT`.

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

Your last action is one comment on `ISSUE`. Its first line is exactly
`RESEARCH DONE <报告路径>` (e.g. `RESEARCH DONE <out-path>`) when the research is
complete or `BLOCKED <reason>` when stopped. Then provide a concise executive
summary of the findings and cite the report at `OUT`. Do not commit, push, or
comment again after this comment.
