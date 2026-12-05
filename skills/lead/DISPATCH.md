# Dispatching Work

This document specifies how the lead dispatches tickets and coordinates workers.
The lead does not implement tickets itself; every ticket is dispatched to an
isolated worker tab and monitored by `<skill-dir>/scripts/relay.py`.

## 1. Fast lane and ticket gate

A small Skill repair uses the light or full path from `DELIVERY.md`. When the
project's coordination directory defines a fast lane for it, follow that
definition instead (项目协作目录另有规定的从其规定).

Before dispatching an ordinary ticket, run the ticket gate against the
repository:

`<skill-dir>/scripts/ticket-gate.py --repo <owner/name> --prefix <prefix>`

- **`startable:`** Dispatch all startable tickets at once with no count limit.
- **`merge:`** Both tickets are undispatched and share a writable file. This is
  a reminder only. For low- or normal-risk tickets sharing a code file, the
  later ticket is held by `wait:` instead; a shared Markdown file runs in
  parallel. For high-risk or unreadable-risk tickets, merge them before
  dispatch unless the issue records why they stay separate, then rerun the
  gate. A conflict still wakes the lead (`wake: conflict`). Ignored paths such
  as `memory/` and `.changeset/` do not produce this signal.
- **`order:`** The sequence of an overlap. For high-risk or unreadable-risk
  tickets, dispatch sequentially according to the specified order; the later
  ticket stays out of `startable:` until the earlier one finishes. For low- or
  normal-risk tickets it is a reminder, and the later ticket waits only when the
  overlap is a code file (see `wait:`).
- **`wait:`** A ticket held back for a reason that clears by itself.
  `wait: #n 等 #a 合入：<先后理由 or 未写理由>` means #n waits for dependency #a
  to close. `wait: #b 同车道 #a <路径>` means #b and #a both write that code file
  and neither body's `## 可并行` names the other; #b is dispatched only after #a
  is no longer in flight.
- **`missing:`** A ticket missing required sections or dependencies must be
  amended before dispatching, for example `missing: #n 负责`,
  `missing: #n 先后理由 #a`, `missing: #b 负责重复 #a`, or
  `missing: #n 隐私 <类别>` (§4.1 `privacy`).

A ticket is in flight when a worker tab with a running role letter (implement
`x`, test-writer `t`, fixer `f`, review `r`, merge-main `m`, relay `q`) names it
and its issue is open, or when `relay-<n>.json` exists for it and its issue is
open. A closed issue holds no lane. Plan-style labels (`p`, `n`, `s`, `e`) do
not count.

Every successful full run (without `--issue`, `--new`, `--wait-new`, `--reviewed`,
or `--inflight`) atomically writes `<coord-dir>/gate-last.json`:
`{"version": 1, "at": <UTC ISO>, "repo": "...", "running": [...], "startable": [...], "review_needed": [...], "wait": [{"issue": n, "reason": "..."}], "missing": [{"issue": n, "what": "..."}]}`.
The snapshot is a derivative (`gate-last.json` 是派生物) for tools like `ledger.py`
and the dashboard; dispatch decisions always run the gate fresh. When `gh` fails,
no snapshot is written and any existing snapshot remains untouched.

To check whether a single ticket can be dispatched before creating worktrees:

`<skill-dir>/scripts/ticket-gate.py --repo <owner/name> --prefix <prefix> --check <N>`

This executes a full gate run across all candidate issues (and writes the
snapshot `gate-last.json`), then prints only the lines relating to `#N`:
- Exit 0: `#N` is startable (prints `startable: #N`).
- Exit 3: `#N` cannot be dispatched, printing the specific blocking line:
  `wait: #N ...`, `missing: #N ...`, `review-needed: #N 做法复核`, not
  `ready-for-agent` (`not-ready: #N`), or already running (`running: #N`).
- Exit 2: `gh` command failed (inheriting standard `main()` error exit).

## 2. Worker naming and tabs

Every worker tab and worktree uses a deterministic name:

`<prefix>-<letter><issue>`

where `<letter>` is obtained from `<skill-dir>/scripts/roles.py letter <role>` (for example, `x` for
implement, `r` for review, `t` for test-writer).

Worker tabs are created automatically without stealing focus (`--no-focus`) by
`<skill-dir>/scripts/roles.py dispatch --new-tab` using the prefix and issue
number (or tag).

## 3. Worktree preparation

Worktrees live under `<Worktree root>/<prefix>-x<n>` (Worktree root is obtained
from Delivery Settings).

- **Implementer:** `git worktree add -b issue-<n> <path> origin/<target>`
- **Reviewer:** `git worktree add --detach <path> <PR head>`
- **Resumed work:** Continue using the existing worktree without recreating it.

## 4. Dispatching a worker

Always dispatch any worker using `<skill-dir>/scripts/roles.py dispatch`
(the one exception is a routine implement ticket started with `go.py start` in
section 4.1, which calls `roles.py dispatch` itself):

`<skill-dir>/scripts/roles.py dispatch <role> --new-tab --prefix <prefix> --cwd <worktree> --issue <N> --risk low|normal|high --prompt <text>`

To resume work in an existing pane without opening a new tab, use `--name <name> --pane <pane>`. Pass `--resume <session_id>` (Claude workers only; ignored for other kinds) when reopening a previously closed Claude worker tab from its recorded Herdr `agent_session.value`.

With `--relay` (the relay that merges the issue), the optional `--deploy-check-cmd "<command>"` sets the project's `Deploy confirmation` (see [DELIVERY.md](DELIVERY.md) Delivery Settings). It is kept in the relay's launch arguments, so `relay-restart` keeps it. Without it, nothing changes.

