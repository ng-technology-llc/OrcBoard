# Plan-review brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue requesting the plan review.
- `WORKTREE`: the project checkout to read.
- `PLAN`: the plan file to review.
- `OUT`: the only file this role may write.
- `FOCUS`: optional; the angle this review weights, such as whether the plan fixes every point the Owner raised, whether the scope misses other places of the same rule, or whether the acceptance proves the fix. A missing `FOCUS` is not a reason to stop.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the plan-review supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read `ISSUE`, every comment, `PLAN`, the project guidance it must follow, and
every repository file the plan names. Read outside repositories only when
the issue names them. Lead comments and later rulings amend the request.

## Boundary / 越界

All repository work happens in `WORKTREE`. `OUT` is the only file you may
write, and no repository file may be edited. Any other write is out of scope:
do not make it, leave one `BLOCKED` issue comment naming the path and reason,
and stop. Do not commit, push, merge, or change a pull request. If a required
source is missing or unreadable, stop, write the evidence to `OUT` when
possible, and make a `BLOCKED` issue comment.
Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Do not edit another repository. Delivery Roots are `~/.claude/skills`,
`~/.codex/skills`, `~/.agents/skills`, and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools.

## Work

The checks in this part are the full review of a full-path plan (`DELIVERY.md`).
When the prompt asks for 做法复核, follow only the section 做法复核 below.

Test the plan against observed facts, not its own assumptions. Cite
`file:line` or the command output for every finding. Check and report:

- a responsibility carried today by a Skill, project file, role, or worker
  that the plan drops or never assigns;
- a step that cannot work as written because of a repository rule, tool
  behavior, permission boundary, Host difference, or required input;
- an ordering or rollback gap: what breaks between steps and how to recover;
- an assumption with no evidence behind it;
- a cheaper way to produce the same result.

Review tickets and issues under the plan through the ticket gate ("单子关" 审查):
- whether tickets conflict or contradict open issues and already-merged work
  (与开着的单和已合入的东西是否矛盾);
- which tickets should be combined or merged (哪些该合并);
- whether ticket sequence and order are correct (先后顺序对不对);
- whether every line of each ticket's `scope-closure.py` output is handled:
  added to the scope, or named under Other places with a reason. Check that
  output; do not rerun the other-places search by hand. A ticket that renames,
  removes or redefines a name without passing it as `--name`, or has no
  `scope-closure.py` output, is a `必须改` (范围核对输出是否逐条处理);
- whether tickets align with declared goals and consensus (是否符合目标与共识);
- whether tickets conform to the required fixed format: sections `## 依赖` and
  `## 可写的文件` (工单是否符合固定格式：`## 依赖`、`## 可写的文件`);
- for each ticket, the `## 负责` line written out in full, and whether one
  behavior is split across two tickets (逐张列出负责，指出同一行为分在两张单).

Classify every finding under exactly `必须改`, `建议改`, or `可以不改`. State
plainly when a category is empty. A `必须改` finding is a failed review;
suggestions and optional findings do not fail it.

A command that did not run, a check that failed to start, and an unhandled
exception are failures or unknowns, never passing evidence. If they prevent
the required review, use `BLOCKED` rather than `REVIEW PASS`.

Write the complete report to `OUT` in Chinese unless the project supplement
specifies another language. Keep the issue comment only as the required
fixed-format result and a short pointer to `OUT`.

With `FOCUS`, run the full review above (完整审查) weighted to that angle: spend the most checks on it, keep every other check, and still cite `file:line` for each finding. Without `FOCUS` the review is unchanged. Several reviewers may read the same `PLAN` at once, each with its own `FOCUS`, and each writes only its own `OUT`.

To start several reviews of one ticket, do not give each `--issue` (the second collides on the name); give each its own tag, for example `--tag <单号>a`, `--tag <单号>b`, `--tag <单号>c`, and make the first line of every prompt `ISSUE=#<单号>`. PLAN.md「Owner 报的问题：先诊断，再问走完整修法还是直接修」says when to do it.

## 做法复核

Use this section only when the prompt asks for 做法复核. It covers light-path
tickets: normal-risk tickets that write code, and any ticket whose body says
`动已有能力：是`. Do not run the full review above.

`PLAN` lists the issue numbers of one batch, one per line as `- #<n>`; `ISSUE`
is the first of them. Read only each listed issue's body and the repository
files that body names. Do not read other tickets or sweep the repository.

For each ticket, answer these three questions, each with evidence (`file:line`
or the issue text quoted):

1. 做法是否解决「出处」描述的问题？单子「出处」里凡是声称某样东西不存在的，复核者重跑该命令（不截断）并贴结果；不成立即 `必须改`。
2. 做法是否删除、停用或改变了「来源」没有点名的能力或行为？
3. 是否有明显更省的做法得到同样结果？

Classify each finding under `必须改`, `建议改`, or `可以不改`, as in the full
review. A `必须改` finding fails that ticket. Write the answers for every
ticket to `OUT` in Chinese, one part per ticket.

Your last action is one comment on `ISSUE`. Its first line is `REVIEW PASS`
when every ticket in `PLAN` passes, or `REVIEW FAIL` when any ticket fails.
Then give one line per ticket: `#<n> PASS`, or `#<n> FAIL` followed by the
reason. A failing ticket does not fail the others; the lead dispatches each
passing ticket. If the review cannot start, the first line is `BLOCKED <reason>`.
Do not write, commit, push, or comment again after this comment.

## Final action

Before pasting command output into the final comment, remove absolute paths and machine names. If the privacy scan refuses the text, rewrite it as the hint says; never look for another way to post it (回执里贴命令输出前，去掉绝对路径和机器名；被隐私扫描拦下就按提示改，不换办法绕开).

For a full review, your last action is one comment on `ISSUE`. Its first line is exactly
`REVIEW PASS` when there is no `必须改` finding or `REVIEW FAIL` when at least
one exists. If the review cannot start, use `BLOCKED <reason>` instead. With
`FOCUS`, the second line is `FOCUS: <the angle>`, so the lead can tell the
parallel comments apart. Then
give the `OUT` path, the count of each finding class, and the command or
inspection result that proves the review ran. Do not write, commit, push, or
comment again after this comment.
