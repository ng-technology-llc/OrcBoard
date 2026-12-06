# Wake Handling

This document specifies what the lead does upon waking up from a notification,
a background task, or relay completion.

## 1. Routine on every wake

Run exactly one command:

```bash
python3 <skill-dir>/scripts/wake.py --prefix <prefix> --coord-dir <coord-dir>
```

In a project whose development branch is not `main`, add `--target <branch>`.

Handle each printed line in order:

- `owed:`: a cold-read draft reply has not been sent yet. Send that reply first (or settle with `python3 <skill-dir>/scripts/owed.py drop <draft> --why "<reason>"` if deciding not to send, or `owed.py sent <draft>` when transcripts are unavailable) before handling the remaining lines.
- `startable:`: dispatch the ticket after the gate in §2.
- When `merge:` or `order:` is printed, handle them as DISPATCH.md §1.
- `missing:`: fix the ticket's missing or invalid section.
- `review-needed:`: the ticket waits for its approach check (做法复核). Send the
  batch of such tickets from one Owner answer to one `plan-review` worker in
  做法复核 mode, once for the batch, and dispatch none of them until §2 says so.
- `new:`: normalize the issue, add labels, or notify the Owner. When a `new:`
  line carries `隐私=`, the public issue had a privacy hit or an inconclusive
  scan (`隐私=没有结论`); follow the project's leak procedure, never quote the
  issue text in your reply, and do not restart `--wait-new` until every such
  line clears (it returns immediately while one remains), then restart it once
  cleared.
- `version: content-changed <hash>`: **keep this session / 不换会话**;
  immediately reread `SKILL.md`, `DISPATCH.md`, `WAKE.md`, `PLAN.md`, and
  `DELIVERY.md` under `<skill-dir>`; workers read the briefs, so the lead need
  not reread them. Write the new `content_hash` into `skill-baseline`, the output
  of `sh "<skill-dir>/scripts/skill-version.sh" --entry` into
  `skill-hooks-baseline` (this also covers a coordination directory that lacks
  it), record the update in `decisions.md`, and continue in this session.
- `version: hooks-changed <hash>`: the frontmatter of the delivered `SKILL.md`
  (its hooks block, which a live session cannot reload) differs from
  `skill-hooks-baseline`. `--entry` hashes only that frontmatter block, so body
  edits and sync notice blocks never change it. When `content-changed` is
  printed with it, handle only this line: the restarted/successor session records
  both baselines in preflight. Wait for a stable point (no pending PASS waiting
  for merge, and all relays waiting for workers). Then follow the active mode:
  - When `ORCBOARD_LEAD_LOOP=1` (in-place `lead-loop` session under hc): update
    `HANDOFF.md` (`正在想：` and `下一步：`), stop `watch.py`, record the restart
    in `decisions.md`, launch `python3 <skill-dir>/scripts/seat.py successor` in
    the background with Claude Code's `run_in_background` (`cmd_successor` writes
    `<coord-dir>/handover-exit.json`, waits until this pane reaches
    `idle`/`done`, sends `"/exit"`, and prints `ok: in-place <pane>`), then
    finish this turn. When `lead-loop` restarts `/lead` in place with a fresh
    `orc.session_id` and synced `seat.json`, step 1 runs `seat.py check` ->
    `seat.py claim` cleanly.
  - When `ORCBOARD_LEAD_LOOP` is not set (cross-tab succession): run
    `python3 <skill-dir>/scripts/seat.py successor` in the background with
    Claude Code's `run_in_background`; the script opens a new tab and sends
    `/lead succeed <current pane>` to the new session. Wait for `ok:` or
    `failed:`. On `ok:`, stop the background successor task if it is still
    listed, then handle the takeover prompt normally. When the takeover prompt
    arrives, stop that background task before replying `HANDED-OFF`.
  On `failed:`, report the entire line to the Owner.
- `watch: not running`: `watch.py` is not running for this project, yet the
  project still has work (an unmerged `relay-*.json`, or a worker of this prefix
  in this workspace). Restart it now as a background task with the command in
  `SKILL.md` step 5 (§7 says the same after every watchdog exit).
- `owner:`: immediately report the notice to the Owner.
- `closed:`: record it in `decisions.md`; tell the Owner only when they ask or the closed window is one they know.
- `confirm-due:`: first confirm the merge has reached delivery (§3 step 1), then do that issue's 合入后确认 exactly as written, and record the result with `python3 <skill-dir>/scripts/ledger.py confirmed --issue <n> --item <k> --result pass|fail|drop --note "…"`. On `fail`, open a defect issue. If it cannot be done yet, move it with `python3 <skill-dir>/scripts/ledger.py later --issue <n> --item <k> --by <N>h|<N>d` (`--by` is required).
- `request-bad:`: a record in `requests.json` will not read back, and every write is refused until it is fixed. Repair it with `python3 <skill-dir>/scripts/requests.py update --id <R> --title "…"` (or `--now` or `--next`); if none can, tell the Owner which record is bad. Never edit the JSON by hand.
- `request-missing:`: an open request has no `title` or no `now`. Add only the missing field with `python3 <skill-dir>/scripts/requests.py update --id <R> --title "…"` or `--now "…"`; do not rewrite the other fields.
- `question-unlinked:`: an open question in `questions.json` has no `waiting_owner` request pointing to it. Link it with `python3 <skill-dir>/scripts/requests.py update --id <R> --state waiting_owner --waiting-question <题号> --now "…"` (`--now` starts with `"待你决定："` and the first 50 characters of the title); if no request exists yet, record it first per [REQUESTS.md](REQUESTS.md).
- `ff: <old>..<new>`: wake fast-forwarded the clean main checkout to its target
  branch. Nothing to do; do not tell the Owner or record it.
- `stale:`: printed only when the main checkout is at least 20 commits behind its
  target and wake could not fast-forward it (not on the target branch, has local
  changes, or has diverged). Open an issue in this project or tell the Owner.
  Do not switch branches or discard changes to fix it yourself.
- `error: <subcommand> <first line>`: report it and diagnose that subcommand.
- `ledger: 同步还没追平，…`: `ledger.py sync` prints it to stderr when it hit its page limit; it saved what it read and the next sync resumes from there. `wake.py` drops it, so it shows only when sync is run by hand. Nothing to do.
- `wake: nothing`: continue waiting.