Account picking, environment preparation, worker launch, start confirmation,
and lock release are all handled internally by `<skill-dir>/scripts/roles.py dispatch`. Never assemble
custom launch commands or manage account locks manually.

- On `busy`: Wait and retry shortly after.
- On `exhausted`: `roles.py dispatch` uses the role's available string
  fallback from `roles.json`. If none is available, follow the dispatch-time
  exhaustion procedure in `WAKE.md`.
- 首选用满也会换：静态角色的首选（非 claude 类）在账本里有生效的用满记录时，
  `roles.py dispatch` 跳过它，选后备里第一个没用满的；agy 启动超时、屏幕停在
  额度框或 agy-swap 的「every account is limited」时，记下这个 agent 用满、停掉
  卡住的 agy，同名同窗格换下一个候选重起，都用满才报 `failed:`。claude 类首选
  照旧只看 5 小时用量；有 pin 的单不换被 pin 的 agent（#2387）。agy 类 agent
  （agy、agy-opus）是否用满改按 agy-swap 各号的读数判断（`agy-swap list --cached
  --json`，按要起的模型归 Gemini 或 Claude/GPT 池）：还有一个号 agy-swap 会用就不跳过，
  账本里它们的记录不参与；读不出 agy-swap 时照账本。`skipped` 那行写明依据
  （`agy-swap: …` 或 `ledger`）（#2426）。
- On pool error: `roles.py dispatch` launches an available fallback from
  `roles.json` and marks `pool=error` in `started:`; report the stderr line to
  the Owner. If output begins with `failed:`, stop dispatching, report the full
  line to the Owner, and do not treat it as quota exhaustion.
- If output has `notice: codex-hooks-need-review` (after `started:` or
  `failed:`), tell the Owner that Codex has hooks waiting for
  the Owner's trust; the lead and the worker never trust hooks for the Owner. A relay-dispatched worker's line is in the relay log.
- 启动时目录信任框（`Yes, I trust this folder`）：`roles.py dispatch` 只在工作
  目录是某个 git 仓库的主检出或已登记的工作树时才回答。遇到 Claude Code 的排
  法（`No, exit` 紧挨在 `Yes, I trust this folder` 上面）时，按光标记号处理：
  光标在 `No, exit` 上先按 ↓ 再回车，光标已在 `Yes, I trust this folder` 上
  只按回车；答了以后 Claude Code 会记住这个目录是信任的。看不出光标、工作目录
  不是主检出或工作树时，一个键都不按，按原样报 `failed:` 并把对话框原文带上；
  不要手工代答，先看对话框原文。其余排法（如 `Yes, I trust this folder` 在上
  的 `agy` 框）只按回车。
- 启动时 Claude Code 对传进去的 `--add-dir` 目录单独问一次信任（标题
  `Adding a new directory:`、目录、`Is this a directory you created or one you
  trust?`、选项 `No, exit` / `Yes, add it`）。`roles.py dispatch` 只在这个目录正是
  它自己传的 `--add-dir` 时才按一次 ↓ 再回车选 `Yes, add it`，然后等它变 idle；
  任何别的目录都不回答，按原样报 `failed:` 并把对话框文字带上。看到这种
  `failed:` 说明有人改了 `--add-dir`，不要手工代答。
- Owner 临时要求换模型或账号时，用 `roles.py dispatch` 的临时参数（见
  `roles.py dispatch --help`）；它只对领队亲自派的这一个工人生效。带临时参数时
  不做任何备选，`exhausted:` 或 `failed:` 只说明指定的那个不可用，把整行告诉
  Owner，不当作额度全部用光、不停止其他派工。
- 按单挑选（pick）：领队在一个角色的 `choices`（`roles.py show` 行里的 `| choices:`）里按单挑 agent 和强度。
  命令是 `roles.py dispatch <role> … --pick <role>=<agent>[:<强度>]`，可以重复；值必须和名单里某一项逐字相同，
  否则 `failed: pick …` 退出码 4，不开 tab。挑中的排在最前；用不了（被 `--skip`、用量、同模型）就按原来的候选走，
  `started:` 不带 `pick=yes`。pin 优先，同一角色两者都有时只用 pin。review 挑选时必须带 `--avoid-model`。
- 按单指定（pin）：只在 Owner 明确定下「某项目某类单用某 agent」时用。
  命令是 `roles.py dispatch <role> … --pin <role>=<agent>[:<强度>]`，可以重复；
  `go.py start --pin <role>=<agent>[:<强度>]` 原样传给 `roles.py dispatch`。
  同一模型的不同强度不必另建 agent：`--pin implement=opus:xhigh` 就是 opus 开 xhigh。
  agent 必须是全机表里的名字。implement 的 pin 也管 fixer；test-writer、
  merge-main 要单独写；review 不能 pin。relay 会把 pin 带到它派的每个工人，
  relay-restart 也带回。指定的 agent 用不了就报 `exhausted:` 或 `failed:`，
  不换备选。pin 到 agy 时经账号池在强档里按号挑号和模型，只用 agy，不换别的 agent；
  池子全满时报 `exhausted:` 退出码 1，叫醒领队。高风险单的评审会避开
  被 pin 的模型；本机表的高风险评审没有别的候选时，relay 会报
  `no-start … no candidate differs`，这时把整行告诉 Owner，不要自己改 pin。
  手动重派有 pin 的单时，也要带同样的 `--pin`（从 `relay-<N>.json` 的 `pins`
  读），不要 `--skip` 被 pin 的 agent。
