#!/bin/sh
# Countersign hook launcher: finds a Python 3 that really runs and hands the hook event to it.
# Windows can have a "python3" that is only a Microsoft Store shortcut, so each candidate is tried
# once and the one that works is remembered. Without Python it does nothing: never in the agent's way.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
STORE="${COUNTERSIGN_HOME:-${CLAUDE_PLUGIN_DATA:-$HOME/.countersign}}"
CACHE="$STORE/python-path"

if [ -f "$CACHE" ]; then
  PY=$(cat "$CACHE" 2>/dev/null)
  if [ -n "$PY" ] && [ -x "$PY" ] || command -v "$PY" >/dev/null 2>&1; then
    exec "$PY" "$DIR/bin/countersign.py" hook "$@"
  fi
fi

for CANDIDATE in python3 python py; do
  if command -v "$CANDIDATE" >/dev/null 2>&1 \
     && "$CANDIDATE" -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >/dev/null 2>&1; then
    FOUND=$("$CANDIDATE" -c "import sys; print(sys.executable)" 2>/dev/null)
    [ -n "$FOUND" ] || FOUND="$CANDIDATE"
    mkdir -p "$STORE" 2>/dev/null && printf '%s' "$FOUND" > "$CACHE" 2>/dev/null
    exec "$CANDIDATE" "$DIR/bin/countersign.py" hook "$@"
  fi
done

cat >/dev/null
exit 0
