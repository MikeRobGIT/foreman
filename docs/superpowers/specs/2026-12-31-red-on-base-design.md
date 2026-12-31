# red-on-base: prove a bug fix's test fails on the old code

## Problem
SKILL.md asks for red -> green, and nothing checks the red. A test written after the fix can pass on the old code too.

## Config (one map, optional)
    regression_test:
      run: pnpm --filter web exec vitest run --reporter=json --outputFile={out} {files}
      format: jest-json      # or junit
      paths: "**/*.test.ts, **/*.test.tsx"   # comma-separated gitignore-style globs
      overlay: "**/*.snap"   # optional comma-separated gitignore-style globs of extra support files to overlay on base
      timeout: 15            # minutes per side
Read from the MAIN checkout's config, as review.sh does: a config planted in a worktree must not pick a command.

## `scripts/red-on-base.py <base>` (run in the PR's checkout)
1. Strip inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`,
   `GIT_COMMON_DIR`, and `GIT_NAMESPACE` from the environment of every git, setup, and test command the script runs.
   Refuse (exit 2) outside a repo or with uncommitted changes to tracked files (except `worktree_env_files`).
2. `mb` = merge-base of `<base>` and HEAD. Test files = files added, modified, renamed, or type-changed in `mb..HEAD` matching `paths`
   (a deleted test file never counts as a changed test).
   Support files = other files added, modified, renamed, or type-changed in `mb..HEAD` that sit under a directory named
   `__snapshots__`, `__fixtures__`, `__mocks__`, `fixtures` or `testdata`, or match `overlay`. Support files that HEAD deleted,
   and the old path of a renamed support file (when not recreated at HEAD), are removed from the scratch worktree on base so a
   test about their absence does not falsely reproduce. Support files are overlaid/removed only, never passed in `{files}`, and
   do not count as a test file for `no-test`.
3. Run `run` at HEAD in this checkout. `{files}` = shell-quoted ABSOLUTE paths in the checkout being run, `{out}` = a result
   file outside the repo. Exit status of the runner is ignored; the result file is what counts.
4. A scratch worktree, detached at `mb`, in a fresh temp directory; run `worktree_setup` (`{worktree}`) there; remove deleted and
   renamed-old support files without following symlinks (walking ancestors with `lstat`, stopping if an ancestor is a symlink or
   non-directory, and pruning emptied real ancestor directories); overlay HEAD's versions of the test files and support files onto
   it; run the same command. Before creating, unlinking, or writing a destination, walk its ancestors below the scratch root and
   unlink any symlink or regular file (never following a symlink's target) so real directories are created; remove any existing
   file, symlink, or directory at the destination without following symlinks; write regular files through HEAD's checkout filters
   (`git cat-file --filters HEAD:<path>` in the HEAD worktree, so LFS/smudge/eol filters apply) while preserving HEAD's git mode
   (executable bits, symlinks recreated as symlinks from raw blob targets, submodules kept as gitlinks/checkouts rather than
   written as text files). The scratch worktree is always removed (also on error, timeout, TERM/INT), and only the one this run
   created; signals (`SIGTERM`/`SIGINT`) are ignored during cleanup so a first signal arriving during cleanup cannot abort it,
   and original signal handlers are restored in a nested `finally`.
5. Match results by (repo-relative file, full test name). When multiple records share the same key, any failure makes the key
   failed, and a key only counts as passed when every record of that key passed (a passed + skipped mix at HEAD does not count as
   passed at HEAD; if that key fails on base it is listed in `unmatched`).

| verdict | when | exit |
|---|---|---|
| reproduced | at least one test passes at HEAD and fails at base (takes precedence over base load/suite failures and unmatched base failures elsewhere, which are still named in output and JSON) | 0 |
| no-test | no changed test file | 1 |
| fails-on-head | any of these tests fails, or any suite fails to load or has a suite-level failure, at HEAD | 1 |
| passes-on-base | everything loaded with no suite-level failure, no test fails at base, and at least one HEAD-passing test passed at base | 1 |
| inconclusive | not configured or invalid config type; setup failed; overlay/filesystem error; no readable result; timeout; no test passed at HEAD (all skipped, mixed passed+skipped only, or zero tests); or, when no test reproduces: base had only load/suite failures, a test failed at base without passing at HEAD (skipped, mixed passed+skipped, or missing at HEAD; those tests are named in output and JSON `unmatched`), or no HEAD-passing test passed at base (all missing or skipped) | 3 |

A file that fails to load or has a suite-level failure (jest-json: a failed suite with no failed assertion results, whether
`assertionResults` is empty or non-empty with all assertions passing/skipped such as an `afterAll` or teardown error;
junit: a suite-level `<error>`, a `<testsuite>` whose `errors` count exceeds its testcase `<error>` elements even beside
passing `<testcase>`s, or a `<testcase>` with an `<error>` whose message contains `collection failure`, as pytest writes
for collection/import errors — a `<testcase><error>` without that is still a failing test) is never proof: a test importing
something the fix adds fails to load on any old code, and a teardown failure is not an assertion failure. At HEAD it is
`fails-on-head` naming the suite; on base it is never proof and is listed in `unloadable`. A skipped test is never proof.
If one test reproduces, a load/suite failure or an unmatched base failure (a test that failed on base while skipped or
missing at HEAD) elsewhere does not undo it; both are still named in the output and JSON (`unloadable` and `unmatched`).
Print each proving test with the first line of its base failure (plus any unmatched base failures, unloadable/failed suites,
and overlaid/removed support files), so a reader can see whether it failed for the right reason, and end with one JSON line
`{verdict, base, head, tests, unloadable, unmatched}`. Wrong config types, setup failures, and overlay/filesystem errors must
end as `inconclusive` (exit 3) with the JSON line and a reason, never a traceback with exit 1.

## SKILL.md
Bug-fix rows only (the PR title's type is `fix`): serial step 5 after the commit and before pushing, and the worker contract's gate step. Exit 0:
quote the proving test in the PR body. Exit 1: fix the test, don't push. Exit 3: say in the PR body that it is unproven and
why. W4 re-runs it on the verified head for a `fix` PR. Feature and behaviour-preserving rows never run it. Add the key to the
bindings table, templates/foreman.config.md (commented out) and README. No hook enforces it in this version; say so.

## Tests
A new tests/test_red_on_base.py, offline, with temp git repos and a tiny fake runner script that writes both formats: every row
of the table, load failure + real proof together, suite-level/teardown failures beside passing assertions in jest-json and
junit (both `<error>` elements and `errors` counts above testcase errors: `fails-on-head` at HEAD naming the suite; on base
never proof and listed alone or alongside a real proof), `reproduced` alongside unmatched base failures (skipped or missing
at HEAD) keeping `reproduced` while naming them in output and JSON `unmatched`, skipped, renamed file, paths with
spaces/brackets/parentheses (Next.js routes), dirty tree, worktree removed after success, failure, timeout and SIGTERM, main
checkout config used from a worktree, support-directory and `overlay` glob overlaying (not in `{files}`, not counted for
`no-test`, printed), safe overlaying against base symlinked directories, file/dir ancestor replacements (leaving outside files
untouched), and git-mode preservation for HEAD symlinks, executables, and submodules, zero/all-skipped at HEAD,
all-skipped/missing at base, and base-failing tests that were skipped or missing at HEAD as inconclusive, pytest junit
collection failure vs runtime `<testcase><error>`, deleted and renamed-old support file removal without following symlinks
(with deleted test files still `no-test`), duplicate `(file, full_name)` passed+skipped mix at HEAD listed in `unmatched` on
base failure, stripping inherited `GIT_*` env vars in both the script and test git helper, checkout-filter overlaying (smudge
and `eol=crlf`), first `SIGTERM`/`SIGINT` arriving during cleanup without aborting cleanup, wrong config types and
overlay/filesystem errors ending as `inconclusive` (exit 3) with JSON and no traceback, and zombie-aware polling when verifying
a killed runner's child is gone.
Wire it into tests/run.sh (including W4.2 applying `red-on-base.py` to every parallel `fix` PR outside the spec-phase
conditional).