- 本机角色表只经 `roles.py` 命令改，不手改 JSON。写入命令均自动拿文件锁，并可选带 `--expect-sha256 <hex|none>`（不符时退出 3 且不写入）。
- Owner 要换某角色的模型时（对所有项目和工人生效），用 `roles.py set
  <role> <agent> [--risk <档>] [--fallback <agent,agent>] [--effort <强度>]`
  （`--effort none` 删掉强度；claude 是 low..max，codex 是 minimal..max）；
  `roles.py reset <role>` 回到
  仓库默认，`roles.py reset --all` 清空本机覆盖。一次改多处用 `roles.py apply --expect-sha256 <hex|none> --changes '<JSON>'`（数组 1–40 项，每项 `{"role": R, "reset": true}` 或 `{"role": R, "risk"?, "agent"?, "model"?, "effort"?, "fallback"?: [...]}`），整批要么全写、要么不写，只记一条改动记录。加减 agent 用 `roles.py agent add <名> --kind <kind> --family <family> [--launcher agy-swap-run|none] -- <参数…>`（只设或删 launcher 时可只传 `--launcher`）与 `roles.py agent remove <名>`；改顶层设置用 `roles.py top set <键> <值>`（值写 `null` 回到默认）。每次改表自动留底：`roles.py
  history` 看记录，`roles.py restore <时间戳>` 退回到那次改动之前。`roles.py mode save-claude`
  把各角色备选里的 Claude Code 项换成仓库指定的替代，`roles.py mode default`
  退出；命名预设放在本机覆盖文件的 `modes` 中，当前模式记为 `mode`。
- 每次切换后运行 `roles.py show` 确认首选、备选、模型和来源，并记入
  `decisions.md`（`roles.py show --json` 输出合成后真实生效的整张表供看板读，字段以 `show --json` 为准）。

### 4.1 Routine implement tickets: `go.py`

For a routine implement ticket (high-risk issues start at `test-writer`; low- and
normal-risk issues start straight at the implementer, DELIVERY.md section 3),
start it and wait
for it with `go.py` instead of typing the full `roles.py dispatch` command:

`<skill-dir>/scripts/go.py start --prefix <prefix> --issue <N> [--skip-gate "<理由>"] [--request <R>] [--no-tests-first "<理由>"] [--fixes-main-red] [--pin <role>=<agent>] [--pick <role>=<agent>] [--coord-dir <dir>]`

Run it from the main checkout. Before it creates anything, it reads
`<coord-dir>/dispatch.json` (default: the coordination directory the other lead
scripts use) and stops with `missing: dispatch.json <key>` if a key is absent.
The file must contain these four keys:

- `repo`: the GitHub repository, for example `owner/repo`.
- `target`: the branch the pull request targets, for example `main`.
- `worktree_root`: the worktree root from Delivery Settings.
- `fast_check_cmd`: the Post-merge check string, or `null` when the project
  defines none. The key itself must be present. The relay runs it with
  `LEAD_MERGED_SHA` set to this PR's squash commit on the target, when GitHub
  reports that commit (`gh pr view --json mergeCommit`) and it is an ancestor of
  the target; otherwise the variable is unset, so a command written as
  `${LEAD_MERGED_SHA}~1` falls back to the core check (both layers). The relay
  log says which case happened (`LEAD_MERGED_SHA 导出为` or `LEAD_MERGED_SHA 未导出`).
  A `main-red` marker also leaves it unset.

Optional keys may follow:
- `required_checks`: list of non-empty strings (e.g. `["test", "drive", "drive 1/4", "drive 2/4", "drive 3/4", "drive 4/4"]`). When configured, `relay.py wait_for_checks` blocks on empty rollups, waits for every required check to appear and pass, and wakes with `checks-pending` (carrying `missing=<names>`) on timeout. 合入后它也决定接力等 main 上哪些检查（真红写 `main-ci-red` 并叫醒一次，不挡合并）。
- `skippable_checks`: list of non-empty strings (e.g. `["drive"]`), default `[]`. Defines checks allowed to have conclusion `SKIPPED` without failing. A required check that is `SKIPPED` and not in `skippable_checks` fails immediately with `checks-failed` (`skipped <name>`) without retrying. Names in `skippable_checks` not in `required_checks` are also allowed to be skipped. If either key is present with an invalid type or unreadable file, relay wakes `error checks wait_for_checks: dispatch.json <key> invalid (<原因>)`.
- `deploy_check_cmd`: the Deploy confirmation string, or `null`. An absent key
  means `null`, so existing files need no change. A non-empty string is passed
  to `roles.py dispatch` as `--deploy-check-cmd`; `null`, absence, and `""`
  pass nothing. Any other type stops with
  `missing: dispatch.json deploy_check_cmd（须为字符串或 null）`.
- `privacy`: `off` (default, also when the key is absent) or `required`. Any other
  value stops with `missing: dispatch.json privacy（须为 off 或 required）`. With
  `required`, every worker tab, relay tab and successor-lead tab opens with
  `LEAD_PRIVACY=required` and `PATH=<skill-dir>/scripts/shim:<原 PATH>`, and the
  relay's own commands run with the same environment, so `gh` and `git push` go
  through the shim. If `<skill-dir>/scripts/shim` does not exist, or lacks an
  executable `gh` or `git` file, dispatch, relay and successor all refuse. An
  open tab keeps the environment it started with:
  after changing this key, restart running relays with `roles.py relay-restart`
  and reopen running workers. `ticket-gate.py` also scans the title and body of
  every open `ready-for-agent` ticket with `privacy_scan.py text`: each class found
  prints `missing: #n 隐私 <类别>` (never the value) and keeps the ticket out of
  `startable:`. A scan without a verdict (exit 2, for example no name list on this
  machine) stops the gate with `error: 隐私扫描没有结果，不放行：…` and exit 2.
  This switch also governs `--new` and `--wait-new` (masking the title as `***`
  with `隐私=<类别>` or `隐私=没有结论` and omitting the issue from
  `gate-seen.json`); when a scan there has no verdict, the remaining issues are
  still processed normally before exiting with 2.
