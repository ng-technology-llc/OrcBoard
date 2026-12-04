# Issue Delivery

This is the default lifecycle for one issue. A repository's own delivery Skill
wins while it exists. Otherwise read its `交付设定` before starting and apply
the project's role supplements from `<skill-dir>/briefs/`.

The unit is one issue, one branch, and one pull request. There are no
increments or batches. Release or deploy only when the user asks.

## 1. Pick startable work

List open issues, reject unready or blocked ones. Full-path work must not share
writable paths with another in-flight issue. When light-path tickets share a path, read DISPATCH.md §1 merge:.
Split an issue that cannot be reviewed in one pass. A missing decision or
interface is a split defect: fix the issue before dispatch and record why. When a file boundary is missing, read PLAN.md, Work split defects.

Give each issue a risk tier from `Delivery Settings`. Judge it by the worst
consequence, not by keywords:

- **High:** a mistake would actually charge money, delete data or leave state
  unrecoverable, expose credentials, or let unreviewed code merge. Migrations,
  authentication, approvals, deletion, and secrets are examples only when
  they carry one of those consequences.
- **Normal:** feature code, ordinary defects, and records, display, quota
  records, or email masking that cannot cause a high-risk consequence.
- **Low:** copy, styling, and documentation.

The charter's `Phase: development | production` selects the delivery path
(default `development`). In `development`, choose by risk:

- **Light path:** normal or low risk. Before dispatch, the approach check in PLAN.md step 6 applies; other tickets skip
  it. The implementer writes tests together with the code following `TEST-RULES.md` (section 3). Use one
  independent review round following `briefs/review.md`.
- **Full path:** high risk, and every issue while the phase is `production`.
  The rest of this lifecycle applies unchanged, with adversarial tests and a
  full independent review. A high-risk issue is delivered alone with its own
  pull request and review.

## 2. Open the issue branch

Create `issue-<n>` from the target branch in a worktree outside the repository
when the project requires that. Record the exact base commit. Never reuse a
worktree that belongs to another live issue.

## 3. Failing tests

Only high-risk issues start with failing tests written first by Opus, the
strongest model (`test-writer`), because on high-risk issues the tests decide
what the implementation has to satisfy. `roles.py dispatch --relay` therefore
starts the relay at the `test-writer` (with the `test-writer` brief) only when
`--risk high`, queued or not; the relay starts the implementer only after the
red tests are on the branch.

On the light path (normal or low risk), `roles.py dispatch --relay` dispatches
the implementer directly (checking the machine-wide cap and queuing if full),
and the implementer writes tests together with the code following
`skills/lead/TEST-RULES.md`. On the full path (high risk), each judgment
sentence in the issue gets a test, and each hit under "same rule elsewhere" gets
one too. Use at least two realistic fixture rows and at least one real code
path. The new tests must fail on the branch for the named missing behavior twice
in a row. When unsure on a high-risk issue, write the test.

`--no-tests-first "<reason>"` is redundant on low- or normal-risk issues (it is
accepted with a `note:` line and is no longer written to `decisions.md`). A
high-risk issue refuses the flag.

On high-risk issues, test files (`tests/**`, `**/*.test.*`, `**/*.e2e.*`)
belong to the `test-writer`. An implementer or fixer who finds a test that has
to change replies `BLOCKED`, and the lead dispatches the Opus `test-writer`.
The only other workers who may edit test files on a high-risk issue are an
implementer or fixer the lead dispatched with `--pin implement=opus` or
`--pin fixer=opus`; a fix that only changes test timing after a flaky CI run
goes to such an Opus fixer. On low- or normal-risk issues, the implementer and
fixer write and edit tests alongside code following `skills/lead/TEST-RULES.md`.

## 4. Candidates

Dispatch exactly one candidate per issue. A candidate works only in its own
worktree and branch, leaves the failing tests unchanged on high-risk issues (and
writes tests together with code on low- or normal-risk issues), runs the
project's acceptance commands, commits, and reports the exact result.

## 5. Open the pull request

Merge the target branch into the issue branch once, before the checks, resolving conflicts without rebasing or force-pushing; then run the issue's checks on the merged head. Once the checks start, a target that moves again is not chased: do not merge or rerun again. Merge once more and rerun the checks only when the push or the pull request shows a conflict with the target. Open one pull request per issue against the target branch, with `Closes #<issue>` and the checks as
they actually ran.

## 6. Review and fix

Use a fresh `review` worker as an independent agent with independent context
and strong thinking. It reads the issue, pull request diff, standards, and
project supplement, merges the target branch into the reviewed head, and
conducts review following `briefs/review.md`.

When the PR carries check results in the fixed format (`CHECK <exit code> <head sha> <target sha> <command>`) for the reviewed head, `<target sha>` matches `origin/<TARGET>` (or diff is unchanged after clean merge), all exit codes are 0, and risk is not high, the reviewer must adopt the implementer's check results; execution of acceptance commands and diff-relevant tests follows `briefs/review.md`. A project can opt out by writing `评审员必须亲自跑完整检查` (reviewer must run full check personally) in its `交付设定`. In all cases, post-merge checks (relay `--fast-check-cmd`) remain unchanged as the safety backstop.

On the light path, review follows `briefs/review.md`: first round conducts item-by-item verification, subsequent review rounds lock scope to previous FAIL items and new changes, FAIL is judged strictly by the six allowed categories, and non-blocking findings are recorded under 「不挡合并：」 without blocking merge (the lead decides whether to open a separate issue).

