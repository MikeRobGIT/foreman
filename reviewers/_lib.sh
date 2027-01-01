# Sourced by every adapter. Adapter contract:
#   reviewers/<name>.sh <base> <model> <effort> <prompt_file> <log>
#   exit 0  = a real review is in <log>
#   exit 10 = try the next reviewer (quota, credits, auth, unknown model, rate limit, diff too large)
#   other   = hard error (review.sh also falls through, and reports it)
# The tool's raw stdout/stderr stream to <log>.out / <log>.err, which review.sh's stall watchdog watches.
# An adapter whose tool prints nothing until it finishes carries the line `# foreman: no-stall-watch`.
set -uo pipefail

base=${1:?base}; model=${2-}; effort=${3-}; prompt=${4:?prompt_file}; log=${5:?log}
OUT=$log.out
ERR=$log.err
: >"$OUT"; : >"$ERR"

fall() { echo "fall through: $*" >&2; exit 10; }

# Spec mode (review.sh --spec): only a reviewer that reads the repo can check a design against the code.
# Every adapter without a `# foreman: reads-repo` line falls through here, at source time, before it
# builds a diff or calls its CLI.
if [ "${FOREMAN_REVIEW_MODE:-}" = spec ] && ! grep -q '^# foreman: reads-repo' "$0"; then
  fall "spec mode needs an adapter that reads the repo (no '# foreman: reads-repo' line in $(basename "$0"))"
fi

# run_tool <stderr-regex> <stdout-regex> <stdin-file> <cmd...>
# Runs the tool with stdout -> $OUT and stderr -> $ERR. Returns 10 as soon as either regex matches
# (killing the tool: opencode retries a 429 forever), else the tool's exit code. Match only lines that
# are errors (an `^ERROR:` prefix, a JSON error event): the review text itself can mention "rate limit".
run_tool() {
  local err_re=$1 out_re=$2 input=$3; shift 3
  "$@" <"$input" >"$OUT" 2>"$ERR" &
  local pid=$! hit=""
  while kill -0 "$pid" 2>/dev/null; do
    sleep "${FOREMAN_TOOL_POLL:-3}"
    if { [ -n "$err_re" ] && grep -Eq "$err_re" "$ERR"; } || { [ -n "$out_re" ] && grep -Eq "$out_re" "$OUT"; }; then
      hit=1; kill "$pid" 2>/dev/null; sleep 1; kill -9 "$pid" 2>/dev/null; break
    fi
  done
  wait "$pid"; local rc=$?
  if [ -n "$hit" ] || { [ -n "$err_re" ] && grep -Eq "$err_re" "$ERR"; } || { [ -n "$out_re" ] && grep -Eq "$out_re" "$OUT"; }; then
    echo "matched a fall-through error:" >&2
    { [ -n "$err_re" ] && grep -E "$err_re" "$ERR"; [ -n "$out_re" ] && grep -E "$out_re" "$OUT"; } | head -3 | cut -c1-300 >&2
    return 10
  fi
  return $rc
}

# with_diff: write <prompt> + `git diff <base>...HEAD` to $log.prompt (a file, never an argument: ARG_MAX).
# For adapters that cannot read the repo. Falls through when the diff exceeds reviewer_max_diff_kb.
with_diff() {
  local max=${FOREMAN_MAX_DIFF_KB:-200} diff=$log.diff
  /usr/bin/git diff "$base...HEAD" >"$diff" || { echo "git diff $base...HEAD failed" >&2; exit 2; }
  [ -s "$diff" ] || { echo "empty diff against $base" >&2; exit 2; }
  local kb=$(( ($(wc -c <"$diff") + 1023) / 1024 ))
  [ "$kb" -le "$max" ] || fall "diff is ${kb}KB, over reviewer_max_diff_kb=$max (this adapter inlines the diff)"
  { cat "$prompt"; printf '\n\n## Diff (`git diff %s...HEAD`)\n\n```diff\n' "$base"; cat "$diff"; printf '```\n'; } >"$log.prompt"
}

# finish: the review in <log> must be non-empty, else fall through.
finish() {
  [ -s "$log" ] && grep -q '[^[:space:]]' "$log" || fall "exit 0 but no review text"
  exit 0
}

# read_only_exec <state dir>... -- <cmd...>: exec the tool where every write is refused outside its own state dirs,
# $log.tmp (its TMPDIR) and /dev, and where env files and common credential stores can't be read. A CLI's own
# permission rules aren't enough: `git diff --output=<file>` passes an allowlist of read-only git commands.
# Without sandbox-exec (not macOS) the tool runs with its own rules only; an adapter that has none must fall through.
SANDBOX=${FOREMAN_SANDBOX_EXEC:-/usr/bin/sandbox-exec}
read_only_exec() {
  local home tmp p d f i=0 args=() stores='.ssh .aws .gnupg .netrc .kube .docker .npmrc .config/gh .config/gcloud'
  if [ ! -x "$SANDBOX" ]; then while [ "$1" != -- ]; do shift; done; shift; exec "$@"; fi
  home=$(cd "$HOME" && pwd -P); mkdir -p "$log.tmp"; tmp=$(cd "$log.tmp" && pwd -P)
  p='(version 1)(allow default)(deny file-write*)(allow file-write* (subpath "/dev") (subpath (param "TMP"))'
  while [ "$1" != -- ]; do i=$((i + 1)); args+=(-D "S$i=$1"); p="$p (subpath (param \"S$i\"))"; shift; done; shift
  p="$p)(deny file-read* (regex #\"/\\.env[^/]*\$\")"
  for d in $stores; do
    i=$((i + 1)); args+=(-D "S$i=$home/$d"); p="$p (subpath (param \"S$i\"))"
  done
  # The sandbox judges the resolved path, so a link's target needs its own deny: in a store at any depth, or an env file.
  while IFS= read -r -d '' f; do
    f=$(perl -MCwd=realpath -e 'print realpath(shift) // ""' "$f") && [ -e "$f" ] || continue
    i=$((i + 1)); args+=(-D "S$i=$f"); p="$p (subpath (param \"S$i\"))"
  done < <(for d in $stores; do [ ! -L "$home/$d" ] || printf '%s\0' "$home/$d"; find -H "$home/$d" -type l -print0 2>/dev/null; done
           find . \( -name node_modules -o -name .git \) -prune -o -name '.env*' -type l -print0 2>/dev/null)
  TMPDIR=$tmp exec "$SANDBOX" -D "TMP=$tmp" "${args[@]}" -p "$p)" "$@"
}