`wake.py` runs, in order, owed replies (`owed:`), `ticket-gate.py`, `skill-version.sh`, the relay scan,
the watchdog check (`watch: not running`),
`pool.py refresh`（`account-pool` 技能按 `LEAD_POOL_SCRIPT`、本地配置、同级目录与已安装技能目录依次解析） when the ledger is over
30 minutes old, the ledger stage (`ledger.py sync`, which prints the `confirm-due:`, `request-bad:`, `request-missing:`, and `question-unlinked:` lines), `cleanup.py --close-finished --yes`, the main-checkout
fast-forward, and `ticket-gate.py --new`. Apart from fast-forwarding the main
checkout when its conditions hold and registers confirmations in `confirms.json`, it does not change `skill-baseline`, relay
files, or `HANDOFF.md`. It drops `kept:`, overlap, and risk lines.

### Board messages about the watchdog or a stopped relay

The board sends two kinds of automatic request, each starting with
`【看板自动消息】` (the same opening as the quota-recovery wake): ① the watchdog
is not running while the project still has work in flight; ② a relay has
stopped while its ticket is not merged. The board sends each anomaly once and at
most one message per lead every 30 minutes. A message that starts with
`【看板 · 单聊】` or `【看板 · 查询】` and says the watchdog is not running (for
example 「看守未运行」) is handled like ①. The Owner's words from the board carry
no opening now (`【看板 · 单聊】` is no longer sent), so an Owner message without
an opening that says the watchdog is not running is handled the same way. An
automatic message (`【看板自动消息】`) is not the Owner's words: do not record it
with `requests.py`.

- ① Watchdog not running: list the processes with `ps -ax -o command=` and look
  for a `watch.py` process with this `--prefix` and `--coord-dir`. Restart it as
  a background task with the command in `SKILL.md` step 5 only when none is
  running.
- ② Relay stopped: the watchdog restarts a stopped relay by itself (§7 case a),
  so do not restart the relay by hand. Only check that `watch.py` runs, as in ①.

`wake.py` prints `watch: not running` for the watchdog; a stopped relay prints
no line of its own. Handle each message once: check first, and if this wake or
an earlier one already restarted the watchdog, do not restart it again or start
a second copy. Then reply with one line giving the result, for example 「已重启看守。」,
「看守在运行，无需处理。」, or 「看守在运行，接力由它拉起。」.

### Proactive context handover (`【看板自动消息】上下文交接`)

When woken by `【看板自动消息】上下文交接（context_limit | batch_done | manual）` (triggered proactively when an `hc` `orcboard lead-loop` session reaches `>= 320,000` context tokens with `>= 30` minutes of continuous idle, when a full batch of issues finishes cleanly, or via manual handover):

1. Refresh ONLY the `正在想：` and `下一步：` lines in `<coord-dir>/HANDOFF.md` to summarize current state and what runs next (first appending legacy content to `HANDOFF-archive.md` once if needed).
2. Stop any running background `watch.py` task if active and record the handover reason in `decisions.md`.
3. Under `ORCBOARD_LEAD_LOOP=1` (`hc`), run `python3 <skill-dir>/scripts/seat.py handover --reason <reason> --mark-only` (writes `<coord-dir>/handover-exit.json`), then finish this turn cleanly without starting new work so the pane reaches `idle`/`done` and the board/base delivers `"/exit"`. (Or launch `seat.py handover --reason <reason>` in the background via `run_in_background`.)
4. `orcboard lead-loop` checks `<coord-dir>/handover-exit.json` on exit code `0`: with an active handover marker and exit `0`, it assigns a fresh `--session-id`, syncs `orc.session_id` and `seat.json` (recording `previous_session` and transition grace window so `lead_health` never misreports `taken`), resets the fast-exit counter, and launches `/lead` cleanly. Unexpected exit `0` without an active handover marker still rotates to a fresh `--session-id` + `/lead` under the 3-exits-in-60s circuit breaker without pre-syncing handover metadata (and non-zero exits stop immediately).
5. **Dual-world redline (`herdr` vs `hc`)**: legacy `herdr` TUI panes (`ORCBOARD_LEAD_LOOP` unset) do not support `seat.py handover`; never send `/exit` or close the pane directly—use cross-tab `seat.py successor` (`TAKEOVER`) only.

## 2. Ticket gate and plan review

Before dispatching candidate tickets:

- When the full path applies (high risk, or the charter phase is `production`),
  newly opened or modified `ready-for-agent` tickets, including tickets created
  in this repository by leads of other projects, must be dispatched to a
  `plan-review` worker first. Dispatch the ticket only after `plan-review`
  yields `PASS`.
- Light-path tickets dispatch after the ticket gate. A `review-needed:` ticket
  waits for its 做法复核 approach check (PLAN.md step 6) first; that check is
  the only `plan-review` a light-path ticket gets.
- Exception: tickets split from an Owner-reported problem that the Owner sent down the 完整修法 path get no separate 做法复核; the 2–3 parallel `plan-review` workers replace it. See PLAN.md「Owner 报的问题：先诊断，再问走完整修法还是直接修」.
- After a full-path ticket passes `plan-review`, or a light-path ticket passes its 做法复核 check or is fixed as PLAN.md step 6 says, run `python3 <skill-dir>/scripts/ticket-gate.py --reviewed <单号…>`. The gate reports that ticket again only when its body changes after that run.

## 3. Merge wake (`merged:`)

When woken by a `merged:` signal (printed by `watch.py`, §7, as `merged: #<n> <sha>`):

1. For tickets in this repository, verify that skill delivery has reached the
   merged commit: for OrcBoard self-installed skills, run `orcboard skills status`
   (or check `managed_by == "orcboard"` and `project_commit` in `<id>/.ng-managed.json`
   under `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`, refreshing via
   `orcboard skills sync`); for externally synced skills, check `repository_commit`
   in `<id>/.ng-managed.json` or `tools/sync_sources.py --status`.
2. Tell the Owner what was merged and any risk or decision that needs them,
   plainly and without the process.
