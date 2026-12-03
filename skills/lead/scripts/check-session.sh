#!/bin/sh

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 -c "$(cat <<'PY'
import re
import sys
from pathlib import Path

script_dir = Path(sys.argv[1])
sys.path.insert(0, str(script_dir))
import roles

try:
    table, _ = roles.valid_table(roles.DEFAULT_TABLE)
    candidates = roles.lead_session_candidates(table)
except roles.TableError:
    print("unknown: the role table is unavailable; the lead continues")
    raise SystemExit(0)

pane = sys.stdin.read().replace("\\r", "").replace("\\n", "\n")

def reopen_message(model, effort, display):
    command = f"claude --model {model} --effort {effort}"
    return (
        f"missing: a lead session on {display} at {effort} effort "
        f"(reopen with: {command})"
    )

for _, _, model, effort, display in candidates:
    reopen = reopen_message(model, effort, display)
    while reopen in pane:
        pane = pane.replace(reopen, " ")

status_re = re.compile(
    r"[A-Za-z][A-Za-z0-9_-]*\s+[0-9][A-Za-z0-9.-]*"
    r"\s*(?:\u00b7|\\u00b7)\s*effort:?\s+[A-Za-z]+",
    re.IGNORECASE,
)
claude_statuses = status_re.findall(pane)
if not claude_statuses:
    print(
        "unknown: the status line shows no model or effort; "
        "the lead continues"
    )
    raise SystemExit(0)
last_status = claude_statuses[-1]
accepted = tuple(
    candidate for candidate in candidates
    if candidate[1] == "claude"
)
effort_re = re.compile(
    r"(?<![A-Za-z0-9_-])effort:?\s+(?:high|xhigh|max)(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
accepted_statuses = [
    candidate
    for candidate in accepted
    if effort_re.search(last_status)
    and re.search(
        rf"(?<![A-Za-z0-9_-]){re.escape(candidate[4])}"
        rf"(?![0-9A-Za-z.-])",
        last_status,
        re.IGNORECASE,
    )
]
if accepted_statuses:
    display = accepted_statuses[0][4]
    effort = accepted_statuses[0][3]
    print(f"ok: {display} {effort}")
    raise SystemExit(0)

_, _, model, effort, display = candidates[0]
reopen = reopen_message(model, effort, display)
print(reopen)
raise SystemExit(1)
PY
)" "$script_dir"
