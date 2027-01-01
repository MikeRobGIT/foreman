#!/bin/bash
# opencode CLI. Reads the repo itself; the permission rules deny edits, web fetches and every shell command except
# read-only git. v2 ignores v1's OPENCODE_PERMISSION, so they also go in OPENCODE_CONFIG_CONTENT, and `--standalone`
# keeps the run off the shared background server, which wouldn't see them. The effort is v1's `--variant`, v2's
# `model#variant`. opencode can exit 0 on a model error and retries a 429 forever, so JSON `"type":"error"` events
# (and retry/rate-limit lines) fall through early. On macOS read_only_exec refuses writes whatever the rules allow. Spec mode runs the read-only `plan` agent.
# foreman: reads-repo
. "$(dirname "$0")/_lib.sh"
export OPENCODE_PERMISSION='{"edit":"deny","write":"deny","webfetch":"deny","task":"deny","external_directory":"deny","bash":{"*":"deny","git diff*":"allow","git log*":"allow","git show*":"allow","git status*":"allow","*--output*":"deny"}}'
export OPENCODE_CONFIG_CONTENT="{\"permission\":$OPENCODE_PERMISSION}"
h=$(cd "$HOME" && pwd -P)
version=$(opencode --version 2>/dev/null | grep -oE '[0-9]+' | head -1)
if [ "${version:-0}" -ge 2 ]; then
  args=(run --standalone --archived --format json)
  [ -n "$model" ] && args+=(-m "$model${effort:+#$effort}")
else
  args=(run --pure --format json)
  [ -n "$model" ] && args+=(-m "$model")
  [ -n "$effort" ] && args+=(--variant "$effort")
fi
[ "${FOREMAN_REVIEW_MODE:-}" = spec ] && args+=(--agent plan)
run_tool '(rate.?limit|429|quota|insufficient|unauthorized|401)' '"type":"error"|"type":"session\.status".*"retry"' /dev/null \
  read_only_exec "$h/.local/share/opencode" "$h/.local/state/opencode" "$h/.cache/opencode" "$h/.config/opencode" -- \
  opencode "${args[@]}" "$(cat "$prompt")"
rc=$?; [ $rc = 0 ] || exit $rc
python3 - "$OUT" >"$log" <<'PY'
import json, sys
parts = []
for line in open(sys.argv[1]):
    try:
        ev = json.loads(line)
    except ValueError:
        continue
    if ev.get('type') == 'text':
        parts.append((ev.get('part') or {}).get('text') or '')
print(parts[-1] if parts else '')
PY
finish