For every issue that changes behavior, the reviewer breaks 1–2 spots in the
changed implementation to confirm a test turns red; for a high-risk issue, the
reviewer also writes adversarial tests for the issue invariants and breaks each
new rule once to see a test fail. A failure (including no test failing when the
implementation is broken) is
`REVIEW FAIL`. A non-memory conflict with the target branch is `REVIEW CONFLICT`
(does not count as a FAIL round, does not count towards `--max-rounds`, and is returned to the implementer to merge target). On the first REVIEW FAIL for a low- or normal-risk issue, the original implementer's tab is closed and repair escalates to a fixer dispatched at high strength in the original worktree; subsequent repairs stay with that fixer. High-risk issues remain with the original implementer. On high-risk issues, the fixer changes code only unless authorized for test files; on low- or normal-risk issues, the fixer may update tests alongside code without loosening, skipping, or deleting tests (`TEST-RULES.md` rule 6). Then run a fresh review.

The default stop count is two review rounds. A second failed round returns the
findings to the lead (`wake: review-failed`) to split or clarify tickets.

## 7. Merge

Merge is executed by `scripts/relay.py`. The merge condition is: PASS on the PR
head plus the ability to merge cleanly without conflicts into the current target
branch (a conflict confined to `memory/` or `.changeset/` dispatches merge-main; any other conflict wakes the lead). Every configured check and extra
pre-merge gate from `Delivery Settings` must be satisfied. A failure must be
reproduced against the current target branch before it is called pre-existing
or flaky.

Relay also brings the PR up to the target branch itself: before it dispatches a
review, and once more before the merge, when `origin/<TARGET>` has moved, it
calls GitHub's update-branch (at most 3 times per issue, then
`wake: update-branch-limit`). A conflict from update-branch takes the existing
conflict path. The updated head differs from the head in the implementer's
`CHECK` line, so the reviewer does not adopt that line and runs both layers
itself (`relay.py` leaves the review brief's adoption rule as it is); this is
expected and the implementer does not repost. A merge commit relay made before the review inherits the worker's `DONE`
only through the updates relay itself recorded in `branch_updates`; a head
somebody else pushed still needs its own review. Before relay dispatches a repair
or conflict round it fetches the PR branch and fast-forwards the worker's clean
workspace, so the worker starts from the updated head.

After merging, run Delivery Settings' `Post-merge check` on
`main` (corresponding to relay's `--fast-check-cmd`). Within one project the
check runs serially: relays of that project take a lock in their coord
directory, and a relay that finds it held waits without a timeout or wake.
Across projects on one machine, the checks share the machine-wide budget of
`checkq` (see the 全机检查排队 section in [DISPATCH.md](DISPATCH.md)), with
merge priority; the waiting has no timeout and no wake. When it turns red, relay
writes `main-red` and prints `wake: main-red`; during `main-red`, only fix
issues may be merged. A fix issue states in its `出处` how often the symptom
has appeared before; from the second occurrence on it must state the root cause
(see [WAKE.md](WAKE.md) §4).

When the project sets `Deploy confirmation`, relay runs it after a green code
check, with no machine-wide lock. It only checks that a deploy the project has
already started has landed; it never starts one, which is why it is not the
same as `Release or deploy` (never without the user). A failure writes no
`main-red`, and it does not hold other issues: this issue still closes and
merges, and the lead is woken once with `wake: deploy-failed` (see
[WAKE.md](WAKE.md) §4). Later failures of the same incident only update
`deploy-red`; the next passing confirmation removes it.

close the issue. Relay merges. Then run the cleanup in WAKE.md §3 step 4. A worker report is a claim; only a rerun or a fresh review
is a pass.

## 8. Continue

Return to startable work. Do not release or deploy with the issue merge unless
the user explicitly asked. Record the next blocker. When there is something to
tell the user, answer what they asked and state the result, any risk, and the
decision they need; the overview is `ledger.py`; open questions are in
`questions.json`.

## Cross-cutting rules

- Test scripts label every Docker container they start with
  `ng.worktree=<absolute worktree path>` so `cleanup.py` can remove it when
  that worktree is gone or its issue is finished. Containers without that label
  are never touched.
- When launching a worker or confirming it started, read DISPATCH.md §4.
- A missing verdict means redo the step, never `FAIL` and never a winner.
- Nudge, stall, and wait limits are relay's; on no-conclusion, loop, timeout, or api-error follow WAKE.md §4.
- When watch reports a worker, read WAKE.md §7.
- When quota is exhausted, read WAKE.md §4 exhausted.
- Do not merge a branch while a release or deploy is in flight.
- When a worker is blocked by a missing plan fact, read PLAN.md, Work split defects.

## Delivery Settings

A project writes this section in its AGENTS.md. A missing field uses the
default shown here. The project's per-role supplement link wins over the fixed
brief when they conflict. Writing `评审员必须亲自跑完整检查` disables check-result adoption during review.
选模型和角色备选不是交付设定，项目不得写；`Exceptions to roles.json` 一类字段不被承认

| Field | Default |
| --- | --- |
| Test command | the project's documented focused test command |
| Post-merge check | the fast command from `Test command` |
| Pull request target | the repository's development branch |
| High-risk definition | the worst-consequence judgment in step 1 |
| Extra pre-merge gate | none |
| Release or deploy | never without the user |
| Deploy confirmation | none |
| Role supplement | `<skill-dir>/briefs/<role>.md` only |
| Stop count | two review rounds |
| Worktree root | `<parent-of-main-checkout>/<repo-name>-wt/` (outside the repository) |
| Done means | merged into the target branch |
