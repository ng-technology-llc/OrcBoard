# Plan brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue or objective to plan.
- `WORKTREE`: the project checkout in which all research and planning happen.
- `OUT`: the file path to write the plan or ticket breakdown to.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the plan supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read `ISSUE`, every comment, and the repository files relevant to the plan.
Lead comments and later rulings amend the planning objective. Work only in
`WORKTREE`.

## Boundary / 越界

All planning work happens in `WORKTREE`. `OUT` is the only file you may
write, and no repository source or test files may be edited. Any other write is
out of scope: do not make it, leave one `BLOCKED` issue comment naming the path
and reason, and stop. Do not commit, push, merge, or change a pull request.
Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Delivery Roots are `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`,
and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools.

## Work

Ground the plan in observed repository facts rather than assumptions. Cite
`file:line` for existing interfaces, contracts, or configuration.

Design tickets that conform to the repository's ticket format:
- `## 依赖` (dependencies, or `无` when none);
- `## 可写的文件` (expected files; optional `## 不许碰`);
- clear acceptance criteria and verification commands;
- bounded scope per ticket;
- for a ticket from an Owner request, `来源：R<编号>` as its first line (the
  request's number in `requests.json`), never the Owner's words: a ticket holds no
  quote, email, account or machine name, private address, path with a user name,
  or name of another project or client;
- for a ticket whose `来源：` is not `来源：R<编号>` or the old `来源：Owner` (or
  has no `来源：` line), a `值得做：<一句话，说明不做会怎样>` line before the first `## ` heading;
- for a normal or high risk ticket, a `## 合入后确认` section with one command
  or observable result the lead can check after merge and its expected result,
  or `- 无：<reason>` when none can be checked; a result that only shows after
  time passes is written as `- 到 <时间或事件>：<命令或现象>，期望 <结果>`;
- for a ticket created on or after 2026-11-15 08:00 UTC, a `## 负责` section
  with exactly one line `- <文字>` saying which piece of work the ticket owns,
  and a `## 先后理由` line `- #<a>：<理由>` for each dependency `#a`, the reason
  citing the rule number in PLAN.md's 「先后六条规则」; a `## 可并行` line
  `- #<n>：<理由>` names a ticket that may run alongside this one in the same
  code lane.

`## 依赖`, `## 可写的文件`, `## 先后理由` and `## 可并行` are pure lists: one item
per line, with no parenthetical note and no explanatory sentence; put those in
another section. `## 负责` is one line of the same kind. `ticket-gate.py` rejects
any other line. A correct example:

```markdown
## 依赖
- #12

## 可写的文件
- `skills/example/scripts/tool.py`
- `skills/tests/current/test_example.py`
```

For each ticket, feed its draft body on standard input to
`python3 <skill-dir>/scripts/scope-closure.py --repo-dir <WORKTREE> --body /dev/stdin`
(this writes no file), adding `--name <identifier>` for every name the
ticket renames, removes or redefines. Put each line it prints into the scope,
or under the ticket's Other places with why it needs no change, and keep the
command and its output in `OUT` (PLAN.md step 3, Other places).

Check that the ticket breakdown meets the objective without gaps, sequencing
issues, or conflicting changes. The lead dispatches the breakdown without
waiting for Owner approval and reports its size and reasons afterward; flag in
`OUT` only a goal that is itself unclear.

Write the complete plan to `OUT`.

## Final action

Your last action is one comment on `ISSUE`. Its first line is exactly
`PLAN DONE` when the plan is ready or `BLOCKED <reason>` when stopped.
Then summarize the plan, cite `OUT`, and list the proposed tickets and their
execution order. Do not commit, push, or comment again after this comment.
