# `batches.py next` and `reconcile`

## Problem
Batch state is only as good as the orchestrator's memory of the prose. In one real project all 8 batches still marked
`released` belonged to PRs that had merged days earlier: `set status=pr` was never run. After a wake or a compaction
the model also has to recompute every bound and the next step from SKILL.md by hand.

## Not a run ledger
The owner declined a run ledger. This adds no history: both commands work on the existing per-batch files.

## Statuses and `booked` stamp
Add `merged` and `closed`, both terminal, both needing `pr`. `set <batch> status=merged pr=<n>` works by hand.
`status_cell`: `PR #<n> merged` / `PR #<n> closed`. Every reader of status (hooks.py, hooks/status.mjs, tables) must
treat them as finished; the band counts `merged` separately. They add no `ended` stamp (that closes the spec clock).

Add stamp kind `checked` (`batches.py stamp <batch> checked`, refused unless status is `merged`) to record that W4.7
`post_merge_check` passed on updated `main`, and `booked` (`batches.py stamp <batch> booked`) to record that W5
bookkeeping covers a finished batch. `booked` is refused unless status is `merged`, `closed` or `parked`. Neither
affects worker time, the spec clock, comment-round detection or the tables.

## `batches.py reconcile [<batch>] [--all] [--dry-run]`
- Scope: the current run's batches; `--all` covers every session of this repo; a batch name covers one.
- Looks only at `released` and `pr` batches. Others are skipped.
- With a recorded `pr`: `gh pr view <n> --json number,state,headRefName,headRefOid`. Otherwise by `branch`:
  `gh pr list --head <branch> --state all --json number,state,createdAt,headRefOid,isCrossRepository`, dropping
  cross-repository PRs and PRs created before the batch name's time.
- Exactly one PR: OPEN -> `pr`, MERGED -> `merged`, CLOSED -> `closed`, and record `pr`. For an open `pr` batch with
  `findings_at` and `findings_sha` set, a different `headRefOid` records `pr_head` and reports `new head <sha>` so
  `next` moves from `wait` back to `verify`. None: leave it, say "no PR".
  More than one: leave it, name them all ("ambiguous"). No branch and no pr: leave it, say so.
- A failed, timed-out or unparsable `gh` call changes nothing for that batch, is named on stderr, and makes the exit
  code 1 after the other batches are done. It is never read as "no PR".
- `gh` runs outside the lock; the write happens under the lock only if `status`, `pr` and `branch` are still what was
  read from the snapshot (otherwise write nothing for that batch and report it as `changed, skipped`).
- Prints one line per looked-at batch: `<batch>  released -> merged  PR #713`, or the reason it was left.
- Idempotent. `--dry-run` writes nothing and says `would`.

## `batches.py next [<batch>]`
Read-only. One line per unfinished batch of the current run: `<batch>  <action>: <why>  | <exact command>`. The decision
is a pure function `next_step(b, limits, now)` with no I/O or clock of its own, returning (action, why, command), so it is
tested state by state. `limits` comes from the config (`spec_review_rounds`, `spec_phase_timeout`, `parallel_worker_timeout`,
`post_merge_check`). It must follow SKILL.md W3.5-W4 exactly; that text is the source of truth.

Supporting timestamps and state transitions (all optional on read so old batch files still load):
- `add-round` stamps `at` (epoch seconds) on the round record.
- `task <batch> add reviewer <id> [replaces=<old id>]` records an optional `replaces` link on a re-dispatched reviewer,
  and `task <batch> done <id>` stamps `done_at` (epoch seconds) on the task; unmarked reviewers whose predecessor has
  `done_at <= added` (or no `done_at`, for old files) share that slot, while overlapping reviewers (`done_at > added`)
  each keep their own slot and single re-dispatch even when both fail before either is replaced.
- `set` stamps `verified_at` when `verified_sha` is set to a new SHA (or first set), refuses a `verified_sha` equal to
  `findings_sha`, clears `findings_sha`/`findings_at`/`pr_report_at`/`pr_head` on a new `verified_sha`, stamps `pr_at`
  when status transitions to `pr` (`reconcile` stamps `pr_at` on `released -> pr` too), stamps `pr_report_at` when
  `status=pr` is set while `findings_at` is set, and sets `pr_head` when `sha=` is set on a `pr` batch with
  `findings_at` and a different SHA.
