#!/bin/sh
# 在 Owner 的 Mac 上让重检查进全机队列；CI 和没有 lead 技能的机器上直接跑
q="${LEAD_CHECKQ:-$HOME/.claude/skills/lead/scripts/checkq.py}"
if [ "$q" != off ] && [ -z "$CI" ] && [ -z "$LEAD_CHECKQ_HELD" ] && [ -f "$q" ]; then
  exec python3 "$q" run -- "$@"
fi
exec "$@"
