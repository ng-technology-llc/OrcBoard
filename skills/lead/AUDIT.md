## 8. Resource audit

Run `<skill-dir>/scripts/audit.py` only when the Owner asks what is left running
or asks for a cleanup check; nothing runs it on a timer. Run it without
`--prefix`. `--prefix <prefix>` narrows Herdr worker results, and terminals
whose name prefix is registered, to that prefix. Terminals with no registered
prefix, processes, worktrees, and containers are still reported for the whole
machine. The script is read-only and prints `reclaim:`, `in-use:`, and
`unsure:` lines.

Under `Always ask the user before` in `SKILL.md`, for a `reclaim:` worktree,
container, or process, first confirm that the issue is finished, the work has
no uncommitted changes, and no process is using the resource. Then remove a
worktree with that project's `git worktree remove`, a container with
`docker rm`, or a process with `kill`. For a `reclaim:` terminal, run
`herdr pane process-info --pane <pane_id>` once more and run
`herdr pane close <pane_id>` only when the foreground is still only a shell;
that closes the pane, not the tab. Leave `in-use:` and `unsure:`
resources untouched. `reclaim:` resources may be removed without asking in any
project; do not remove `unsure:` resources without
the Owner's explicit consent (changed, unmerged, or unrecognized). An `unsure:`
terminal is left for the Owner.