- `privacy_since`: ISO time, read only when `privacy` is `required`; a time without
  an offset is UTC. Tickets created before it are not scanned; tickets created at
  or after it are. It is for a repository whose old open tickets still quote the
  Owner. A new repository leaves the key out, and every ticket is scanned. A value
  that is not an ISO time prints `missing: dispatch.json privacy_since（须为 ISO 时间）`,
  and the gate and `start` stop.
- `checkq`: boolean, default `false`. Set to `true` only when the project's heavy
  checks have all been queued (只有项目的重检查都已进队时才写 `true`). When `true`,
  relay marks any `CHECK` line that has no machine-wide queue record as untrusted
  (`没有全机排队记录`), prompting the reviewer to rerun checks itself.

`start` reads the `风险：` line of the issue (`低`, `普通`, `高` map to `low`,
`normal`, `high`); it prints `missing: #<N> 风险` when the line is absent or
unreadable. Before checking the worktree or creating anything, `start` runs
`ticket-gate.py --check <N> --coord-dir <dir> --prefix <prefix>`. When the gate
exits non-zero, it forwards the gate lines verbatim, prints
`refused: #<N> 未过闸（要强派加 --skip-gate "<理由>"）`, and exits 3 without
creating a worktree or branch and without dispatching.

`--skip-gate "<理由>"` (with a non-empty reason) bypasses the gate refusal. When
dispatch returns 0, it appends `- <本地时间> #<N> 跳过闸派出：<理由>；闸：<闸的第一行>`
to `<coord-dir>/decisions.md` and prints `gate-skipped: #<N>`. If dispatch fails,
`decisions.md` is not written. `--fixes-main-red` is treated as `--skip-gate "修主干红"`.

`start` prints `exists:` and stops when `<worktree_root>/<prefix>-x<N>`
or the local branch `issue-<N>` already exists. Otherwise it fetches
`origin/<target>`, creates the worktree on branch `issue-<N>`, and calls
`roles.py dispatch implement` with `--relay`, `--gate-passed` (since `start`
already ran ticket-gate), forwarding `--skip-gate` when set, and the settings
above (plus `--deploy-check-cmd` when `deploy_check_cmd` is set). Roles skips
the gate check when `--gate-passed` is present and does not write `decisions.md`
again. The prompt
points the worker at `<skill-dir>/briefs/implement.md` and passes ISSUE, BRANCH,
WORKTREE, and TARGET. `roles.py dispatch` output and exit code pass through
unchanged, including the `queued:` line when the machine is full (section 5).
If dispatch fails, `start` keeps the worktree and prints `kept worktree:`. No
command here deletes a worktree, a branch, or a file.

`--request <R>` runs after a dispatch that returns 0. `start` calls
`requests.py update --id <R> --issue <N>` in the same directory and passes
`--coord-dir`. A non-zero `requests.py` prints
`request-not-linked: <R> #<N> <first line>` and leaves `start`'s exit code
unchanged. A failed dispatch does not link the request. When the update
output shows the request is still `unplanned`, `start` prints
`request-still-unplanned: <R>`. Change that state by hand, as REQUESTS.md
says. Without `--request`, when a successful dispatch starts an issue whose
first paragraph begins with `来源：R<编号>` or the old `来源：Owner` and no record
in `requests.json` already lists `#<N>` in `issues`, `start` prints
`request-unlinked: #<N> 来源是 Owner，没挂到交办事项；用 requests.py update --id <R> --issue <N> 挂上`
(for `来源：R<编号>` the line names that number in both places)
and leaves `start`'s exit code unchanged.

`--fixes-main-red` runs `fix-main-red` for this issue before creating the
worktree. A non-zero result stops `start`: no worktree and no dispatch.

`go.py fix-main-red --issue <N> [--coord-dir <dir>]` writes `"<N>"` into the
`main-red` marker's `fix_issue` when that field is empty, keeps every other
key, and prints `main-red: fix_issue=#<N>`. No marker prints
`missing: main-red` and exits 1. A marker that is not a valid JSON object
prints `failed: main-red unreadable`, exits 1, and stays unchanged. A `fix_issue`
that already names another issue prints `refused: main-red fix_issue=#<M>`,
exits 1, and stays unchanged. The same issue number prints the success line
and exits 0.

Wait for the routine ticket as a background task (never in a loop):

`<skill-dir>/scripts/go.py wait --issue <N> [<N> ...] [--coord-dir <dir>]`

`wait` polls each `relay-<N>.json` until its step is `merged` or `woken`, or
until the file disappears after it was seen (`gone`). A relay that never wrote
its file is `gone` at once when its issue is closed on GitHub, and otherwise
`gone` after `--no-relay-timeout` seconds (default 300) while the issue is open;
the line then carries the reason in parentheses. It prints one
`<N>=<state>` line per issue in argument order. When any listed relay reaches
`merged`, `wait` runs a full gate (`ticket-gate.py --coord-dir <dir>`) after the
relay lines and forwards its `startable:`, `review-needed:`, `wait:`, and
`missing:` lines; a gate failure prints `gate-error: <第一行>`. The exit code is
unchanged. It then prints the content of the `main-red` marker when that file exists,
then the content of the `deploy-red` marker when that file exists, and exits 0. A printed `deploy-red` is only a
hint: act on it as `deploy-failed` (WAKE.md) only when its `count` is 1 and its
`first_seen` is new; in every other case do not open another issue for it.

