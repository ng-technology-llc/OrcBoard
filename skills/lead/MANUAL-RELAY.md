The manual command template is:

`herdr pane run <relay pane> 'python3 "<skill-dir>/scripts/relay.py" --issue "<N>" --prefix "<prefix>" --repo "<main-checkout>" --target "<target>" --worktree-root "<worktree-root>" --risk "low|normal|high" --impl-agent "<agent>" --impl-account "<account>" --impl-model "<model>" --pin "<ROLE=AGENT>" --fast-check-cmd "sh -c '\''python3 tools/validate_all.py --changed-since \"\${LEAD_MERGED_SHA}~1\"'\''"'`

The outer single quotes keep the lead shell from expanding `$LEAD_MERGED_SHA`; the
pane shell then reads the `--fast-check-cmd` value as `sh -c 'python3 tools/validate_all.py --changed-since "${LEAD_MERGED_SHA}~1"'`,
which is the Delivery Settings Post-merge check from AGENTS.md. Every value is
quoted, so a placeholder such as `<N>` is never read as a redirection. If the
Post-merge check changes, re-escape it the same way: `'` becomes `'\''` inside the
outer quotes, and `"` and `$` inside the pane-shell double quotes become `\"` and `\$`.

Repeat `--pin <ROLE=AGENT>` once for each pinned role. A role with no pin is left off the command.
Picks use `--pick <ROLE=AGENT[:EFFORT]>` the same way, once for each picked role; each value must be one of that role's choices (`roles.py show`).

The one-command form (`roles.py dispatch ... --fast-check-cmd`) takes the same value
as one shell argument; in the lead shell quote it with single quotes and escape its
single quotes as `'\''`.

When starting relay via the one-command form (`roles.py dispatch ... --relay`),
it runs `ticket-gate.py --check <N>` before creating tabs or starting workers.
If the gate fails, it prints `refused: #<N> 未过闸（要强派加 --skip-gate "<理由>"）`
and exits 3. Pass `--skip-gate "<理由>"` to bypass the gate refusal and record
the decision in `decisions.md`. The `--gate-passed` flag is reserved for
`go.py start` where the gate has already been verified.
