# pr-wait: one command waits for bots and CI

## Problem
Step 7 and W4.1 make the model poll `gh`, remember that empty output is not "settled", keep two ceilings and record the SHA.

## Why not reuse pstack's watch-pr
It is well tested, but it is another plugin, stops on any failing check (foreman has non-gating checks and `required_ci`) and
knows nothing about `review_bots`. No code is copied from it.

## `scripts/pr-wait.py <pr> <sha> [--interval 60] [--max-minutes N] [--once]`
Read-only: it never comments, pushes, re-runs or merges. Run it in the background; its exit wakes the model. The last stdout
line is JSON `{verdict, pr, sha, checks, bots, waited_minutes, detail}`; short human lines go before it.

| exit | verdict | when |
|---|---|---|
| 0 | ready | every required check passed on `<sha>`, every review bot has reviewed `<sha>`, no conflict, head still `<sha>` |
| 2 | usage | bad arguments, no repo |
| 3 | ci-failed | the latest run of a required check failed (reported at once) |
| 4 | head-moved | the PR head is not `<sha>`. Right after a push GitHub may lag: allow 60 s first |
| 5 | waiting | `--max-minutes` or `--once` ended first; run it again, nothing is lost |
| 6 | conflict | GitHub reports the PR conflicting |
| 7 | closed | merged or closed |
| 8 | ceiling | a bot or missing check after 90 min, a running check 90 min after it started, or a check still queued after 3 h |
| 9 | query-failed | 5 consecutive failed reads |

- **Checks** come from the commit's check runs (paginated, 100 a page) and commit statuses, latest run per name. When a name
  appears in both APIs, take the latest within each API separately and combine them (any failed is failed, else any
  running/pending/queued is that, else passed), keeping their ceiling timers apart and output lists deduplicated by name.
  Names come from `required_ci`; when unset, the checks branch protection requires, else all. For branch protection, an HTTP 403 or 429 that
  is a rate limit (message mentions rate limit, secondary rate or abuse) is a failed read, never "no protection". Any other
  403, and a 404 that isn't "Branch not protected", still falls back to all checks (a non-admin token can't tell), with
  `checks.source: "all"` plus `checks.protection: "unreadable"` and a human line noting that required checks could not be read
  so `ready` covers only the reported ones. Pass = success, neutral, skipped (list the skipped and neutral ones). Failed =
  failure, timed_out, cancelled, action_required, startup_failure, stale. An empty answer, or a required name not reported
  yet, is pending, never green. A failing check that isn't required is listed only. When neither `required_ci` nor readable
  branch protection gives required names (`all` mode only), require the same set of check names, all passed, on two
  consecutive polls at least 30 s apart before `ready`; a failed read between polls clears the stored green poll so the two
  passing polls are truly consecutive; `--once` returns `waiting` unless the state file already holds a matching earlier poll
  that old.
- **Anchor**: when GitHub received `<sha>` — the earliest `created_at` of the commit's check suites
  (`repos/{owner}/{repo}/commits/<sha>/check-suites`, paginated); if there are none, the earliest `created_at`/`started_at`
  among its check runs and statuses; only if there are none at all, the script's own first-seen time. Never use the commit's
  author or committer date (a comment on the previous head could match). Use this same anchor for bot comment comparison,
  the 90-minute ceiling for bots and missing checks (and unknown mergeability), the 3-hour queued ceiling, and
  `waited_minutes`, and persist it in the state file once found. The 90-minute ceiling for a running check counts from when
  that check started (`started_at`, or when first seen running after being queued, falling back to the SHA anchor only if
  neither is known).
- **Bots**: `review_bots` entries match an author login, ignoring case and a `[bot]` suffix.
  - Take the latest check run on `<sha>` per matching name (equal to the bot's normalised name, or starting with it followed
    by a non-alphanumeric character, e.g. `claude-review` for `claude`). Ignore those whose conclusion is `skipped` or
    `neutral`. If any remaining one is queued or running: `pending` regardless of comments. Else if any succeeded: `reviewed`
    (`kind: "check"`, its URL, plus `comment_url` when the bot also has a review/comment on `<sha>`). Else if any remain:
    not reviewed (`status: "failed"`, named in `detail`, waiting until the ceiling).
  - If none remain (no matching check runs, or only `skipped`/`neutral` ones), use the review/comment rule: a bot has
    reviewed `<sha>` when it has a review whose commit is `<sha>`, or a comment (top-level or inline) created or updated after
    the SHA anchor. A short notice about a quota, rate limit, usage limit or trial does not count and is reported as `notice`.
  - Each bot's evidence URL is in the JSON: the model still reads the text. No `review_bots`: say `bots: not configured`.
- **Ceilings** survive a restart: first-seen time, resolved SHA anchor, `running_since`/`seen_queued`, and `all`-mode poll
  state per PR and SHA are kept in `<state dir>/pr-wait/<pr>-<sha>.json`. Entries older than 14 days are pruned.
- A read that fails or doesn't parse is a failed read, never "no checks" or "no comments". Before `ready`, re-read the head.

## SKILL.md
Step 7's polling, hygiene and ceiling bullets and W4.1's check listing are replaced by this command and its exit table; what to
do about a red check (classify, one re-run, root cause) stays. The model still reads every comment. Add the script to the
hooks' known scripts if that is how the others are auto-allowed. README: one paragraph.

## Tests
A new tests/test_pr_wait.py, offline: a fake `gh` on PATH and an injected clock/sleep. Every exit code; superseded failed run
then a passing one; empty checks; page 2; non-required failure; skipped required; branch protection (rate-limit 403/429 as
failed read, other 403 and non-"Branch not protected" 404 as `all` + `protection: "unreadable"` with human warning, "Branch
not protected" 404 without warning); `all`-mode two-poll 30 s stability (including check-set change, non-consecutive pending
reset, and failed-read reset); anchor from paginated check suites and run/status fallback (started an hour after the bot
commented -> ready; comment on the previous head -> still pending; 90 m bot/missing and 3 h queued ceilings anchored and
persisted; running check gets 90 m from start of run); bot check runs (real repo case with multiple `skipped` `claude` runs
beside `success` `claude-review`, `skipped`/`neutral`-only fallback to review/comment, pending/success/failed precedence,
queued/running despite comments, `success` with/without `comment_url`, non-alphanumeric boundary, non-success conclusions as
`failed` until ceiling, re-run superseding failure); bot by review, by comment, stale comment, notice, `claude` vs
`claude[bot]`; ceilings across a restart; lagging head; transient failures that recover. Wire it into run.sh.
