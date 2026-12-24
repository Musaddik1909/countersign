#!/bin/sh
# Countersign hook launcher: finds a Python 3 that really runs and hands the hook event to it.
# Windows can have a "python3" that is only a Microsoft Store shortcut, so each candidate is tried
# once and the one that works is remembered. Without Python it does nothing: never in the agent's way.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
STORE="${COUNTERSIGN_HOME:-${CLAUDE_PLUGIN_DATA:-$HOME/.countersign}}"
CACHE="$STORE/python-path"

works() {
  [ "$("$1" -c "import sys; sys.stdout.write('countersign-py-ok' if sys.version_info >= (3, 8) else 'old')" 2>/dev/null)" = "countersign-py-ok" ]
}

# The cache sits in the record folder, which the agent can write to. So it holds only which of the three usual
# names worked (python3, python or py, looked up on PATH as usual), never a path: a path there could point at a
# program that answers the check above and then does nothing, which would switch every hook off. Anything else
# in the file is ignored; Python is found again below and the cache rewritten.
if [ -f "$CACHE" ]; then
  PY=$(cat "$CACHE" 2>/dev/null)
  case "$PY" in
    python3|python|py)
      if command -v "$PY" >/dev/null 2>&1 && works "$PY"; then
        exec "$PY" "$DIR/bin/countersign.py" hook "$@"
      fi
      ;;
  esac
fi

for CANDIDATE in python3 python py; do
  if command -v "$CANDIDATE" >/dev/null 2>&1 && works "$CANDIDATE"; then
    mkdir -p "$STORE" 2>/dev/null && printf '%s' "$CANDIDATE" > "$CACHE" 2>/dev/null
    exec "$CANDIDATE" "$DIR/bin/countersign.py" hook "$@"
  fi
done

cat >/dev/null
exit 0
