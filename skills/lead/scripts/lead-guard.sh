#!/bin/sh
# lead-guard.sh - find a python3 and run lead-guard.py beside this script, passing stdin through.
# Fails open (exit 0, no output) when no python3 is found.
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
for py in python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  if command -v "$py" >/dev/null 2>&1; then
    exec "$py" "$dir/lead-guard.py"
  fi
done
exit 0
