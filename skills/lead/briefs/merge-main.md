# Merge-main brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue being brought up to date.
- `PR`: the pull request for that issue, when one exists.
- `BRANCH`: the pushed issue branch to update.
- `WORKTREE`: the checkout in which all work happens.
- `TARGET`: the branch to merge into `BRANCH`.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the merge-main supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read the issue and every comment. Confirm that `WORKTREE` is on `BRANCH` or
is the detached checkout of `BRANCH` the lead named; if not, stop with
`BLOCKED`.

## Boundary / 越界

Write only conflict resolutions required to merge `TARGET` into `BRANCH`.
Those resolutions must stay inside the issue's writable-file section
(预计会改的文件) or project supplement. Read the risk from the `风险：` line in
the issue body.

- Low or normal risk (`低`/`low`, `普通`/`normal`): when a conflict resolution
  needs a file outside that list, edit it directly, with the resolution kept
  strictly minimal. List every such file in the final comment, after the first
  line, under a `清单外的改动` section, one line per file with its path and reason
  (低风险或普通风险的单，解决冲突需要清单外文件时直接改，并在最终评论首行之后的 `清单外的改动` 小节里逐个列出).
- Stop with `BLOCKED` naming the file and reason, aborting the merge and making
  no edit for that file, when the file is listed under the issue's `## 不许碰`;
  when the change would touch money, delete data, handle secrets or credentials,
  change merge decisions, or change the parsing of review verdicts; or when the
  issue's goals contradict each other (停工情况：文件在 `## 不许碰` 里、会碰钱、删数据、密钥或凭据、合并判定或评审结论解析、单子目标自相矛盾).
- High risk, or a risk line that is missing or unclear: a conflict resolution
  that needs a file outside the list aborts the merge, makes no edit for that
  file, leaves one `BLOCKED` comment on `ISSUE` naming the conflicting path and
  reason, and stops (高风险或风险不明的单，清单外文件的冲突一律 abort、留 `BLOCKED`、停工).

Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Work only in `WORKTREE`, and do not edit another checkout or another
repository. Delivery Roots are `~/.claude/skills`, `~/.codex/skills`,
`~/.agents/skills`, and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools.

Never rebase, reset pushed history, or force-push. Never merge the pull
request itself; this role only merges `TARGET` into `BRANCH`.

## Work

Fetch the current `TARGET`, verify `BRANCH` and the remote branch agree with
the lead's parameters, then merge it normally. Preserve both sides' meaning
in every conflict.

For a log under `memory/`, keep every entry from both sides in date order.
For any other conflict, stop instead of guessing: abort the merge, leave one
`BLOCKED` comment on `ISSUE` with the conflicting hunks and paths, and stop.

After a conflict-free merge or a permitted resolution, run every issue
acceptance command exactly as written and the project's full check from
`交付设定` or its merge-main supplement. A skipped test, suite startup error,
or unhandled exception is a failure. If a failure may be pre-existing, run
the same command on a clean `TARGET` checkout and classify the observed
result; an unclassified failure remains a failure.
Create that checkout with `git worktree add --detach <tmp> origin/<TARGET>`;
after the comparison, remove it with `git worktree remove <tmp>`.

Push `HEAD:BRANCH` as a fast-forward update only. If that push is rejected,
do not force it; stop with `BLOCKED` and name the rejected ref.

## Final action

Before pasting command output into the final comment, remove absolute paths and machine names. If the privacy scan refuses the text, rewrite it as the hint says; never look for another way to post it (回执里贴命令输出前，去掉绝对路径和机器名；被隐私扫描拦下就按提示改，不换办法绕开).

Your last action is one comment on `ISSUE`. Its first line is exactly
`DONE <new head sha>` when the merge is pushed or `BLOCKED <reason>` when
stopped. Post that comment from the shell so the sha is produced by `git rev-parse` inside the posting command (e.g. `gh issue comment <n> --body "DONE $(git rev-parse HEAD) ..."`), never typed; when the body comes from a file the sha must be expanded before writing it (e.g. `sha=$(git rev-parse HEAD); printf "DONE %s\n..." "$sha" > file; gh issue comment <n> --body-file file`). After posting, read the comment back (`gh issue view <n> --comments`) and confirm its first line is `DONE` plus a 40-character hex sha equal to the PR head, reposting if not. Then give the `PR` number when present, each conflict and how both
sides were preserved, every acceptance and full-check command with its actual
result line, each failure classified as new or pre-existing, and the
`清单外的改动` section if any file was changed outside the list. Do not
commit, push, or comment again after this comment.
