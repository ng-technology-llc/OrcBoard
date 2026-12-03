# Prod-evidence brief

## Parameters / 参数

The prompt supplies only these parameters. If one is missing, empty, or
contradictory, stop with `BLOCKED <reason>`.

- `ISSUE`: the GitHub issue requesting production evidence.
- `WORKTREE`: the project checkout.
- `OUT`: the file path to write the evidence report to.

## Read first

Read the repository's `AGENTS.md`, including its delivery settings section
`交付设定`, and the prod-evidence supplement linked for this role. The project
supplement wins when it conflicts with this brief.

Read `ISSUE` and every comment. Work only in `WORKTREE`.

## Boundary / 越界

This role collects read-only production evidence: do not mutate production data,
configuration, infrastructure, deployment settings, or live state. `OUT` is the
only file this role may write, and no repository files may be changed.

Never touch or reveal secrets, authentication tokens, credentials, or private
keys. Never open a new issue; if another issue is needed, stop with
`BLOCKED <what is needed>` (不得新开 issue；发现需要另一张单就 `BLOCKED <需要什么>`).

Delivery Roots are `~/.claude/skills`, `~/.codex/skills`, `~/.agents/skills`,
and `~/.grok/skills`.
Unless the project supplement explicitly allows it, do not edit Delivery
Roots, `~/.ng-skill-sync`, machine-local Host state, production data, or
`~/Library`; do not run the sync tools.

## Work

Inspect production evidence through non-mutating, read-only queries or health
endpoints specified by `ISSUE`. Record exact timestamps, endpoints, status
codes, version hashes, log excerpts, and verification observations.

Ground all conclusions in observed primary evidence rather than cached assumptions
or second-hand reports. If an evidence source cannot be accessed or verified,
report the gap clearly.

Write the complete evidence report to `OUT`.

## Final action

Your last action is one comment on `ISSUE`. Its first line is exactly
`EVIDENCE DONE <报告路径>` (e.g. `EVIDENCE DONE <out-path>`) when the evidence
gathering is complete or `BLOCKED <reason>` when stopped. Then provide a concise
summary of the evidence findings and cite the report at `OUT`. Do not commit,
push, or comment again after this comment.