`--any` returns when any listed relay reaches that end, and also when any
listed research delivery arrives. It prints only the lines for relays and
research issues that have already arrived. Relay lines stay in `--issue`
order; research lines follow in `--research` order. When waiting again with
`--any`, pass only the relays and research issues that are still waiting.

`--research <N>` may be repeated. The command requires at least one of
`--issue` and `--research`. `--since` is required with `--research` and has
no default. Take the time the research worker was dispatched, and pass that
same value on every later wait. `wait` reads `repo` from `dispatch.json` and
runs `gh issue view <N> --repo <repo> --json comments`. If `repo` cannot be
read, it prints `missing: dispatch.json repo` and exits non-zero. A comment
created after `--since` whose first line starts with `RESEARCH DONE` or
`BLOCKED` is a delivery, printed as `research #<N>=<that first line>`. When
a `gh` read fails, that poll has no delivery and the next poll reads again.
Without `--any`, every listed relay and every research issue must arrive.
`main-red` is printed before the exit.

派出调研工人后，与在跑的 relay 一起用一条 `go.py wait --any --issue … --research <N>` 在后台等，不要手写循环。
That command takes `--since` set to the dispatch time above.

Other roles and special cases keep using `roles.py dispatch` as described
in sections 4 and 5.

### 全机上限（#808）

全机同时在干活的工人有上限，默认 72，写在 `roles.json` 的 `max_working_workers`。
计数的是 `herdr agent list` 里 `agent_status` 为 `working`、有名字、名字不以 `lead-`
开头的工人。本机要改，用 `roles.py top set max_working_workers <N|null>`；写 `null` 表示不设上限。

这是保险线，压负载靠「全机检查排队」；数值 = 2 × 最近 30 天里每 10 分钟一格的在干活工人数的最高值；会话预留 `check_budget.reserve_sessions_gb` = 保险线 × 每个会话约 0.41 GB，两个一起改；每月一次或新加项目时重算。推算脚本：

```python
python3 - <<'EOF'
import collections, datetime, glob, os, re
DAYS = 30
since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=DAYS)).strftime('%Y-%m-%dT%H:%M')[:15]
ts = re.compile(r'^\[(\d{4}-\d\d-\d\dT\d\d:\d)')
st = re.compile(r'"agent_status":"(\w+)".*?"name":"([^"]+)"')
b = collections.defaultdict(set)
logs = glob.glob(os.path.expanduser('~/project/*/.claude/coord/relay-*.log')) + glob.glob(os.path.expanduser('~/project/*/.scratch/coord/relay-*.log'))
for f in logs:
    for line in open(f, errors='replace'):
        if '"agent_status":"working"' not in line: continue
        m = ts.match(line)
        if not m or m.group(1) < since: continue
        b[m.group(1)].update(n for s, n in st.findall(line) if s == 'working' and not n.startswith('lead-'))
v = sorted(len(s) for s in b.values())
q = lambda p: v[min(len(v) - 1, int(round(p * (len(v) - 1))))]
print(f"buckets={len(v)} p50={q(.5)} p90={q(.9)} p99={q(.99)} max={v[-1]} guard_line={2 * v[-1]}")
EOF
```

- 超过上限时，`roles.py dispatch` 不起工人，输出
  `busy: capacity working=<占用>/<上限> rank=<名次>/<排队数> project=<项目> waited=<分钟>m load=<负载>`，
  退出码 3。占用数包括已放行、还没显示为 `working` 的工人。领队直接派工遇到这一行
  按上面的 `busy` 处理，稍后重试。relay 遇到这一行不消耗那 12 次重试：第一次碰到就以
  `busy` 叫醒，详情以 `capacity guard line:` 开头（见 WAKE.md）。
- 排队按项目轮转：排队工人所在项目里当前在干活的工人少的先放，同一项目内先到先得。
  一个项目一次派很多单时，别的项目不会一直排在后面。
- 豁免角色 `plan`、`plan-review`、`research`、`prod-evidence` 从不排队，但它们在跑时算进总数。
- 只有高风险单先写红测试，其 `--relay` 起 `--start test-writer`，不查上限，
  实现者由 relay 在测试就位后派出；高风险单拒绝 `--no-tests-first`，不带
  `--new-tab` 的 `--name`/`--pane` 形式直接拒绝，提示改用 `--new-tab`。
  低、普通风险的 `--relay` 直接起实现者并查上限（带 `--no-tests-first` 也照此走，
  仅打一行 `note:`，不再写 `decisions.md`）：用 `--new-tab` 的，第一个实现者也排队，
  超限时 `roles.py dispatch` 不开标签、不起工人，输出 `queued: capacity …`（即上面那行去掉
  `busy: `），退出码 0，并起 relay（见第 5 节「全机已满」）。relay 等到有空位后再开
  `<prefix>-x<N>` 标签派出实现者。低、普通风险用 `--name`/`--pane` 形式的 `--relay`
  超限时只计数不排队：照常起实现者和 relay，退出码 0，stderr 有
  `capacity: over limit, --relay with --name/--pane counted, not queued`。
- 读不到 herdr，或排队记录读写出错，一律放行，stderr 有 `capacity: unknown (...)`。
- `roles.py capacity` 只读：第一行是上限和来源（`default` 或 `local`），第二行是
  `working=<在干活数> admitted=<已放行数> waiting=<排队数>`，之后每行一个排队的工人，
  按放行顺序。排队记录在 `~/.local/state/lead/dispatch-queue.json`（设了 `LEAD_STATE_DIR`
  时用它的目录）。

### GitHub 额度（#891）