- `bump <batch> pr_rounds [sha=<head>]` (findings sent back) records `findings_sha` (explicit `sha=<head>` wins, else
  `verified_sha`, else `pr_head`; refused if none is known, telling the caller to pass `sha=<head>`) and `findings_at`,
  clears `verified_sha`, `verified_at`, `pr_report_at` and `pr_head` so `next` waits for a new report or head (and
  setting `status=pr` again does not restore `verified_sha`), and at 5 sends sets `pr_stopped` instead of incrementing
  to 6.

Branches (at least):
  The rejected head can be verified again only after a new report (`set status=pr` again): a check can recover without a commit.
- spec, never sent: finish the launch. Worker working (last clock stamp `sent` or `comment_sent`): wait, or park
  `timed-out` at 0 remaining (`comment-failed` at `parallel_worker_timeout` in a comment round).
- `spec_ready`:
  - A round currently running (live chain/reviewer): wait; a live reviewer with a verdict -> `stop-task`; a reviewer
    live >= 20 minutes without a verdict -> re-dispatch once **per reviewer slot per round**, counting reviewers only
    since `max(spec_ready_time, last_round.at)` so a second round at the same SHA gets its own re-dispatch. With N
    parallel reviewers dispatched together (W3.5 step 2c), `replaces=<old id>` links each replacement to its slot so
    one reviewer's failure never consumes another slot's single re-dispatch (up to N re-dispatches, one per slot; an
    exhausted replacement while another slot is still live or already has a verdict returns `stop-task` instead of
    discarding the sibling; chained, forked, or post-exhaustion retries are refused so re-dispatch can never loop).
    Old unmarked files keep the single-reviewer rule. Once every slot is exhausted with no verdict ->
    `record-failed-round` or `park` `review-failed` / `comment-failed`.
  - Only a round at `sha` recorded after `spec_ready` (and after `comment_sent` when in a comment round) counts as the
    current round — a comment round never reuses the original pass even at the same SHA. Old files without `at` fall back
    to the round-at-sha rule.
  - With no current round (and none running): if an open round already has a reviewer verdict return `record-round`
    (`add-round`), and if its chain finished with no reviewer yet return `dispatch-reviewer` (W3.5 step 2b/2c), resuming
    the round instead of restarting `review`. Otherwise, outside a comment round, if worker time is already >= `spec_phase_timeout`
    park `timed-out` (and already-exhausted `spec_review_rounds` / `failed_rounds` park `no-pass` / `review-failed`)
    rather than starting `review`. Otherwise `review` (pre-checks, then round r).
  - With a current round: pass (`explore=pass`, `crit=imp=0`) -> `set status=passed` (a pass already returned by a round
    is never discarded by the clock); `explore=none` -> park `comment-failed`/`review-failed`/`timed-out`/`no-pass` or
    re-run `review`; not a pass -> `revise`, or park `no-pass` / `timed-out` when bounds are used up. A comment round is
    exempt from `spec_review_rounds` and `spec_phase_timeout` and parks `comment-failed`; this holds even if status is
    still `passed` (never say `checkpoint` or `release` while a comment round is open).
- `stopped`: check timeout (`comment-failed` past `parallel_worker_timeout` in a comment round, else `timed-out` at
  `spec_phase_timeout`), then resume and bump, or park, by stops and `bounces`.