3. For each request in `requests.json` whose work is now merged and reported to the Owner, run `python3 <skill-dir>/scripts/requests.py done --id <R> --did "…" --result "…" --now "…"`; `did` and `result` are one or two 书面陈述句 each (rules in [REQUESTS.md](REQUESTS.md)). `--now` is a 书面陈述句 (rules in [REQUESTS.md](REQUESTS.md)) with the same meaning as the sentence you just told the Owner; do not copy that spoken sentence (不照抄), so the board shows what they heard.
4. Run `python3 <skill-dir>/scripts/cleanup.py --prefix <prefix> --repo <main-checkout> --worktree-root <Worktree root> --close-finished --yes`; handle each `closed:` line as in §1; do not report `kept:` lines one by one, but do read the last `unsure-summary:` line and handle it as §7 case f says when it reports more than ten. When it prints `skipped: cleanup running (…)`, another cleanup was running: this round acted on nothing and printed no `unsure-summary:` line; nothing needs handling, and the next wake runs it again. The relay already ran its own cleanup once more after the main CI wait; this step still runs, to collect what the relay does not handle (other tickets' leftovers, broken-link directories).
5. Run `<skill-dir>/scripts/ticket-gate.py` and dispatch all newly unlocked tickets at once (`go.py wait` 已打出下一张，叫醒例行照旧).
6. If there are no living relays, run `<skill-dir>/scripts/ticket-gate.py --wait-new --interval 600` in the background.

If the merged ticket has a `## 合入后确认` section, `ledger.py sync` registers it when the issue closes, and the wake prints `confirm-due:` when it comes due (§1). Carry out that check once, after the merge has reached delivery (step 1), and record the outcome with `ledger.py confirmed` (§1). Do not mark a request `done` in step 3 until every confirmation of its tickets is `pass` or `drop`. If the outcome differs from the expected result, leave the request open and open a defect issue for it. A `- 到 <时间或事件>：…` line cannot be checked now: it waits as an open confirmation and prints `confirm-due:` when that time or event comes, and the request stays open until that check has passed.

## 4. Wake reason handling (`wake:`)

When woken by a `wake:` signal from relay, branch on the reason. `watch.py` (§7) prints it as `wake: #<n> <reason> <detail>`, or as `wake: main-red`, `wake: deploy-red`, or `wake: <branch>-ci-red` (`main-ci-red` for main) for a red marker; the issue is `#<n>`. A startup wake that relay prints without writing any state (`relay-running`, `contract-error`, an internal `error` at startup) is not seen by `watch.py`; the relay has exited, so the watchdog reports that stopped relay as case a (§7) instead.

- **`review-failed`:** The lead attempts one remediation pass directly (splitting
  the ticket smaller, clarifying requirements, or adjusting worker selection).
  Record the cause with `<skill-dir>/scripts/stats.py set-cause` and document the decision in
  `decisions.md`. If review fails again after this retry, escalate to the Owner.
- **`main-red`:** The target branch failed post-merge validation. Open a fix
  issue immediately and write its number with
  `python3 <skill-dir>/scripts/go.py fix-main-red --issue <n>` (or, when
  dispatching that fix, `go.py start --fixes-main-red`). Only fix issues may
  merge while `main-red` is active. The fix issue's
  `出处` line states how many times this same symptom has appeared before and
  the earlier issue numbers. Count it in two places and add the two counts:
  each record that lists that file (in `files`, or `file` in an old record) in
  `<coord-dir>/ci-reruns.json`, including the issue number on the record; and each incident in
  `python3 <skill-dir>/scripts/stats.py main-red --project <prefix> --since all`
  whose failure line is the same (an old incident printed with `-` as its
  failure line does not match). From the second occurrence on, the fix issue
  must state the root cause; a rerun that passed is not accepted as the fix.
  The relay checks each failing sha once: a later relay on that same sha does
  not rerun the check, so a later relay never clears a flaky red by itself.
  At the first occurrence only, if the target branch has gone green with no fix
  issue (for example a CI rerun passed), verify with one command that the commit
  named in the marker, or a later one, passes the check, record the result in
  `decisions.md`, delete the `main-red` marker, and run
  `roles.py relay-restart --prefix <prefix> --issue <n>` on the stopped relay.
  From the second occurrence on, this paragraph does not apply.
- **`main-red-waiting`:** The marker had no readable `fix_issue`, or another
  fix issue kept the relay waiting past its limit. If `fix_issue` is empty,
  open the fix issue and write its number with
  `python3 <skill-dir>/scripts/go.py fix-main-red --issue <n>` (or, when
  dispatching that fix, `go.py start --fixes-main-red`), then restart the
  relay with `roles.py relay-restart --prefix <prefix> --issue <n>`. If a fix
  issue already exists, inspect its progress before deciding whether to
  restart.
- **`deploy-failed <sha> <failure line>`:** The code check on the target was
  green, but the project's `Deploy confirmation` failed. This is not a broken
  main: no `main-red` is written, no other relay waits, and the issue that was
  merging is already closed. Read the failure line. If it is a timeout, open no
  issue: wait for the next merge's confirmation, or run the project's own
  confirmation command once by hand. If a deploy job failed, open an ordinary fix
  issue; do not use `go.py fix-main-red` and do not write `main-red`. Relay
  removes `<coord-dir>/deploy-red` by itself at the next passing confirmation.
  When woken with `deploy-failed`, also check if a `<coord-dir>/*-ci-red` marker
  is present (an incident failing both deploy confirmation and CI logs
  `<marker> also set` and keeps `deploy-failed` as the final wake line).
- **`main-ci-red <sha> <failure line>`, or `<branch>-ci-red <sha> <failure line>` for another target:** The code check on the target passed,
  but a configured `required_checks` check failed on the target branch for this
  merge commit. This is not a broken local check: no `main-red` is written, other
  relays do not wait to merge, and the issue that was merging is already closed
  and cleaned up. Relay wakes the lead once per incident and writes
  `<coord-dir>/<target>-ci-red`: `main-ci-red` when the target is main, and
  `<branch>-ci-red` for another target such as `ui-a-ci-red` or `dev-ci-red` (a `/`
  in the branch name becomes `-`). Watchdog prints the other-branch line as
  `wake: ui-a-ci-red ui-a 红 <sha> <failure line>`, so say in the reply which
  branch is red; a red dev or ui-a is not a red main. Relay removes that
  branch's marker by itself at the next passing required check on the same target
  branch whose commit contains the marker commit (`git merge-base --is-ancestor <marker_sha> <green_sha>`); another
  branch's marker is left alone. A
  workflow run preempted and cancelled by a newer push run (`conclusion ==
  "cancelled"`) does not count as red and does not wake. Open an ordinary fix
  issue for the CI failure; do not use `go.py fix-main-red` and do not write
  `main-red`. When woken with `main-ci-red` or `<branch>-ci-red`, also check if
  `<coord-dir>/deploy-red` is present.
- **`checks-failed`:** A required check failed. Relay has already rerun once
  when every failed file was outside the pull request and none of those files
  was in `<coord-dir>/ci-reruns.json`. A rerun that passed is not a fix.
  `rerun-limit` means the commit has no rerun left: one rerun per commit is
  allowed in total, and a rerun the lead did by hand (`manual`) uses it as
  much as one relay did (`auto`). Read the log and dispatch a fixer; do not
  rerun again. The lead reruns CI by hand only with
  `python3 <skill-dir>/scripts/rerun.py <run-id>` (failed jobs only). It checks
  the budget first and records the rerun in `ci-reruns.json`; `gh run rerun`
  and the rerun endpoints of `gh api` are denied by the lead's guard. When
  `rerun.py` refuses (exit 1 names the earlier rerun and where it came from;
  exit 2 means the count could not be read), do not work around it: read the
  log and dispatch a fixer. `python3 <skill-dir>/scripts/reruns.py check --head
  <sha>` is the read-only form of the same question (exit 1 and `rerun-limit`
  mean the limit is used up). An attempt whose jobs were all cancelled before
  any of them started does not count. Restoring with `rerun.py` a run that
  was cancelled before it started (CI yielded to another pull request) uses
  no budget either: no earlier attempt of that run ran, so the line says
  「补跑让掉的检查，不占名额」 and relay may still rerun the commit once (#2138).
  `ci-incident <scope> <kind>` (#1520) means a failed job of the commit ran
  under one of the CI incident lights (`pool:<label>`, `host:<machine>` or
  `app`; `python3 <skill-dir>/scripts/cisignal.py` shows which are on) and the
  light stayed on for the relay's whole `--ci-incident-max-wait` (45 minutes):
  the relay recorded and reran nothing. Do not rerun: find the CI operator, or tell
  the Owner. To rerun once the light is out, run `rerun.py <run-id> --wait` only
  in the background (`run_in_background`), as it can wait up to 45 minutes; in
  the foreground use only `rerun.py <run-id>` without `--wait` (exit 1 names the
  lit light; with `--wait`, exit 3 means it stayed on). The offline light needs
  10 minutes to come on and 15 to go out, so 45 minutes only cover an incident of
  about 30. When the relay resumes after your answer and the light is still on,
  it waits another 45 minutes and wakes you again.
  `repeat <file>` means that file already failed once outside a pull request:
  open a fix issue whose `出处` lists every `ci-reruns.json` record for that
  file (a record lists its files in `files`; an old record has `file`). A rerun that later passed is not the fix. When a required check was
  skipped and not in `skippable_checks`, the wake text includes `skipped <name>`:
  relay wakes immediately without retrying, as rerun cannot fix a conditionally
  skipped check. For any other
  `checks-failed`, including one that still fails after that rerun, read the
  log, dispatch a fixer, and after the new head is pushed run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
  `waiting_fix` (#1518) is the relay step of a pull request held back for a fix
  ticket: its checks are red, every failed test file is on one open ticket's
  `## 修的测试`, and none is in the pull request's diff. The relay neither
  reruns nor wakes you; `relay-<n>.json` has `waiting_fix: {issue, since}` and
  the log has a `waiting_fix:` line naming the ticket. Do nothing while the
  ticket is on its way and do not rerun the pull request by hand (`rerun.py`
  refuses with `等 #<修复单> 合入`, with or without `--pr`; without it, it finds the
  run's one open pull request itself). When the ticket merges the relay updates the
  branch once and judges the new head. You are woken with `checks-failed` and
  one of these texts: `#<修复单> 合入后仍红` (the fix merged and the pull request is
  still red; the fix did not cure it, so read the log and dispatch a fixer, and
  the relay does not hold the pull request a second time; when the text adds
  `分支没有更新`, the relay did not update the branch because the target was not
  ahead of the head, so check whether the fix really reached the target the pull
  request builds on before blaming the fix), `#<修复单> 关了没合入`
  (the ticket was closed with nothing merged: decide whether the fix is still
  coming), `等 #<修复单> 超过 24 小时` (the ticket is still open after a day: chase
  it), or `合入后更新分支没成` (GitHub refused the update: on a merge conflict dispatch
  merge-main, otherwise read the refusal in the relay log).
  After handling any of these run `roles.py relay-restart --prefix <prefix>
  --issue <n>`.
- **`review-token-missing`:** First open the PASS on the pull request and
  identify who posted it. If this round's reviewer posted it and is still
  present, use `herdr agent prompt <reviewer name>` to ask for another PASS
  for the same head with `Review token: <REVIEW_TOKEN>` in the body; the token
  is already in that reviewer's prompt. Keep the first line unchanged, then
  restart the relay with `roles.py relay-restart --prefix <prefix> --issue
  <n>`. If the reviewer is gone, or still does not post a valid PASS, close
  that worker's tab (`herdr tab close <tab>`) and restart the relay the same
  way so it dispatches a fresh reviewer with a new token. If
  someone other than this round's reviewer posted it, report that to the
  Owner, do not merge, and do not restart the relay.
  A plain restart does not rotate the token while its hash is already saved.
- **`blocked`:** (a) When a worker posts `BLOCKED` with a question for the lead,
  decide it and record the ruling on the issue as a comment whose first line is
  neither `DONE` nor `BLOCKED`, then run `roles.py relay-restart --prefix <prefix>
  --issue <n>`: when restarting from a `blocked` wake that was waiting on that
  worker, `relay-restart` automatically prompts the stopped worker to re-read
  the issue and the lead's latest comment. If you need to edit the issue body
  first, pass `--no-prompt-worker`, finish the edit, then prompt the worker
  manually or restart again. (b) After a review FAIL: If the FAIL was about acceptance you can
  revise (not code), comment on the issue with the revised acceptance (a
  comment whose first line is neither `DONE` nor `BLOCKED`), then restart the
  relay with `roles.py relay-restart --prefix <prefix> --issue <n>`. The worker
  re-runs the checks and posts `DONE <same head>` without a new commit; relay
  then sends that unchanged head to a fresh review. The DONE must come after
  your comment. Without such a comment, a same-head DONE is ignored and nothing
  is re-reviewed. Each re-review counts toward `max_rounds`. Finished
  `test-writer` and round-1 `review` tabs may already be closed; relay saves a
  Claude worker's Herdr `agent_session.value` before closing and resumes it by
  `session_id` on repair handoff or round-2 review, while non-Claude workers
  without a recorded `session_id` and round 3 onward dispatch fresh.
  Relay only counts a `BLOCKED` that comes after the latest valid DONE and that
  no wake has answered yet; an older one never makes it wake `blocked` again.
  (c) `BLOCKED 隐私扫描拦下：<类别>`: the shim of a project with `privacy: required`
  (DISPATCH.md §4.1) refused the worker's text twice, so nothing but this line was
  posted. Do not ask the worker to paste the blocked text on GitHub, do not run the
  real `gh` for it, and do not turn `privacy` off. Read the worker's pane
  (`herdr pane read <pane>`) for the category, line number and suggested wording.
  If the text really holds private content, tell the worker in its pane what to
  write instead (`工作树内 <相对路径>`, 「本机」「测试机」, 「另一个项目」) and have it
  post its conclusion again. If the scan is wrong, leave the worker stopped and
  open a ticket for the scan rule. After the wording is settled, comment on the
  issue with a ruling that itself passes the scan and run `relay-restart` as in (a).
- **`exhausted`:** Relay already records the exhausted account and automatically redispatches in a new tab with `RESUME=yes` across candidate accounts and fallback models in the worker's worktree. A pool-dispatched worker (`account` is neither empty nor `none`) switches accounts and redispatches up to 12 times (`POOL_SWITCH_MAX = 12`) on quota without consuming the 2-redispatch cap; pinned workers also switch accounts through the pool and wake only when the pool is completely exhausted. For a static agent (no account pool or `account=none`), relay skips the agent that just hit quota and redispatches automatically at most 2 times per role per issue (`MAX_AUTO_REDISPATCHES = 2`). A wake text with `redispatched=2` applies only to static agents and means that cap is reached: handle it per item 2 below (stop dispatching and report the reset time). A wake text with `pool_switches=12` means the pool switch limit is reached. Distinguish runtime quota from dispatch-time exhaustion:
  1. If a running worker hits quota (the screen shows 429) outside relay or manual recovery is needed, re-dispatch the worker; `roles.py` switches accounts through account-pool or uses the role's fallback.
  2. When relay wakes with `exhausted`, `roles.py dispatch` reported `exhausted`
     with `earliest=` because all candidate accounts and fallback models are
     currently unavailable. Stop dispatching, report the earliest refresh time
     to the Owner, and wait for reset per the dispatch-time quota exhaustion
     routine. 叫醒文字带 `pin=`，或 `relay-<N>.json` 的 `pins` 里有该角色时，表示指定的 agent 用不了；只报不换，把整行和恢复时间告诉 Owner。
  3. Claude Code 工人停在额度对话框或最后一行用量上限报错、且角色表后面没有非 Claude 候补时，接力在 `wait_for_conclusion` 原地等待，不写 `pool.py exhausted` 用完记录（因为本机所有 Claude 会话共用登录且提示里的恢复时间常晚于实际恢复，写用完记录会白挡几天；新派出的 Claude 工人若仍遇上限也会同样由看板唤醒、由接力等待）。只在以下两种兜底情况退出叫醒领队，处理完照常 `roles.py relay-restart --prefix <prefix> --issue <n>`：
     - `quota-wait stuck`：同一 Herdr 里别的 Claude 会话在等待开始后进入 `working` 并连续干满 20 分钟，而这个工人还停着（看板没叫成）——先看看板那一行是不是「自动唤醒未发出」，再手工叫它接着做或重派。
     - `quota-wait expired`：等待超过 6 小时（或过了屏幕上恢复时间 1 小时）还没恢复——看用量面板，决定继续等、切号还是换模型。
- **`worker-error`:** Read the error line reported in the wake message. Relay
  already handles in-flight quota exhaustion and 503 capacity errors by
  switching workers automatically; a wake signal indicates that redispatch
  failed (or was rejected by `roles.py dispatch`) or that an unrecoverable
  worker error occurred. If the reported line is quota or rate-limit text, all
  fallbacks were exhausted; record the refresh time with `pool.py exhausted` and
  notify the Owner. If a model or provider is unavailable or other error
  occurred, diagnose following "Other reasons". 叫醒文字带 `pin=`，或 `relay-<N>.json` 的 `pins` 里有该角色时，有 pin 时不换 agent，把整行告诉 Owner。
- **`loop`:** Relay already sent `esc` and a prompt, and then replaced the looping worker once (`replaced:<old>-><new>` in `tried=`). This wake means the replacement loops too. 读 pane；用 `herdr tab close <tab>` 关掉旧 tab，再用
  `roles.py dispatch <role> --new-tab --prefix <prefix> --issue <n> --cwd
  <worktree> --skip <agent> --prompt "<角色简报，含 RESUME=yes>"` 在新 tab 重派，
  最后运行 `roles.py relay-restart --prefix <prefix> --issue <n>`。
  手动重派有 pin 的单（叫醒文字带 `pin=`，或 `relay-<N>.json` 的 `pins` 里有该角色）时，带上那些 `pins`，不加 `--skip` 被 pin 的 agent；`relay-<N>.json` 里的 `picks`（与 `pins` 并列）也照样带上 `--pick`。
- **`no-conclusion`:** A worker stopped without a usable conclusion: its pane is
  idle or done, but `#<n>` has no `DONE <sha>` or `BLOCKED <reason>` first line
  (or only a `DONE` with no sha, or an unexpanded `$(git rev-parse HEAD)`).
  Relay already did everything automatic, once each per role per issue: it sent
  the fixed nudge while the worker was alive (none if it was gone), then replaced
  the worker (new tab, `RESUME=yes`, the original agent skipped unless pinned). The wake text carries `what=` (the worker's last
  screen line), `tried=` (for example `prompt@<HH:MM>Z,replaced:<old>-><new>@<HH:MM>Z`),
  and `need=`. Read the pane and `what=`. Answer the worker's question, or re-dispatch
  it with a different model, or change the issue; then run
  `roles.py relay-restart --prefix <prefix> --issue <n>`. Do not send the same
  nudge again by hand. The reviewer follows the same order: one re-prompt, one
  replacement, then this wake.
  A `DONE` line without a real sha is not a conclusion; the nudge already told the
  worker to post `DONE <sha>`.
  A Claude Code or agy worker still running its own background commands is waited on
  for 90 minutes before this wake; `tried=background-wait:<minutes>m@<HH:MM>Z` means
  that wait ran out.
- **`api-error`:** A Claude Code worker stopped on a temporary API error (the
  connection dropped mid-response, or a Cloudflare 403). Relay retried it three
  times on its own, two, ten and thirty minutes apart, each time with the fixed
  "temporary API error, continue" prompt; `tried=` shows the three `api-retry@`
  entries, and `what=` is the error line. The error did not clear, so relay did
  not nudge the worker for a conclusion or replace it. Check this machine's
  network and the Claude sign-in (`claude auth status`). Once it is back, run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
- **`no-pr`:** The worker posted `DONE` but `issue-<n>` has no pull request.
  Relay waited while the worker was `working`, then nudged it once to open the
  pull request against the target and post `DONE <head>`, and waited about ten
  minutes in all. The wake text carries `what=`, which says whether the remote
  branch `issue-<n>` exists, and `tried=`, which is `prompt@<HH:MM>Z` or
  `工人已不在` when the worker was already gone (no nudge sent). Read the pane
  and `what=`. If the branch exists, the worker can open the pull request
  itself; if it does not, the work was never pushed. Answer the worker, or
  re-dispatch it, then run `roles.py relay-restart --prefix <prefix> --issue <n>`.
- **`timeout`:** Relay waits on a working worker by itself. A worker that stopped
  (not `working`) without a conclusion is healed first, as `no-conclusion`. Relay
  wakes with `timeout` only when the worker is still `working` six hours after
  the wait began. Do not restart the relay just because two hours have passed.
- **`no-start`:** Relay already retried the dispatch 12 times, five minutes
  apart, when `roles.py dispatch` reported `failed: no available agent`
  (or `busy`), so the condition has lasted about an hour. Read the reason in
  the wake text. For a pool failure, follow the `reason=` category using the
  account-pool `SKILL.md`; it is not quota exhaustion. For
  `failed: settings-warning <detail>`, a Claude Code settings file has an
  invalid entry, and every newly started Claude worker on this machine is
  blocked by the same dialog. Tell the Owner in one line which file and rule
  `<detail>` names, ask the Owner to fix it, and do not restart the relay until
  the fix is in. For `failed: agent_not_ready <dialog text>`, a startup dialog
  the relay cannot answer blocked the worker; the text names it. `roles.py`
  answers the folder-trust and add-directory dialogs by itself, so a remaining
  dialog needs a person. Relay closed the tab it just opened for that worker
  (its log says `closed unstarted tab <tab> after <code>`), so the worker name
  is free again. For any other reason, repair the reported environment, then
  run `roles.py relay-restart --prefix <prefix> --issue <n>`.
- **`busy`:** Temporary concurrency lock contention. Relay already retried 12
  times, five minutes apart, before waking. Run `roles.py relay-restart
  --prefix <prefix> --issue <n>` shortly after. When detail starts with
  `capacity guard line:`, it is an anomaly, not contention: run `roles.py
  capacity` first to find the project dispatching abnormally, stop its dispatching
  or tell the Owner, and run `roles.py relay-restart` after it is resolved.
- **`relay-running`:** Another relay owns this issue. Do not restart it;
  continue waiting on that relay's pane.
- **`sha-mismatch`:** Read `woken_from` in `relay-<n>.json`; do not edit that
  file. When it is `reviewed`, `merging`, `waiting_main_red`, or `waiting_fix`, the pull
  request head moved after a REVIEW PASS, for example because a fixer or
  merge-main the lead dispatched pushed a new head. Relay has already handled
  the usual case itself (#816): when the new head contains the reviewed head,
  as a merge of the target branch does, relay drops the old PASS and reviews
  the new head, up to 2 times per issue. Do nothing then; wait for
  `REVIEW PASS <new head>`. This wake comes only when the wake text says
  `不包含` (the new head does not contain the reviewed commit, usually a
  force-push), `无法判断` (git cannot tell, usually because the reviewed commit
  is missing locally), or `已自动重审 2 次` (the limit is used up). Then find
  out who pushed the head and whether to accept it. To accept it, run only
  `roles.py relay-restart --prefix <prefix> --issue <n>`; relay drops the old
  review conclusion and reviews the new head. Known limit: when the new head
  has no `DONE <new head>` and the pull request has an earlier REVIEW FAIL,
  relay still wakes `sha-mismatch` after its self-heal, and the wake text says
  why; find out who pushed before restarting again. Any other `sha-mismatch`
  is a worker DONE that does not name the pull request head: relay already
  nudged the worker once to repost DONE for the current head and waited
  (`tried=prompt@<HH:MM>Z`). Read `what` to decide: answer the worker, have it
  repost DONE for the current head, or change the issue. Restarting does not
  accept it.
- **`awaiting-approval`:** The pull request is still a draft, so it was not
  merged. This is not a failure; do not tell the Owner the merge failed. It
  waits for the Owner to approve it. After the Owner approves and the pull
  request is no longer a draft, run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
- **`conflict`**, **`difference-outside-memory`**, **`mergeable-unknown`:**
  Handle following the merge conflict and branch rules in `DELIVERY.md`.
- **`update-branch-limit`:** Relay brings the pull request up to the target
  branch before the review and once more before the merge (GitHub's
  update-branch), and one issue is allowed 3 of these by default; normally it
  uses at most 2. The wake text is `PR #<n> <count>`: the limit was reached and
  relay did not call update-branch again. Read `branch_updates` in
  `relay-<n>.json` (do not edit it; each entry has `from`, `to`, `at`,
  `stage`) to see how often and when the target moved, and check whether
  something keeps pushing to the target or to the branch. Do not raise the
  limit by hand. Fix the cause, or merge the target branch in by hand, then run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
  Before each update-branch call the relay takes one of the project's 2 update
  slots (`update-slots.json` in the coordination directory, fixed at 2, no
  option): at most 2 pull requests are "just updated, checks without a result"
  at once. A relay waiting for a slot writes `等更新名额（前面还有 N 张）` in
  `relay-<n>.log` and does not wake you; waiting is normal. A slot is freed when
  the held pull request's checks have a result (green, red or cancelled), when
  its relay exits or wakes, when its relay process is gone, or after 2 hours.
- **`merge-failed`:** `gh pr merge` failed, and for about 5 minutes GitHub kept
  reporting the pull request as not merged. The relay checked the pull request
  state before it woke you, so the pull request did not merge. The text after
  `PR #<n>` is the first line of the merge error, with review tokens redacted.
  Handle it following the merge rules in `DELIVERY.md`. When a merge error
  turned out to be a merge that had already happened, the relay does not wake;
  it logs `merge-error-but-merged` in `<coord-dir>/relay-<n>.log` instead.
- **`pool.py` output with `owner:`:** Immediately report the notice to the Owner.
- **`contract-error`:** Relay refused to write a record that breaks the board
  contract (`contract/docs/contract/lead-board.md`), so the previous
  `relay-<n>.json` stays. Read the `contract-error` lines in
  `<coord-dir>/relay-<n>.log`. This is a defect in relay code: open a fix issue
  that records the field and the value, then, once it is fixed, run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
- **`error`:** Relay stopped on an internal failure. The wake text is
  `error <category> <function>: <detail>`; `<function>` is the relay.py function
  that failed, and `tried=` says what relay already retried. Categories:
  `worktree` (git worktree add, checkout, or the review worktree HEAD; relay
  fetched the issue branch and retried once when git said `invalid reference`,
  `tried=fetch-retry`); `tab` (herdr tab create failed or returned no pane；报错里有 `already exists`：这一处已有同名的标签页，多半是退掉的工人留下的空标签页，确认上面没有在跑的东西以后关掉它，再 `relay-restart`；`load_guard_env`: `dispatch.json` is unreadable, its `privacy` value is unknown, or the shim directory is missing);
  `checks` (the PR checks rollup stayed unreadable after a 60-second reread,
  `tried=reread`；或者 `dispatch.json` 的 `required_checks`／`skippable_checks` 读不了、类型不对：先改文件，再 `relay-restart`); `post-merge` (post-merge worktree or lock); `state` (a step
  lacked state it needs, a worker returned an unexpected result, or the step is
  unknown); `internal` (an exception reached `main`). Read `<function>` in
  relay.py, fix the cause, then run `roles.py relay-restart --prefix <prefix> --issue <n>`.
  This is the relay's own wake; the `error: <subcommand> <first line>` line in
  section 1 comes from `wake.py`.
- **`checks-pending`:** The PR's configured checks were still pending after the
  relay's wait limit (four hours by default, `--main-red-max-wait`). When
  required checks are missing from the rollup, the wake text includes
  `missing=<names>`: 先核对 `dispatch.json` 的 `required_checks` 和 PR 上实际的检查名。
  When a check the relay saw earlier on this PR is gone from an otherwise
  passing rollup, the wake text includes `seen-missing=<names>` instead: this
  one fires 15 minutes (`--missing-checks-wait`) after that state began, not at
  the four-hour limit. 用 `gh pr checks <pr>` 和 PR head 上的工作流核对这些检查是不是
  已经不会再跑（CI 配置改了、改名了、base 换了）。确定不会再跑的，用
  `roles.py relay-restart --prefix <prefix> --issue <n> --forget-check <name>`
  （每个名字一个 `--forget-check`）放行；只是还在排队、还没建出来的（依赖
  `needs:` 的后续 job、排队很久的自托管 runner），等它出现后直接
  `relay-restart`，不带 `--forget-check`、不推空提交。确认卡死的，才让 worker 推一个
  空提交重新触发 CI，然后运行 `roles.py relay-restart --prefix <prefix> --issue <n>`。
- **`github-rate-limit`:** GitHub's rate limit stayed exhausted past the relay's
  wait limit. Relay waits for the reset time by itself, so this wake means the
  wait ran too long. Find out what is spending the quota (a loop of `gh` calls,
  or another session) before restarting. Then run
  `roles.py relay-restart --prefix <prefix> --issue <n>`.
- If you merge by hand and then need to change a relay record, write
  `stage_times.merged_at` with a time zone (for example `2026-11-12T10:00:00Z`)
  in the same edit that sets `step` to `merged`.
- **Other reasons:** Read the pane output to diagnose and determine the next
  action.

## 5. Weekly review report

Once a week, generate a review summary with
`<skill-dir>/scripts/stats.py report --compare` and send it to the Owner.
Record the report date in `stats-last-report` in the coordination directory.
If the report contains any `test-rule:` line, handle it as described in
`skills/lead/TEST-RULES.md`「怎么改这份规矩」, and close the cause with
`<skill-dir>/scripts/stats.py close-test-cause`.
Decisions regarding role distribution adjustments are made by the Owner.

## 6. Lead notes / 领队手记

`HANDOFF.md` holds only two lines: `正在想：` (what you are weighing now) and `下一步：` (the next step). Rewrite them when they change. The full picture (in-flight relays, plan from gate snapshot, main-branch state, owed Owner replies / 欠 Owner 的答复, open questions, unfinished requests, pending confirmations, recent decisions) comes from `python3 <skill-dir>/scripts/ledger.py`; do not copy it into `HANDOFF.md`.

After compaction or takeover, first run `python3 <skill-dir>/scripts/ledger.py` and decide what to dispatch from its `计划` section and a fresh `ticket-gate.py` run; never order tickets from memory or `HANDOFF.md`. Change dispatch order only by editing the ticket body's `## 依赖` / `## 先后理由` / `## 可并行`（压缩或接手后先跑 `ledger.py`，按其中「计划」一节和现跑的 `ticket-gate.py` 决定派什么；不凭记忆或 `HANDOFF.md` 排先后；改先后只改单子正文的 `## 依赖`／`## 先后理由`／`## 可并行`）。

The list of what the Owner asked for lives in `requests.json`; read it with `python3 <skill-dir>/scripts/requests.py list`, and do not copy it into `HANDOFF.md`.

What the Owner wants kept (a worker, a tab, a worktree or a path that must not be cleaned) goes into the project's `keep.json` with `python3 <skill-dir>/scripts/keep.py add <name-or-path> --said "<the Owner's words>"`, not into a note in `HANDOFF.md`. `keep.py list` shows it, and `audit.py` and `cleanup.py` never reclaim it (#859).

`questions.json` in the coordination directory is the only record of questions
waiting on the Owner, and it is written only through `questions.py`; questions it trims go to `questions-archive.jsonl`. Each entry
carries its 编号, 标题, 首次日期, 状态, and the Owner 的回答. When a question
recurs, reuse the same `id` and title so the script updates it in place instead
of adding a duplicate. When a question blocks progress, ask it directly in the
reply and point to `questions.json`; otherwise mention an open question when it
becomes relevant, without relisting the whole file.

## 7. Watchdog handling (watch.py)

After starting a lead session, run `<skill-dir>/scripts/watch.py --prefix <prefix> --coord-dir <coord-dir>` as a background task. When `watch.py` exits, it may print several lines. Handle each one, then restart `watch.py`: `wake: #<n> <reason> <detail>` (a relay woke the lead for issue `#<n>`; handle it per §4), `wake: main-red`, `wake: deploy-red` or `wake: <branch>-ci-red` (`wake: ui-a-ci-red ui-a 红 …` for a non-main target; a red marker is new or its `last_sha` moved; handle it per §4 for that reason), `merged: #<n> <sha>` (per §3; a `merged:` exit waits up to 90 seconds first, so one exit can carry several merges), and `stuck: <target> <reason>` lines (handle each by its reason below). A wake that the same round reports as case b is printed only as its `stuck:` line. `watch: replaced by <pid>` means a newer `watch.py` has taken this directory: start nothing. The watchdog scans relays and red markers every 45 seconds (`--quick-interval`), and workers every 300 seconds (`--interval`). Its state is in `watch.json` (`seen_wakes`, `seen_merged`, `seen_red`): the first scan of a `watch.json` without them records what is there and prints nothing, and every event is printed once. It refuses to start, with exit code 2, when its standard output is `/dev/null` or when the shell that started it has gone (a `&` launch).

- **Case a (`relay-<n> relay 已停，自动重启 <k> 次仍停`):** `watch.py` restarts a stopped relay by itself: once a relay is seen stopped in two rounds in a row and GitHub still shows its issue open, it runs `roles.py relay-restart --prefix <prefix> --issue <n>` from the main checkout. A relay whose issue GitHub shows closed is left alone. This line appears only when those automatic restarts have run out (two within 60 minutes) or one of them failed; the line quotes the last result and the last line of `relay-<n>.log`. Read that log line, fix the cause or change the ticket, then run `roles.py relay-restart --prefix <prefix> --issue <n>` from the main checkout. A running relay starts `caffeinate -i` for its own pid, so idle sleep does not stop it; closing the lid (合上盖子), sleeping by hand, or shutting down still does, and the watchdog restarts the relay after that the same way. A relay whose step is `woken` is never reported here; it goes to case b.
- **Case b (`<原因> 未处理：<详情>`, `可重启：最后一条是 DONE <sha>（= PR #<n> 头）`, `BLOCKED 未答：<首行>`, `REVIEW FAIL 未修：<首行>`; `叫醒 <N> 分钟没人处理` only when GitHub could not be read):** The relay's last wake has had no answer for ten minutes. The watchdog reports it unless something answers it: a worker of that issue is working in Herdr, the lead has commented on the issue after the wake (a comment whose first line is not `DONE`, `BLOCKED`, `REVIEW`, `CHECK` or `PLAN`), or the issue is held. Read the sentence and handle the wake per §4. `可重启` means the conclusion is in and the relay can be restarted with `roles.py relay-restart --prefix <prefix> --issue <n>` from the main checkout. `BLOCKED 未答` means a worker's question still waits for an answer; `REVIEW FAIL 未修` means the review failure has no fix yet. A last wake whose reason is `awaiting-approval` is not reported. That ticket is waiting for the Owner to approve a draft pull request; the watchdog will not remind the lead about it again. When the lead reports to the Owner, include that ticket.
- **Held relay (`挂起条件已满足（<原因>），可重启`):** A hold set with `roles.py relay-hold` released itself, because its `--until-merged` issues have all merged or its `--until` time has passed. The watchdog released it, so it is reported once. Restart the relay with `roles.py relay-restart --prefix <prefix> --issue <n>` from the main checkout.

To keep a stopped relay quiet on purpose, run `roles.py relay-hold --issue <n> --reason "<text>"` from the main checkout. Add `--until-merged <a,b>` or `--until <time with a timezone>` to let the watchdog release it when that happens; with only a reason it stays held until `roles.py relay-release --issue <n>`. A held relay is neither reported nor restarted by the watchdog, and `relay-restart` refuses it until it is released. Do not edit a relay's `resumed_at` to silence the report; use `relay-hold`.
- **Case c (`空闲 <N> 分钟，没有 relay 管` or `卡在确认框 <N> 分钟，没有 relay 管`):** Read the worker pane (`herdr pane read <pane_id>`), decide whether to prompt the worker to continue or replace the worker, and restart or cleanup as needed. A `卡在确认框` worker is waiting at a confirmation prompt; answer it or replace the worker. A one-off worker whose name matches no `relay-<n>.json` (a `--tag` research, plan, or sample worker) is reported only when it is `blocked`; idle or done is its normal finish and is not reported. An idle or done worker whose relay step is `woken` is not reported when the watchdog has no record of that worker, or when the worker's `last_changed_at` is not later than that relay's last `woken_at`: the wake already notified the lead. A worker whose screen changed after that wake and then stayed idle for 10 minutes is still reported once. A `blocked` worker is still reported.
- **Watch (`watch herdr 调不通，本轮没查工人`):** `herdr agent list` failed, so no worker was checked that round. Check that herdr is reachable; no worker action is needed until a later run reports one.
- **Case d (`stuck: full-gate:<sha> 后台全量失败`, `后台全量没跑起来`, `background-stall:<sha> 后台同步停住`, `timed-check:<sha> 后台定时检查失败`):** These come from the background skill sync (`~/.ng-skill-sync`), not from a relay. Each line names a commit on this repository's `origin/main` and is reported once per commit. Read the log path the line names, and reproduce the failing test on a clean `origin/main` checkout to confirm it fails there. If it does, open an ordinary fix issue with `go.py start`, without `--fixes-main-red`, and do not write `main-red`: no merge is blocked by it. If the line says the full gate did not start, or the sync stalled, run `python3 tools/sync_sources.py --status`, read the log it names, and handle the cause as the sync failure in `docs/skill-sync.md` says.
- **Case e (`stuck: machine-load 本机负载过高：…`):** The machine is overloaded: the 5-minute load average is above 40, or free memory is below 15%. The watchdog reports it once for the whole machine, from whichever lead's watch sees it first; the record is `load-alert.json` in the state directory (`LEAD_STATE_DIR`, default `~/.local/state/lead`). Tell the Owner the numbers in the line in plain words, and say whether the checks caused it: add up the estimated cores of the checks running now (the `cores=` figure on the second line of `checkq.py status`). If that sum is at least half the 5-minute load, the checks are the main cause. Then ask the Owner with `questions.py ask` whether local checks should go back to the queue, with a recommendation:
  - checks are the main cause: recommend restoring the queue. Put `check_budget` back to the value it had before its last change (`roles.py history` shows the change), with `roles.py top set check_budget '<JSON>'`, and record the decision in `decisions.md`;
  - checks are not the cause: recommend leaving the queue off, and name the largest non-check process from the line, to be cleaned up as AUDIT.md says.

  Set the value only after the Owner answers. A line is not repeated for the same overload, and a new overload is reported no sooner than an hour after the last one.
- **Case f (`stuck: unsure-pile:<digest> unsure-summary: <项目> 已关单 <N> 个（原因：…）`, #1584):** More than ten finished worktrees are judged unsure: their issue is closed, but the judgment will not remove them (for example `ignored-files` or `uncommitted`). Each run of `cleanup.py` writes `<coord-dir>/unsure-summary.json`; its `dirs` list names them and `by_reason` counts them. Group the names by reason and put the whole list to the Owner once with `questions.py ask`, with a recommendation for each group. Delete only what the Owner approves in that batch; do not ask about them one by one (AUDIT.md still governs each removal). A line is not repeated while the list of names is unchanged; a new name reports it again.

Screen text such as quota or 503 messages is not reported by `watch.py`. Relays handle those themselves. A stopped worker whose number matches a relay file
and has no living relay shows up under case c, and so does a blocked worker
with no relay; an idle or done one-off worker does not.

After handling the causes, restart `watch.py` in the background. This is the same
restart as the `watch: not running` line in §1: whichever comes first, restart
once and do not start a second copy. Run `watch.py` without `--once`: it stays
running in the background and exits on the lines above. Do not wrap
`--once` in a loop; the wake check then finds no `watch.py` running and reports it as not running.

When the Owner asks what is left running or asks for a cleanup check, follow AUDIT.md. reclaim: removal without asking is the allowed-without-asking exception already in SKILL.md.
