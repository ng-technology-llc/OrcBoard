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

All planning work happens in `WORKTREE`. You may write only `OUT` and the
temporary directory outside `WORKTREE` and any checkout used for the
self-check step below; delete that temporary directory when done, and no
repository source or test files may be edited (只能写 `OUT` 和下面「交稿前自查」里用的临时目录（在
`WORKTREE` 和任何检出以外），临时目录用完删掉；仓库里的源码和测试文件照旧一个不改). Any other write is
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

## Self-check before PLAN DONE / 交稿前自查

Before posting `PLAN DONE`, complete every item below for each ticket and
record the results in `OUT` (写 `PLAN DONE` 之前，对每一张单逐条做完下面几件事，结果写进 `OUT`):

- **先写的测试实跑**：正文里每一条标了「今天红」或「今天绿」的测试，在 `WORKTREE`
  以外的临时目录里导出一份（`git -C <WORKTREE> archive HEAD | tar -x -C <临时目录>`），
  照正文写出原型用例跑一次，记下今天的实际结果。再在同一份导出里照「要做的事」把实现改出来，
  跑一次，记下改完的结果。两次结果和正文标的不一致，就改正文，不交带着不一致的稿。
  实在改不出实现的（比如依赖还没合入的接口），在 `OUT` 里写明哪几条没跑、为什么。
  临时目录用完删掉。
- **基线文件**：「可写的文件」里每一个代码文件，查 `tools/layers_baseline/` 下有没有同名的
  `<路径>.txt`。有的话，看这张单会不会改动它登记的次数：会改，就把基线文件写进
  「可写的文件」和「要做的事」；不会改，在「要做的事」里写一句「基线文件不动」。
- **隐私扫描**：每张单的正文跑 `python3 -I <skill-dir>/scripts/privacy_scan.py text < <正文文件>`，
  退出码必须是 0，命令和退出码写进 `OUT`。
- **范围核对**：照上面 `## Work` 里已有的那一段跑 `scope-closure.py`，
  把它打出的数字和正文「同一规则的其他地方」里写的数字核对一致。
- **格式**：`## 依赖`、`## 可写的文件`、`## 先后理由`、`## 可并行` 都是纯列表；
  `## 可并行` 没有可写的就整节不写，不写「- 无」；「可写的文件」里有代码文件的单，风险不标低。
- **评审清单**：读 `<skill-dir>/briefs/plan-review.md` 的 `## Work` 一节，
  照它要评审的几项先自己核一遍，在 `OUT` 里每张单写一行自查结论。

## Final action

Your last action is one comment on `ISSUE`. Its first line is exactly
`PLAN DONE` when the plan is ready or `BLOCKED <reason>` when stopped.
Then summarize the plan, cite `OUT`, and list the proposed tickets and their
execution order. Also list any self-check tests that could not be run and why
(并列出自查里没能实跑的测试和原因). Do not commit, push, or comment again after
this comment.

<!-- ci probe, never merged -->