派工前会读一次 `gh api rate_limit` 的 `resources.graphql`（不计额度，每次现读，不缓存），
看 GitHub GraphQL 额度还能不能再放一个工人。预计的用量是：这个小时窗口里已用的量，按
窗口已过去的时间折算速度，乘以到重置还剩的时间；每个新工人按 `github_quota_per_worker_hour`
（默认 150 点／人·时）计。剩余额度减去预计用量，再除以每人用量，就是还能放几个；已放行、
还没显示为 `working` 的工人也要从中扣掉。额度不够时，`roles.py dispatch` 不起工人，输出
`busy: github-quota remaining=<n> need=<m> resets=<UTC 时间> rank=<名次>/<排队数> project=<项目> waited=<分钟>m`，
退出码 3。

- 领队直接派工遇到这一行，稍后重试，和遇到 `busy: capacity` 一样。
- 额度和容量一起判断，排队按同一个顺序放行，一批派工不会一起过额度。额度只够两个人时，
  第三个等到额度恢复。
- relay 遇到这一行不消耗那 12 次重试，也不像容量那样直接叫醒：每 60 秒再试一次，等到
  重置时间（`resets=`）加 5 分钟为止，最长 65 分钟；超过才以 `github-rate-limit` 叫醒（见 WAKE.md）。
- 读不到额度（`gh` 不在、超时、网络错、返回格式不对）一律放行，stderr 有
  `quota: unknown (...)`。上限为 `null` 时额度照样查；豁免角色不排队。
- 只计数的 `--relay --name/--pane` 形式额度不够时只在 stderr 记一行 `quota: over budget (...)`，不拦。
- `roles.py capacity` 的第二行后多一行 `github: remaining=<n>/<上限> resets=<时间> need=<m>`，
  读不到时是 `github: unknown (...)`。
- 每人每小时的用量用 `roles.py top set github_quota_per_worker_hour <N>`（正数）设置，
  不写就用默认 150；写错的值忽略并打 warning。

### 关掉用量闸门（#1834）

- 换账号后读数和用完记录还是旧的，派工会被挡到重置。用 `roles.py top set claude_usage_threshold '"off"'`
  （JSON 字符串 `"off"`）关掉：Claude 工人不论 5 小时读数多少、也不论 account-pool 账本里有没有
  `claude-code` 的用完记录，都照常派，指定模型的 `--pin` 也一样；`roles.py show` 显示 `off`。
- `null` 仍是恢复默认（70），不是关。阈值不是 `off` 时行为照旧。

### 全机检查排队（#884）

本机的机器分工见项目协作目录的 `machines.md`。

重检查用 `python3 <skill-dir>/scripts/checkq.py run [--project P] [--priority work|merge] [--mem-gb X] [--cores Y] [--timeout-min M] -- <命令…>` 跑（也可经 `tools/checkq.sh` 自动查找检出或 `~/.claude/skills`、`~/.codex/skills`、`~/.agents/skills` 中的 `lead/scripts/checkq.py`）。
命令的退出码就是 `checkq.py` 的退出码（找不到命令时为 127，超时停掉时为 124）。`--priority merge` 用于合入后检查，排在 `work` 前面。

- **哪些进队**：全套或成批的 vitest、jest、playwright、e2e；`validate_all.py`；
  `pnpm check`、`pnpm build`；`./tools/check.sh`；合入后检查整条命令；
  技能投递检查。判断标准：跑一次占多个核，或占超过 1 GB 内存、持续超过 1 分钟。
  **不进队**：单个测试文件和改动相关的少量测试、`lint`、`format:check`、`git`、`gh`、单独的 `pnpm install`、
  等部署、思考本身。
- **预算**：内存 = 物理内存 − `reserve_system_gb` − `reserve_sessions_gb` − 物理内存 × `reserve_cache_pct`%；
  核 = 核数 − `reserve_cores`。这些键写在 `roles.json` 的 `check_budget` 里；本机的 `roles.local.json`
  只写要改的键，写 `null` 表示不排队。默认值：系统 44 GB，会话 30 GB，缓存 10%，核 5，可在本机设置里改。
  `unseen_mem_gb`、`unseen_cores` 是没见过的命令的占用，默认 8 GB、2 核。
- **优先级**：检查进程比启动它的领队低 10 个 nice 值运行，上限 19（`CHECK_NICE_STEP`、`CHECK_NICE_MAX`，#1047）；领队自己的进程不变。排队放行、`null` 不排队、出错放行三条路都一样。负载过高时由看守提醒，见 WAKE.md §7 case e。
- **运行时限**：默认 `45` 分钟，从拿到名额、命令开始跑时算起（排队等待不算）。可用 `--timeout-min N` 或环境变量 `CHECKQ_TIMEOUT_MIN` 修改（单位为分钟，支持小数；`0` 表示不限时，只给确实要跑整套的检查用）。检查命令在独立进程组（`start_new_session=True`）中运行，发给 `checkq.py` 的 `SIGINT`、`SIGTERM`、`SIGHUP` 会转发给整组；超时先向该组发 `SIGTERM`，10 秒后仍在的发 `SIGKILL`，`checkq.py` 返回 `124`，stderr 输出 `checkq: 运行超过 N 分钟，已停止（名额已让出）`，运行记录记 `timed_out: true` 并立即让出名额。**已知限制**：经 `tools/pw-linux.sh` 跑的 `docker run --rm … sh -c …`（容器内 PID 1 是 `sh`、未加 `--init`）超时后只停宿主侧的 `docker` 进程，容器本身可能残留；给 `pw-linux` 加 `--init` 另单处理。
- **占用估计**：`--mem-gb`、`--cores` 优先；否则取同一命令最近 20 次记录里的内存峰值最大值和核数平均值。「同一命令」按规整后的 key 认（去掉命令文本里的 `cwd/` 前缀、python 解释器统一成 `python3`），老记录读时现算。都没有就用 `unseen_*`。
- **放行**：只看已放行检查的计入占用之和，不看此刻的空闲内存。没有检查在跑时总放行。单个检查的核数最多按 4 计入（#1040，常量 `MAX_COUNTED_CORES`），估计再高也只占 4 核的预算；内存规则和总预算不变。
  等待按「`merge` 优先；work 等满 20 分钟的按先来先到排在前面；其余按所在项目在跑的 work 检查少的先，再先到先得；只放队首」排序；队首放不下时，后面的也不放。
  跑满 5 分钟的检查按实测峰值的 1.5 倍算占用（下限 0.5 GB、上限为预留值；系统真实内存超过 75% 时退回按预留算）；很小的检查（估计内存 ≤ 0.5 GB 且核数 ≤ 1）放得下就放、不必排到队首。`status` 的 `counted=` 是实测折算后计入已占用的内存之和；`low-use` 标出跑了至少 15 分钟且实测峰值不到预留 10% 的持有者。
