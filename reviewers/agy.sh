#!/bin/bash
# Antigravity CLI. Headless agy can't be asked for a permission, and its deny rules and `--sandbox` still let a shell
# command write in the workspace, so it runs with permissions skipped inside macOS's sandbox-exec (read_only_exec).
# Without sandbox-exec nothing would make it read-only: fall through. reviewer_timeout_seconds bounds the run.
# foreman: reads-repo
# foreman: no-stall-watch
. "$(dirname "$0")/_lib.sh"
[ -x "$SANDBOX" ] || fall "agy needs macOS sandbox-exec to be read-only"
args=(-p "$(cat "$prompt")" --no-server --disable-slash-commands --dangerously-skip-permissions --output-format json --print-timeout 0)
[ -n "$model" ] && args+=(--model "$model")
[ -n "$effort" ] && args+=(--effort "$effort")
run_tool '(sign in|rate.?limit|quota|usage limit|429)' '' /dev/null \
  read_only_exec "$(cd "$HOME" && pwd -P)/.gemini" -- agy "${args[@]}"
rc=$?; [ $rc = 0 ] || exit $rc
python3 - "$OUT" >"$log" <<'PY' || fall "agy returned an error status"
import json, sys
d = json.load(open(sys.argv[1]))
if d.get('error') or str(d.get('status') or 'ok').lower() not in ('ok', 'success', 'completed'):
    sys.exit(1)
print(d.get('result') or d.get('response') or d.get('text') or '')
PY
finish