- `passed`: release (auto) or hold for the checkpoint (manual).
- `released`: wait for the report, or `reconcile`.
- `pr`:
  - First, `pr_stopped` (recorded by `bump` at 5) or `pr_rounds >= 6` -> `stop` before the reviewer and verification
    branches, whatever `verified_sha` says, naming any live reviewer in the reason (with `task done`) so it gets stopped.
  - Live W4.2b reviewer: verdict -> `stop-task`; >= 20 minutes without verdict -> re-dispatch once **per PR head**,
    counting failed reviewers added since `verified_at` (old files without `verified_at`: since `pr_at` / `pr` / `ended`
    stamp, else all non-live reviewers without a verdict). A re-dispatched PR reviewer that also passes 20 minutes with
    no verdict (or two failed reviewers at that head) -> `stop`: leave the PR open with a note and list it in the run
    report. Otherwise wait.
  - Otherwise, if `verified_sha` is unset (or matches `findings_sha`): while `findings_at` is set with neither a new
    report (`pr_report_at >= findings_at`) nor a new head (`pr_head != findings_sha`), `wait` (or `check-worker` with
    `reconcile` when no worker is live or `parallel_worker_timeout` has elapsed); else `verify`. When `verified_sha` is
    set and no reviewer is live, resume the W4.2b round: one failed reviewer with no verdict -> `redispatch` once; a
    verdict already in -> `finish-pr` (the deviation spec round when W4.2b needs one, W4.3 surface check, then W4.5/W4.6, else W4.4 findings); else `audit`.
- `merged`, `closed`, `parked`: once stamped `booked`, return `done` and omit from the multi-batch listing. Otherwise
  stop any live worker/reviewer/chain (`stop-task`) first; then for `merged` when `post_merge_check` is configured and
  `checked` is not stamped, return `post-merge-check` (`batches.py stamp <batch> checked`); otherwise `bookkeep`
  (`batches.py stamp <batch> booked`, noting for `closed` to keep rows `ready` by replacing `done` with `append` notes).
A state the table does not cover prints `unclear` with the reason. Never guess, and never print a command that merges.
Unless `FOREMAN_SESSION` already resolves to the target session (or, in `hooks.py` compaction re-orientation,
`CLAUDE_ENV_FILE` exported the session id), every suggested `batches.py` command appends `--session <id>` in the
trailing position accepted by both `batches.py` and `script_allow`; any suggested
`hooks.py` command (which always acts on the invoking session and has no `--session` option) is omitted when the
resolved session is not the invoking one (or when several live runs and no `FOREMAN_SESSION` make that a guess), keeping the action and noting in the reason that it must be run from session
`<id>`.

## SKILL.md and README.md
Same PR, no duplicate rules: "on every wake" in the clock section, the compaction re-orientation text in hooks.py and W4/W5
call `next`; after each merge and before `run-end`, run `reconcile`. W3.5 step 4 documents `replaces=<old id>` on
reviewer re-dispatch. W5 may start when every wave batch's `next` is `bookkeep`, `done`, a `stop` leaving a PR open for
the human (W4.2b, W4.4), a PR left open after an undrivable W4.3 surface check, or a W6-stuck `released` batch; W5
stamps `booked` only for `merged`, `closed` and `parked` batches (while running `hooks.py forget <batch>` for each wave
batch) and lists batches left open in the run report. Remove prose that `next` now computes.
README.md updates the scripts table row for `batches.py`, the compaction sentence, and the tables bullet for `next`,
`reconcile` (reads GitHub through `gh`, writes only the batch files, never a run history), `merged`/`closed`, and `booked`.
hooks.py's verb list and permission shape for batches.py must accept the two verbs, for the orchestrator only.

## Tests
tests/test_batches.py: every `next_step` branch (including `bookkeep` -> `done` via `booked`, open comment round on a
batch whose status is still `passed`, comment round at the same SHA not reusing the original pass + old-file fallback,
`spec_ready` at/over `spec_phase_timeout` parking before review while keeping an already-returned pass, per-round
reviewer re-dispatch at the same SHA, parallel reviewer per-slot re-dispatch via `replaces=<old id>` without endless
re-dispatch + legacy unmarked single-reviewer invariance, W4.2b per-head second-timeout `stop` + old-file fallback,
`bump pr_rounds` clearing `verified_sha` without `set status=pr` restoring it, `pr_rounds >= 6` stopping before
reviewer/verify branches and naming any live reviewer, and W5 mixed-wave readiness with open PRs/stuck released +
SKILL.md wording); `stamp <batch> booked` refusals and invariance on worker time, spec clock, comment-round detection
and tables; reconcile with a fake `gh` on PATH for open/merged/closed/none/several/cross-repo/older PR/exit 1/bad
JSON/timeout, `--dry-run`, `--all`, idempotence, and a status, `pr` or `branch` that changed meanwhile (`changed,
skipped`).
tests/test_status.mjs and test_hooks.py for the two statuses and verbs.
