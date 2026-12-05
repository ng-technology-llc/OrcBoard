#!/bin/sh
# 在 Owner 的 Mac 上让重检查进全机队列；CI 和没有 lead 技能的机器上直接跑
_checkq_resolve() {
  if [ -n "${LEAD_CHECKQ:-}" ]; then
    printf '%s\n' "$LEAD_CHECKQ"
    return
  fi
  _repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd -P || true)
  if [ -n "$_repo_root" ] && [ -f "$_repo_root/skills/lead/scripts/checkq.py" ]; then
    printf '%s\n' "$_repo_root/skills/lead/scripts/checkq.py"
    return
  fi
  for _root in ".claude/skills" ".codex/skills" ".agents/skills"; do
    if [ -n "${HOME:-}" ] && [ -f "$HOME/$_root/lead/scripts/checkq.py" ]; then
      printf '%s\n' "$HOME/$_root/lead/scripts/checkq.py"
      return
    fi
  done
  printf '%s\n' ""
}
q=$(_checkq_resolve)
if [ "$q" != off ] && [ -n "$q" ] && [ -z "$CI" ] && [ -z "$LEAD_CHECKQ_HELD" ] && [ -f "$q" ]; then
  exec python3 "$q" run -- "$@"
fi
exec "$@"
