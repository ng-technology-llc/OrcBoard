#!/bin/sh
# Print the delivered content_hash, or with --entry the hash of the delivered SKILL.md frontmatter (its hooks block).
mode="content"
if [ "$#" -eq 1 ] && [ "$1" = "--entry" ]; then
  mode="entry"
elif [ "$#" -gt 0 ]; then
  if [ "$1" = "--entry" ]; then
    bad="$2"
  else
    bad="$1"
  fi
  printf 'unknown argument: %s；只支持 --entry\n' "$bad" >&2
  exit 2
fi
skill_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
marker=""
if [ -f "$skill_dir/.ng-managed.json" ]; then
  marker="$skill_dir/.ng-managed.json"
elif [ -f "$skill_dir/../../tools/check.sh" ] && [ -n "${HOME:-}" ]; then
  for _root in .claude/skills .codex/skills .agents/skills; do
    if [ -f "$HOME/$_root/lead/.ng-managed.json" ]; then
      marker="$HOME/$_root/lead/.ng-managed.json"
      break
    fi
  done
fi
if [ -z "$marker" ]; then
  echo "unknown"
  exit 0
fi
for py in python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  if command -v "$py" >/dev/null 2>&1; then
    if [ "$mode" = "entry" ]; then
      "$py" -c '
import hashlib, os, sys
try:
    path = os.path.join(os.path.dirname(sys.argv[1]), "SKILL.md")
    with open(path, "rb") as f:
        lines = f.read().splitlines(keepends=True)
    if not lines or lines[0].rstrip(b"\r\n") != b"---":
        raise ValueError("no frontmatter")
    for index in range(1, len(lines)):
        if lines[index].rstrip(b"\r\n") == b"---":
            block = b"".join(lines[: index + 1])
            print("sha256:" + hashlib.sha256(block).hexdigest())
            break
    else:
        raise ValueError("unclosed frontmatter")
except Exception:
    print("unknown")
' "$marker"
    else
      "$py" -c '
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = json.load(f)
    val = data.get("content_hash") if isinstance(data, dict) else None
    if isinstance(val, str) and val.strip():
        print(val.strip())
    else:
        print("unknown")
except Exception:
    print("unknown")
' "$marker"
    fi
    exit 0
  fi
done
echo "unknown"
exit 0