A worktree with ignored files is judged reclaimable when all ignored entries are
rebuildable from source (`REBUILDABLE_IGNORED_NAMES`, generated files under
`project.inlang/`, or Playwright test outputs `e2e/results`, `playwright-report`,
`blob-report`) or identical to the main checkout (#968). Other ignored files
remain `unsure:` with `evidence=ignored-files`.

A project may also declare the ignored paths it regenerates itself in
`.lead-rebuildable` at the root of the **main checkout** (#1578). The file is
committed with the repository; the audit reads only the main checkout's copy,
never the one inside a worktree, so an old commit or a worker's edit cannot
change a verdict.

- One path per line, relative to the repository root. A segment may be an
  fnmatch glob (`*`, `?`, `[...]`) that does not cross `/`, as in
  `packages/*/generated/` or `ui/src/api/*.gen.ts`. A trailing `/` is optional.
  A line starting with `#` is a comment; blank lines are skipped.
- A line covers the path it names and everything under it. `ui/.reports/` does
  not cover `ui/.reports-old/`.
- An ignored entry matched by a line is treated like a name in
  `REBUILDABLE_IGNORED_NAMES`. An entry no line matches, and a worktree with no
  declaration, are judged as before: `unsure:` with `evidence=ignored-files`.
- Lines that may not be declared are ignored: a path naming `.git` or
  `.scratch/`, an absolute or `~` path (anything outside the main checkout),
  a path with `..`, and a pattern that matches everything (`*`). The audit
  prints one `unsure:` line for each, naming `.lead-rebuildable`, the original
  line and the reason (`declaration .lead-rebuildable project=<name> line
  ignored: <line> (<reason>)`). The other lines of the file still apply.
- Only directories of generated output belong here. A new tool that writes a
  new ignored directory updates this file in the same ticket (see `PLAN.md`).

Anything the Owner asked to keep is recorded in the project's `keep.json`
(`keep.py add`), never copied into a note. A resource it names prints as
`in-use: … evidence=owner-keep` and is never `reclaim:`; cleanup leaves it, its
tab, and its processes alone. If `keep.json` cannot be read, every resource of
that project is `unsure:` with `evidence=keep-unreadable` (#859).

Only one `cleanup.py` run acts at a time (#2450). A run that acts (`--close-finished`, or
`--worktree-root` with or without `--self`) takes `flock` on `cleanup.lock` in the coordination
directory before it does anything (creating that directory if it is missing) and writes
`pid <pid> <entry>` into it; the lock goes when the process exits, so no stale lock is left. When
another run holds it, the run prints one line, `skipped: cleanup running (<holder>)`, exits 0 and
closes, stops, removes and writes nothing (no `unsure-summary:` line); it does not wait, since the
next wake runs cleanup again. A lock file that cannot be opened prints
`failed: cleanup lock <path>: <reason>` and exits 1 without acting. `--dry-run` only reads, so it
neither takes nor waits for the lock; `audit.py` and `reclaim.py` take no lock.

After the audit, report what was cleaned in one line in the reply. Write the
`unsure:` lines unchanged to `audit-unsure-<UTC date YYYY-MM-DD>.txt` in the
coordination directory. In the reply, give only the number of `unsure:` lines
and that file's path, not each line.

### Idle terminals

The board reads `object=terminal` lines from the same command. Omit `--prefix`
for the whole machine. One pane is one line. The group before the colon is the
Owner's three-way choice. `object=terminal` follows, then the pane id with no
key, then `key=value` pairs. Every value is passed through `shlex.quote`. Read
the line back with `shlex.split`.

A pane is a terminal when `herdr pane list` has no `agent` key on it. A pane
that has an `agent` key stays on `object=worker` and is not repeated here.

```text
<group>: object=terminal <pane_id> name=<tab label> tab=<tab_id> workspace=<workspace_id> workspace_name=<label or -> project=<repo or unknown> prefix=<prefix or -> registered=<yes|no> fg=<none|name|unknown> bg=<count|unknown> last_cmd=<ended|running|unknown> idle=<elapsed|unknown> idle_s=<seconds|unknown> tab_panes=<n|unknown> evidence=<reason>
```

`idle` uses the same compact form as the rest of the audit (`2h59m`, `1d03h`,
`45m`, `12s`).

| Field | Values | Meaning |
|---|---|---|
| group | `reclaim`, `in-use`, `unsure` | `reclaim` may be closed. `in-use` stays, including a lead pane and a fast-lane tab. `unsure` is listed for the Owner and is not closed automatically. |
| pane id | third word, such as `wP:pVW` | Pass it to `herdr pane close`. |
| `name` | tab label; `-` when the tab list cannot be read; quoted when it contains a space (`'main codex'`) | The pane has no name of its own. |
| `tab` | tab id | |
| `workspace` | workspace id | |
| `workspace_name` | workspace label, or `-` | |
| `project` | repo directory name, or `unknown` | `foreground_cwd`, then `cwd`, then the repo that contains that path. |
| `prefix` | such as `ab`, or `-` | First group of `^([a-z][a-z0-9]*)-` on the tab label. |
| `registered` | `yes` or `no` | Whether that prefix is a `Worker prefix:` in exactly one lead charter. |
| `fg` | `none`, a process name, or `unknown` | First foreground process that is not the shell. |
| `bg` | integer or `unknown` | Children of the shell that are not in the foreground list. |
| `last_cmd` | `ended`, `running`, or `unknown` | `ended` means nothing is running now. There is no exit code, and a new shell looks the same as one whose command finished. |
| `idle` | compact duration, or `unknown` | Lower bound from the tty's latest access or write. Display only; it does not choose the group. |
| `idle_s` | seconds, or `unknown` | Same duration, for sorting. |
| `tab_panes` | integer or `unknown` | Panes in the tab. Closing still closes only this pane. |
| `evidence` | `empty-shell`, `foreground-process`, `background-job`, `lead-pane`, `fast-lane`, `unregistered-prefix`, `split-pane`, `process-info-unreadable`, `relay-running`, `relay-pending`, `repo-not-readable`, `process-table-unreadable` | Why the line landed in that group. |

The first match wins:

1. The pane id is in a lead charter `seat.json`, or it is `$HERDR_PANE_ID`: `in-use`, `lead-pane`.
2. The tab label matches `^([a-z][a-z0-9]*)-xfast$`: `in-use`, `fast-lane`. Whether that prefix is registered does not matter.
3. `herdr pane process-info` cannot be read: `unsure`, `process-info-unreadable`. `fg`, `bg`, `last_cmd`, `idle`, and `idle_s` are `unknown`.
4. A foreground process is not a shell: `in-use`, `foreground-process`.
5. The process table cannot be read, or the pane has no shell pid (`bg=unknown`): `unsure`, `process-table-unreadable`. Nothing shows that no job runs, so the pane is kept (#2017).
6. The foreground is only a shell and a background child exists: `in-use`, `background-job`.
7. The prefix is empty or not registered, including when the tab list cannot be read (`name=-`): `unsure`, `unregistered-prefix`.
8. The tab's `pane_count` is greater than 1: `unsure`, `split-pane`.
9. The tab name is a worker name (`<prefix>-<letter><n>[b-z]`) or a relay's own name (`<prefix>-q<n>`) and `relay-<n>.json` exists in the project's coordination directory (#867, #2016). If the project's repository cannot be read: `unsure`, `repo-not-readable`. If the recorded pid is alive and the step is not `merged`: `in-use`, `relay-running`; a worker tab holds only a shell until its relay dispatches. For a `-q<n>` tab whose step is not `merged` and whose pid is gone: `unsure`, `relay-pending`. A relay file whose pid is gone no longer counts as stopped half way (#2450) when it records `merged_sha` (40–64 hex digits, written only once the PR has merged; judged finished as `relay-merged` from the file alone), or when GitHub shows the issue closed with its PR merged (the relay file's `pr` counts when `issue-<n>` lists none) or with no PR (`merged`, `closed-no-pr`); any other answer, or none, keeps `relay-pending`. A merged relay, a worker tab whose relay is not running, or a tab with no relay file falls through to the next rule. Both `cleanup.py` and `audit.py` pass the repository, the coordination directory, and the process-table liveness check, so they give the same judgment for the same tab.
10. Otherwise: `reclaim`, `empty-shell`.

`--prefix` drops a terminal only when its prefix is registered and is not the requested prefix.

The board enables close only for `reclaim:`. Before closing, run `herdr pane process-info --pane <pane_id>` again and send `herdr pane close <pane_id>` only when the foreground is still only a shell. Do not use `herdr tab close`. An `unsure:` row is shown and closes only after the Owner picks that row. An `in-use:` row has no close control.

```text
reclaim: object=terminal wP:pVW name=ab-q521 tab=wP:tVV workspace=wP workspace_name=orcboard project=orcboard prefix=ab registered=yes fg=none bg=0 last_cmd=ended idle=2h59m idle_s=10778 tab_panes=1 evidence=empty-shell
in-use: object=terminal wP:pYA name=ab-q554 tab=wP:tY9 workspace=wP workspace_name=orcboard project=orcboard prefix=ab registered=yes fg=Python bg=0 last_cmd=running idle=1m idle_s=95 tab_panes=1 evidence=foreground-process
in-use: object=terminal wP:pM4 name=lead-next tab=wP:tM3 workspace=wP workspace_name=orcboard project=orcboard prefix=lead registered=no fg=none bg=0 last_cmd=ended idle=5m idle_s=300 tab_panes=1 evidence=lead-pane
unsure: object=terminal wC:p3 name='main codex' tab=wC:t3 workspace=wC workspace_name=demo-api project=demo-api prefix=- registered=no fg=none bg=0 last_cmd=ended idle=1d11h idle_s=126000 tab_panes=1 evidence=unregistered-prefix
unsure: object=terminal wD:pMV name=dw-q361 tab=wD:tMU workspace=wD workspace_name=demo-web project=demo-web prefix=dw registered=yes fg=unknown bg=unknown last_cmd=unknown idle=unknown idle_s=unknown tab_panes=1 evidence=process-info-unreadable
```

The example `idle` values and the third row's lead pane are illustrations. The third row appears only after the lead's agent has exited and the shell remains.

### Delivered one-off workers (#860)

A worker whose name is `<prefix>-<letter><n>[b-z]` with letter `n` (plan), `p` (plan-review), `s` (research) or `e` (prod-evidence) is reclaimed as `reclaim: ... evidence=delivered` when all of these hold:

1. Its status is `idle` or `done`, and keep.json does not name it (keep.json wins, `in-use: ... evidence=owner-keep`).
2. The issue has a comment whose first line is that role's conclusion: `PLAN DONE` or `BLOCKED` for `n`, `REVIEW PASS`, `REVIEW FAIL` or `BLOCKED` for `p`, `RESEARCH DONE` or `BLOCKED` for `s`, `EVIDENCE DONE` or `BLOCKED` for `e`.
3. That comment was written after the worker started. The start time is the earlier of two readings (#2391): the start of the pane's non-shell foreground process, read from `herdr pane process-info` and `ps -o lstart=`, and a time a Herdr restart does not move, the first of these that can be read: (a) the dispatch time that `dispatch-<n>.json` records for the worker's name, used only when it is later than the role's latest conclusion (an older record may still be the earlier round's, since `roles.py` rewrites it only once the new window works, and it keeps one worker per role, so a parallel review's `<n>b` loses its entry when `<n>c` is dispatched); (b) the time of the first timestamped record of the worker's Claude session file, `<claude config>/projects/<cwd with every non-alphanumeric as ->/<id>.jsonl`, the id being `agent_session.value` from `herdr agent get <name>`; when herdr names a session but its file has no timestamped record yet (a new window before its first prompt), this reading gives no time and (c) is not used, so only the process start counts and the worker is kept; (c) only when herdr names no session, the creation time of the worker's own worktree (the pane's working directory, a linked worktree whose directory carries the worker's name). A Herdr restart moves the process start to the restart, but not these (`claude --resume` keeps the session id), so a restarted worker that already delivered is still reclaimed; a new window under the same name is a new session, so an earlier round's conclusion does not count for it. Known limit: a later round under the same name reuses the worktree, so a worker that has neither a record later than the conclusion nor a session id (an agy window) can be taken for delivered on the earlier round's conclusion. On Linux the worktree time is the directory's ctime, which a top-level file change moves later; that keeps the worker, the safe way. A worker whose session id herdr names but whose file is not under the Claude config (another agent's session) is likewise kept after a Herdr restart.

This rule is judged before the relay check: a `relay-<n>.json` running or pending on the same issue holds the relay's own workers, not a one-off worker that has delivered. When no start time can be read, or the comments cannot be read, the worker keeps the rules that followed before (a running relay on its issue, `in-use: ... evidence=relay-running`; for an idle worker on an open issue, `in-use: ... evidence=OPEN`). Implement, review, test-writer, fixer and merge-main workers are not changed by this rule.

### One-off workers finished with `--finish` (#881)

A one-off worker whose name has no issue number (a preview site, a screenshot check, a prototype) cannot be judged by an issue. The lead finishes it with `python3 <skill-dir>/scripts/cleanup.py --close-finished --yes --finish <name>` instead of `herdr tab close`. `--finish` needs `--close-finished`, may be given more than once, and exits 2 without writing anything when the name carries an issue number (`failed: <name> has an issue number; its issue decides`) or when its prefix is not the `--prefix`. It records the name and the UTC time in `finished.json` in the coordination directory, then runs the close. The record is written before the cleanup lock is checked, so when the run prints `skipped: cleanup running (…)` the record still stands and the next cleanup honours it.

With that record, and only after every rule above still applies (keep.json, uncommitted changes, unmerged commits, ignored files that cannot be rebuilt), the audit judges the resources of that name:

- Pane: `idle` or `done`, and the agent started no later than `finished_at` → `reclaim: ... evidence=lead-finished`. A working pane stays `in-use`.
- Worktree with no issue number: created no later than `finished_at` → `reclaim: ... evidence=lead-finished`.
- Process in that worktree, started no later than `finished_at` → `reclaim: ... evidence=lead-finished`.

`reclaim: ... evidence=lead-finished` lines carry no `issue=` field. When `finished.json` exists but cannot be read, a resource that would otherwise be `unsure: ... evidence=no-issue` or `issue-not-in-cwd` becomes `unsure: ... evidence=finished-unreadable`; other verdicts do not change. A name missing from the record keeps the old verdicts. Cleanup removes a name's entry only after its tab, worktree and processes are all read successfully and all gone.

### Research and review workers after their verdict

A research worker that has posted `RESEARCH DONE` and a review worker that has posted `REVIEW PASS` or `REVIEW FAIL` have delivered their conclusion, so their leftovers may be reclaimed. Before that comment, the briefs already have the worker stop its own background processes and remove its containers (`docker run --rm`, or the `ng.worktree=<worktree>` label that `cleanup.py` reads), so the audit finds only the worktree.

`cleanup.py --close-finished --yes --finish <name>` does not accept these workers when their names carry an issue number, which is the usual case (`<prefix>-<letter><issue>`, DISPATCH.md): it exits 2 with `has an issue number; its issue decides`. For those, the worktree, processes and containers are reclaimed by the issue's own path once the issue is finished (`is_issue_finished` in `cleanup.py`). `--finish` applies only to names without an issue number, as described above.

### Detached process groups (#882)

When an agent's process group detaches from its Herdr pane (its leader is reparented to 1 and its working directory may live in a session draft directory `<system-temp>/claude-<uid>/<key>/...`), it is mapped to an attributed worktree directory $D$ by member working directory or path key encoding `<key>`.

The entire process group is judged and handled together:
- Audit emits exactly one row for the earliest started leader of the group, carrying `workspace=<name>`, `group=<pgid>`, and `members=<pids>` without duplicating rows for member processes.
- An established connection counts as intra-group only when its remote endpoint is a local socket belonging to a group process PID. Intra-group connections do not protect the group from reclamation; only external network connections keep the group `in-use: ... evidence=connected`.
- Cleanup dry-run attributes `would-stop:` to the leader process. When stopping a reclaimed process group, worker processes are stopped in children-first order.
- `--finish <name>` directly reclaims worker processes for declared resources under `lead-finished` without checking worktree deletion protections (such as ignored files).

### Unlabelled containers on a gone worker mount (#1581)

A container with no `ng.worktree` label is never `reclaim:` by its name (#825). One exception: a mount whose host source lies under a project's Worktree root (`<project>-wt`) and no longer exists is `reclaim:`, with that path as evidence.

```text
reclaim: object=container <name> project=<project> uptime=<status> mount=<path> evidence=worker-root-missing
```

`cleanup.py` removes such a container (#1758) when, in this project's Worktree root, the container is not running, keep.json does not name it, and the mount is still gone just before removal. It runs `docker rm -f <name>` without `-v`, so every volume stays, and prints one line per container:

```text
removed: container <name> mount=<path> volumes-kept=<volume names, or ->
```

A running container with such a mount is kept (`kept: container <name> running`), even though the audit lists it as `reclaim:`; the audit row shows its uptime. A mount outside every Worktree root, or under one whose directory still exists, is judged as before (`unsure:`) and cleanup leaves it alone.

### Idle test databases and orphan dev servers in a registered worktree (#2413)

When a worker session dies but its worktree stays registered, its test database keeps running and the `vite dev` a killed vitest started (its own process group) stays as an orphan. Every `cleanup.py` run, in both entries, stops them; `reclaim.py` decides (`idle_container_verdict`, `idle_group_verdict`) and `cleanup.py` only acts:

- A running container labelled `ng.worktree` whose label path lies under this run's Worktree root (real paths, #994) and is a registered worktree is stopped with `docker stop` when the worktree has no live agent or test process (a Herdr pane shell, or a process whose group has not detached, working in it), its `State.StartedAt` is at least `--idle-minutes` ago (default 15), and `docker exec <name> psql … pg_stat_activity` counts 0 client connections. The volume stays; removing the container stays with the finished-worktree rule above (`docker rm -f -v`). A container started with `docker run --rm` (`HostConfig.AutoRemove` true) is kept, because `docker stop` would make Docker delete it together with its anonymous volumes; an unreadable `AutoRemove` keeps it too.
- A detached process group (`process_groups`: every parent is 1, in the group, or `systemd --user` on Linux; no pane shell), such as an orphan `vite` (a group of one process counts here), attributed to such a worktree, made only of worker processes and with no external connection, is stopped children first.

A container that is not Postgres, or whose count cannot be read, is kept. Herdr (an empty answer counts), `ps`, `lsof`, `docker inspect` or `git worktree list` that cannot be read keeps every container and group. `keep.json` and `--keep` keep them (container name, worktree name or path, member pid).

```text
stopped: container <name> worktree=<path>
would-stop: container <name> worktree=<path>
stopped: <pid> <command>
would-stop: <pid> <command>
```

`would-stop:` comes from `--dry-run`, and from `--close-finished` without `--yes`. The audit does not report this class: it reports a container or process by whether it may be removed, and these stay `unsure:` or `in-use:` until their worktree is reclaimed.

### Unregistered directories under Worktree root (#883)

Unregistered directories directly under a project's Worktree root (`<project>-wt`) that are not symlinks and not registered in `git worktree list` are reported as `object=directory`.

非 git 目录只由 `cleanup.py` 删（`cleanup.py --close-finished --yes`），领队不用 `rm -rf`。

```text
<group>: object=directory <path> project=<project> size=<size> evidence=<reason>
```

| Rule | Condition | Group | Evidence |
|---|---|---|---|
| 0 | Named in `keep.json` or `--keep` | `in-use` | `owner-keep` |
| 1 | Symlink or not a directory | - | Not reported / skipped |
| 2 | Name prefix is not registered | `unsure` | `unregistered-prefix` |
| 3 | Contains a `.git` file or directory, except a dangling `.git` (#2450): a regular file of one line `gitdir: <p>` whose `<p>` is a directory under `<repo>/.git/worktrees/` that no longer exists. Such a directory is judged on, and that `.git` file is left out of rule 6 | `unsure` | `has-git` |
| 3a | The name carries an issue (worker `<prefix>-<letter><n>` or relay `<prefix>-q<n>`) and that issue is not finished by the shared issue verdict (#2450); asked before the process check. A name without an issue number skips this rule | `in-use` | `not-finished` |
| 3a | The issue verdict cannot be read | `unsure` | the verdict's evidence, e.g. `issue-state-unavailable` |
| 4 | Process table unavailable (`pids=None`) | `unsure` | `process-unavailable` |
| 4 | Live process inside directory | `in-use` | `process pids=<pids>` |
| 5 | Modified within 2 hours (`idle < 2h`) | `unsure` | `recent` |
| 6 | Uncommitted files, staged-only files, unignored build outputs, or symlink outside rebuildable dirs | `unsure` | `unsaved-files` |
| 6 | Command failure or timeout during content check | `unsure` | `content-unavailable` |
| 7 | All files present in reachable commits | `reclaim` | `in-git` |
| 8 | With a merged PR head: a commit after it that no origin ref holds. A non-merge commit counts. A merge counts unless `merge-tree --write-tree` of its two parents gives exactly its tree without a conflict (a clean merge of the target carries no work of its own); a merge with more than two parents always counts. Without a merged PR head, every commit the target does not hold counts | `unsure` | `commits-after-merge` (merged PR), `unmerged` (no PR) |
| 8 | The merged PR head, the merges after it, or `git merge-tree --write-tree` (git 2.38 or newer) cannot be read | `unsure` | `pr-head-unavailable` |

Pure cache directories (`node_modules`, `.vite`, `__pycache__`, `.pytest_cache`, `.venv`, `venv`, `.next`, `.turbo`, `.svelte-kit`, `.wrangler`, `.tanstack`) are unconditionally skipped during content checks. Other rebuildable artifacts (`dist`, `build`, `coverage`, `test-results`, `paraglide`, `*.tsbuildinfo`, `worker-configuration.d.ts`) are skipped only when ignored by `git check-ignore --no-index`.

Paths the main checkout's `.lead-rebuildable` declares (the same declaration a registered worktree's rule 6 reads, #1578) are skipped in rule 6 too (#2450).

Before deleting a `reclaim` directory, and before `git worktree remove --force` on a `reclaim` worktree, `cleanup.py` counts the entries another user owns (#2450). If there are any, it leaves the whole directory or worktree and prints `kept: directory <name> not-owned=<n>` or `kept: worktree <name> not-owned=<n>` (counting stops at 1000 and prints `1000+`), so a delete that stops half way cannot leave a broken directory behind. Without such entries it deletes as before, and a failed delete still prints `kept: directory <name> delete-failed` or `kept: worktree <name> delete-failed`. It never deletes with raised privileges.