- **嵌套不排队**：环境里有 `LEAD_CHECKQ_HELD`，或者祖先进程是一个在跑的检查，就直接执行，不排队、不记录。
- **出错放行**：读不到 `sysctl`、队列锁 10 秒拿不到、状态目录不可写，stderr 打 `checkq: unknown (...)`，直接执行，记录里 `queued: false`。
- **实测**：每 5 秒对进程树（含全部后代）的 RSS 求和取峰值。RSS 之和在机器压内存时偏小。CPU 按 rusage 算核数。
  放行时交换区用量超过 50% 的记录不拿来下调预算（`report` 的 `swap_max_pct` 与 memory-down 规则按此判断）。
- **记录**：`<状态目录>/checkq/runs.jsonl`，每次结束追加一行，含 `start`、`exit`、`timed_out`、`cmd_key`、`project`、`head`、
  `queued`、`est_*`、`mem_peak_gb`、`cores_mean`、`budget_*`、`admitted_*` 等字段。`find_receipt(head, exit)` 查最近 7 天的记录。
- **只读查看**（三条都只读：不写文件、不发信号、不杀进程）：
  - `checkq.py status`：第一行是预算和来源（`env`、`local` 或 `default`；`budget=null` 表示不排队）；第二行是已放行之和、
    持有者 RSS 之和和排队数；之后每个持有者一行（`for=<已跑>m/<时限>m`，不限时只写 `for=<已跑>m`），按开始时间排，再每个等待者一行，按放行顺序排。
  - `checkq.py status --scan`：另外列出没在队里的重进程（vitest、jest、playwright、pytest、`-m unittest`、`validate_all.py`、
    tsc、`next build`、`vite build`、`astro build`）。每棵子树只报最上面一个；工人名由进程的 cwd 对 `herdr agent list` 的 cwd 做最长前缀匹配得到，读不到写 `-`。
  - `checkq.py report [--hours H]`（默认 24 小时）：每个项目的等待、运行分位数和超时次数（`timed_out=<次数>`）、每个命令（至少 3 次）的估计与实测、
    按放行占比分成 `lt50`、`50-80`、`ge80` 三组的运行时间、非检查占用和交换区，最后是 `suggest:` 行（没有就是 `suggest: none`）。
- **校准**（只改预留和默认值，`report` 只给建议，从不改 `roles.local.json`）：每次只按一条 `suggest:` 改一处，
  用 `roles.py top set check_budget '<JSON>'` 写入，并记进 `decisions.md`。规则：
  - `memory-up`：非检查占用 p95 超过 `reserve_system_gb + reserve_sessions_gb`，`reserve_system_gb` 加上差值并向上取整；
  - `memory-down`：p95 比两项之和低 8 GB 以上，且交换区不超过 50%，`reserve_system_gb` 减去差值的一半并向下取整；
  - `swap`：交换区超过 80%，`reserve_system_gb` 加 8（与 `memory-up` 同时满足时只打数值大的那条）；
  - `cores`：至少 5 条 `lt50` 和 5 条 `ge80` 的命令，取两组 `run_p50` 比值 `ge80 ÷ lt50` 的中位数 r；r > 1.3 时，新核预算 = 当前核预算 ÷ r 向下取整，`reserve_cores` = 核数 − 新核预算；r < 1.1 且等待 p90 ≥ 600 秒时，`reserve_cores` 减 1（不低于 0）；
  - `unseen`：时间窗内估计来源为 `default` 的记录里，峰值超过 `unseen_mem_gb` 的不少于 3 条，`unseen_mem_gb` 改成其中最大的并向上取整。

## 5. Starting and waiting for relay

Start `relay.py` together with the implementer so the relay uses the worker's
actual agent, account, and model. Add `--relay`, the target, the worktree root,
and the optional post-merge check:

`<skill-dir>/scripts/roles.py dispatch implement --new-tab --prefix <prefix> --issue <N> --cwd <worktree> --risk low|normal|high --prompt <text> --relay --target <target> --worktree-root <worktree-root> --fast-check-cmd '<Delivery Settings 的 Post-merge check, with each single quote written as '\''>'`

The post-merge check contains double quotes and `$LEAD_MERGED_SHA`, so quote it
with single quotes here; the lead shell must not expand the variable.

Before creating any tab or starting a worker, `roles.py dispatch` with `--relay`
(for `implement` or `test-writer`) runs `ticket-gate.py --check <N>`. When the
gate exits non-zero, it forwards the gate lines verbatim, prints
`refused: #<N> 未过闸（要强派加 --skip-gate "<理由>"）`, and exits 3 without
creating a tab or starting a worker. `--skip-gate "<理由>"` (with a non-empty
reason) bypasses the gate refusal, appends
`- <本地时间> #<N> 跳过闸派出：<理由>；闸：<闸的第一行>` to `<coord-dir>/decisions.md`
upon dispatch returncode 0, and prints `gate-skipped: #<N>`. The `--gate-passed`
flag is reserved for `go.py start` when the gate has already been verified.

Run it from the main checkout. The command prints the worker's `started:` line,
then creates the `<prefix>-q<N>` relay tab and runs relay there. It prints its
last line as `relay: <pane>`. The launch arguments come from the worker's
`started:` line, so do not copy them by hand. `--fast-check-cmd` accepts shell
syntax such as `&&`, `|`, and `;` as one argument; relay runs it with
`/bin/sh -c`. Omit it when the project does not define the post-merge check.

High-risk tests-first dispatch needs a new worker tab (`--new-tab`); an existing
`--name`/`--pane` works for low or normal risk (and cannot be used at high risk).
Manual startup with `roles.py tab`
and `herdr pane run` remains available when needed; use the
`relay.py --start test-writer` form for a manual high-risk start and pass
`--impl-agent`, `--impl-account`, and `--impl-model` from `started:`. 有 pin 时 `--impl-*` 由 pin 解析，relay 启动参数带 `--pin`。 When a manual start with `roles.py tab` and `herdr pane run` is needed, the command template and the double-quote limit are in MANUAL-RELAY.md.

- **Risk level:** Pass the tier the issue names. When the issue writes
  「风险：低」, use `low`; 「风险：普通」 uses `normal`; 「风险：高」 uses
  `high`.
- **Machine full:** with `--relay` and `--new-tab` at low or normal risk, when the cap is reached (see 全机上限), the command opens no tab and starts no worker.
  It resolves the agent, account, and model the implementer would use, releases
  the account lock, prints `queued: capacity …`, and starts relay with
  `--start queued-implement` and those values as `--impl-*`. Exit code is 0 and
  the last line is `relay: <pane>`; no `started:` line is printed. Relay waits in
  the same capacity queue under the same worker name `<prefix>-x<N>`, keeping
  its first queued time, and opens the implementer's tab only when a slot is free.
  While it waits, `step` is `waiting_implementer` with no implementer pane, so
  the board shows 「在等实现的人交活」.
  `stage_times.first_implement_dispatched_at` is the moment the implementer
  actually starts, not the moment relay started. Do not start the implementer by
  hand; relay does it. The worktree `<worktree-root>/<prefix>-x<N>` must already
  exist, as `go.py start` makes it; a missing one wakes `error` with
  `worktree missing`.
- **Tests first (high risk only):** with `--relay` and `--risk high`, the
  command does not start the implementer, and the cap
  does not apply to it. It resolves the agent, account, and model the
  implementer would use, releases the account lock, prints `高风险：实现者由
  relay 在测试就位后派出`, and starts relay with `--start test-writer` and those values as
  `--impl-*`. `--no-tests-first "<理由>"` is refused at high risk, and is
  redundant at low or normal risk (accepted with a `note:` line, without writing
  `decisions.md`). 有 pin 时 `--impl-*` 由 pin 解析，relay 启动参数带 `--pin`。 Relay starts
  the implementer after the test-writer's failing tests are in place. No
  `started:` line is printed, and no implementer tab is created.
- **Idle worker tabs and Claude session resume:** Relay keeps `implement` and
  `fixer` tabs open throughout review. It closes finished `test-writer` tabs
  once the implementer has started, and closes finished `review` tabs after a
  verdict (retrying on later passes or after repair if `agent_status` is still
  `working` at verdict time), unless the worker belongs to the active role or
  its worktree has uncommitted changes or unpushed commits (merge commits on a
  detached HEAD do not count). Before closing a
  Claude worker tab, relay saves Herdr's `agent_session.value` in
  `workers.<role>.session_id`. When repair later hands test-only work back to a
  closed Claude `test-writer`, or when review enters round 2 on a closed round-1
  Claude reviewer, relay reopens the worker with `--resume <session_id>` (in the
  existing review worktree checked out at the new PR head, with a fresh
  `REVIEW_TOKEN` and `briefs/review.md`). From round 3 onward, and for `agy`,
  `codex`, or unrecorded workers, relay dispatches fresh without `--resume`.

Relay saves its launch arguments in `relay-<N>.json` on first start. Restart a
stopped relay after a wake or watchdog report with:

`<skill-dir>/scripts/roles.py relay-restart --prefix <prefix> --issue <N>`

Run it from the main checkout. It prints `relay-running` without changing any
tab when the relay process still owns the issue. Otherwise it closes the old
`<prefix>-q<N>` tab, opens a fresh tab, and resumes from saved state using the
same arguments; the watchdog does not print an old `wake:` or `merged:` line again, because `watch.json` has seen it (issue #1022).
It prints `relay: <pane>`. When restarting from a `blocked` wake that was waiting
on an issue worker, it also prompts that stopped worker once to re-read the
issue and the lead's ruling (pass `--no-prompt-worker` to skip prompting, or
check `worker-not-prompted: <name> <reason>` if prompting fails). A state file
written before launch arguments were recorded makes it print `failed: no launch args`
and exit non-zero.

Wait for the relay to complete or request lead intervention, as SKILL.md step 5 says.

Relays are watched only by the one background `watch.py` (SKILL.md step 5). Do not run `herdr pane wait-output` for a relay, and never poll the relay pane in a loop.
