#!/usr/bin/env python3
"""foreman's batch state for the parallel spec phase: one JSON file per batch, written only by the orchestrator.

  batches.py set <batch> key=value...                  create the file on first use; set the keys
  batches.py note <batch> minors|questions|park_note <file>   the field becomes the file's non-empty lines
  batches.py bump <batch> pr_rounds [sha=<head>] | bounces   add one
  batches.py stamp <batch> sent|comment_sent|spec_ready|stopped|checked|booked
  batches.py task <batch> add <kind> <id> [replaces=<old id>] | verdict <id> | done <id>
  batches.py add-round <batch> r=<n> sha=<sha> entry=<n> [fallthrough=<adapter:why,...>] explore=<pass|revise|none>
                       crit=<n> imp=<n> minor=<n>
  batches.py show [<batch>] [--json]
  batches.py next [<batch>]                            print the next step for each unfinished batch (read-only)
  batches.py reconcile [<batch>] [--all] [--dry-run]   sync released/pr batches against GitHub via gh
  batches.py table checkpoint <wave>                   print the W3.6 table and stamp it
  batches.py table report                              print the W6 spec-phase table and stamp it
Every command takes `--session <id>`. Exit 0 = done, 1 = refused (one line on stderr), 2 = usage.

Files: <state dir>/batches/<session>/state/<batch>.json in every state.state_dirs(main) entry (hooks.py forget
never reaches them); reads take the newest copy. Session: --session, else $FOREMAN_SESSION, else the most
recently touched live run marker, else `nosession`; an id hooks.py aliased to the run it continues (a session
moved to the background, forked or resumed under a new id) resolves to that run's id. Run scope: with a live run
marker, `show` and the tables see only batches named at or after the marker's `started` minute.
"""
import contextlib
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cfg  # noqa: E402
import state  # noqa: E402

RUN_TTL = 48 * 3600
NAME = re.compile(r'[A-Za-z0-9_-]+')   # these validators take fullmatch: `^…$` with match lets a final newline in
SHA = re.compile(r'[0-9a-f]{7,40}')
TOKEN = re.compile(r'[A-Za-z0-9_.,/:@+-]+')
PATHS = re.compile(r'[A-Za-z0-9_.,/:@+()\[\]-]+')   # TOKEN plus the brackets and parens of Next.js routes
TASK_ID = re.compile(r'[A-Za-z0-9_.:@-]+')
INT = re.compile(r'0|[1-9][0-9]*')
STATUSES = ('spec', 'review', 'passed', 'released', 'pr', 'merged', 'closed', 'parked')
TERMINAL = ('parked', 'merged', 'closed')
REASONS = {
    'open-question': 'open question', 'no-pass': 'no pass in {n} rounds', 'timed-out': 'spec phase timed out',
    'spec-incomplete': 'spec incomplete', 'bounces': 'spec incomplete after 2 bounces',
    'review-failed': 'review could not run', 'worker-stuck': 'worker stuck',
    'not-released': 'not released by the human', 'scope-conflict': 'scope conflict',
    'release-unrecorded': 'release could not be recorded', 'stopped-by-human': 'stopped by the human',
    'comment-failed': 'comment round failed',
}
FIELDS = {
    'status': lambda v: v in STATUSES,
    'reason': lambda v: v in REASONS,
    'rows': TOKEN.fullmatch, 'owned': PATHS.fullmatch, 'branch': TOKEN.fullmatch, 'spec': PATHS.fullmatch,
    'worktree': lambda v: PATHS.fullmatch(v) and v.startswith('/'),
    'fork_base': SHA.fullmatch, 'sha': SHA.fullmatch, 'reviewed_sha': SHA.fullmatch, 'released_sha': SHA.fullmatch,
    'verified_sha': SHA.fullmatch,
    'pr': lambda v: INT.fullmatch(v) and v != '0',
    'reviewer_model': PATHS.fullmatch,
}
COUNTERS = ('pr_rounds', 'bounces')
TEXTS = ('minors', 'questions', 'park_note')
STAMPS = ('sent', 'comment_sent', 'spec_ready', 'stopped', 'checked', 'booked')
KINDS = ('worker', 'timer', 'chain', 'reviewer')
WHYS = ('error', 'quota', 'reads-repo', 'timeout', 'missing')


class Fail(Exception):
    """A refusal: exit 1 with the message on stderr."""


class Usage(Exception):
    """A malformed command: exit 2."""


def batch_time(batch):
    """Epoch seconds of a `YYYYMMDD-HHMM-...` batch name (local time), or 0 for an undated name (hooks.py uses this copy)."""
    m = re.match(r'^(\d{8}-\d{4})-', batch)
    try:
        return time.mktime(time.strptime(m.group(1), '%Y%m%d-%H%M')) if m else 0
    except ValueError:
        return 0


def wave_of(batch):
    return batch[:-1]


def same_sha(a, b):
    """Two SHAs name the same commit: equal, or one abbreviates the other (both at least 7 hex digits)."""
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


def rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


class Store:
    """One session's batch files across the repo's state dirs."""

    def __init__(self, main, dirs, sid):
        self.main, self.dirs, self.sid = main, dirs, sid

    def path(self, d, name):
        return os.path.join(d, 'batches', self.sid, 'state', name)

    def read(self, name):
        """The newest copy of `name` across the dirs, or None. A copy that isn't JSON is refused, untouched."""
        best = None
        for d in self.dirs:
            p = self.path(d, name)
            if os.path.isfile(p):
                t = os.stat(p).st_mtime_ns
                if best is None or t > best[0]:
                    best = (t, p)
        if best is None:
            return None
        try:
            with open(best[1], encoding='utf-8') as f:
                return json.load(f)
        except ValueError:
            raise Fail(f'corrupt batch state: {best[1]}')
        except OSError as e:
            raise Fail(f'unreadable batch state: {best[1]} ({e.strerror})')

    def write(self, name, data):
        """Every dir's temp file first, then each moved into place. A dir that fails after the first was replaced
        is named on stderr and the call still succeeds, so a retry never applies a change twice."""
        text = json.dumps(data, indent=1, sort_keys=True)
        temps = []
        try:
            for d in self.dirs:
                p = self.path(d, name)
                fd, tmp = tempfile.mkstemp(dir=state.ensure(os.path.dirname(p)), suffix='.tmp')
                temps.append((tmp, p))
                with os.fdopen(fd, 'w') as f:
                    f.write(text)
        except OSError as e:
            for tmp, _ in temps:
                rm(tmp)
            raise Fail(f'could not write batch state: {e}')
        for i, (tmp, p) in enumerate(temps):
            try:
                os.replace(tmp, p)
            except OSError as e:
                for t, _ in temps[i:]:
                    rm(t)
                if i == 0:
                    raise Fail(f'could not write batch state: {e}')
                print(f'batches.py: {name} not written in {os.path.dirname(p)} ({e.strerror}); readers use the '
                      'newest copy', file=sys.stderr)
                return

    @contextlib.contextmanager
    def lock(self):
        d = state.ensure(os.path.join(self.dirs[0], 'batches', self.sid, 'state'))
        with open(os.path.join(d, '.lock'), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def started(self):
        """The live run marker's `started` for this session, floored to the minute, or None."""
        best = None
        for d in self.dirs:
            m = state.read_json(os.path.join(d, 'runs', self.sid + '.json'))
            if isinstance(m, dict) and time.time() - float(m.get('touched', 0)) < RUN_TTL:
                if best is None or float(m.get('touched', 0)) > float(best.get('touched', 0)):
                    best = m
        if best is None:
            return None
        s = float(best.get('started', 0))
        return s - s % 60

    def batch_names(self):
        """Every valid batch name in this session across the dirs, sorted (reads no batch files)."""
        names = set()
        for d in self.dirs:
            for p in glob.glob(os.path.join(glob.escape(self.path(d, '')), '*.json')):
                n = os.path.basename(p)[:-len('.json')]
                if NAME.fullmatch(n):
                    names.add(n)
        return sorted(names)

    def batches(self):
        """Every batch of the current run (the whole session with no live run marker), by name."""
        since = self.started()
        out = []
        for n in self.batch_names():
            if since is None or batch_time(n) >= since:
                b = self.read(n + '.json')
                if isinstance(b, dict):
                    out.append(b)
        return out


def all_stores(main, dirs):
    """One Store per session that has batch state in any dir of this repo, sorted by session id."""
    sids = set()
    for d in dirs:
        for p in glob.glob(os.path.join(glob.escape(d), 'batches', '*', 'state')):
            sid = os.path.basename(os.path.dirname(p))
            if os.path.isdir(p) and NAME.fullmatch(sid):
                sids.add(sid)
    return [Store(main, dirs, sid) for sid in sorted(sids)]


def canonical(dirs, sid):
    """The session whose run `sid` belongs to: the `alias` of hooks.py's `runs/<sid>.json` = {alias, touched} when
    `sid` continues an earlier session, else `sid`. One step: an alias never names another alias. hooks.py uses it."""
    if not NAME.fullmatch(sid or ''):
        return sid
    for d in dirs:
        m = state.read_json(os.path.join(d, 'runs', sid + '.json'))
        if isinstance(m, dict):
            a = m.get('alias')
            return a if isinstance(a, str) and NAME.fullmatch(a) else sid
    return sid


def live_runs(dirs):
    live = []
    for d in dirs:
        for p in glob.glob(os.path.join(glob.escape(d), 'runs', '*.json')):
            m = state.read_json(p)
            if isinstance(m, dict) and 'alias' not in m and time.time() - float(m.get('touched', 0)) < RUN_TTL:
                live.append((float(m.get('touched', 0)), os.path.basename(p)[:-len('.json')]))
    live.sort(reverse=True)
    return live


def default_session(dirs):
    """The session a bare command (no --session, no FOREMAN_SESSION) resolves to."""
    live = live_runs(dirs)
    if not live:
        return 'nosession'
    sid = live[0][1]
    return canonical(dirs, sid) if NAME.fullmatch(sid) else sid


def invoking_session(dirs):
    """The invoking process's canonical session: FOREMAN_SESSION, else the only live run. None when that's a guess."""
    sid = os.environ.get('FOREMAN_SESSION')
    if sid:
        return canonical(dirs, sid) if NAME.fullmatch(sid) else sid
    return default_session(dirs) if len({s for _, s in live_runs(dirs)}) <= 1 else None


def session_id(dirs, given):
    sid = given or os.environ.get('FOREMAN_SESSION')
    if not sid:
        live = live_runs(dirs)
        if not live:
            return 'nosession'
        sid = live[0][1]
        if len({s for _, s in live}) > 1:
            print(f'batches.py: {len({s for _, s in live})} live runs; using session {sid}, the most recently touched '
                  '(pass --session <id> to pick another)', file=sys.stderr)
    if not NAME.fullmatch(sid):
        raise Usage(f'bad session id: {sid}')
    return canonical(dirs, sid)


def open_store(given):
    main = state.main_checkout(os.getcwd())
    if not main or not cfg.config_path(main, use_env=False):
        raise Fail('no state dir: run batches.py inside a repo with a foreman config')
    dirs = state.state_dirs(main)
    return Store(main, dirs, session_id(dirs, given))


def new_batch(name):
    return {'batch': name, 'pr_rounds': 0, 'bounces': 0, 'stamps': [], 'tasks': [], 'rounds': []}


def pairs(args, allowed):
    out = {}
    for a in args:
        k, eq, v = a.partition('=')
        if not eq or k not in allowed:
            raise Fail(f'unknown key: {k}')
        if not v or not allowed[k](v):
            raise Fail(f'bad value for {k}: {v}')
        out[k] = v
    if not out:
        raise Usage('no key=value given')
    return out


def stamp(b, kind):
    b.setdefault('stamps', []).append([kind, time.time()])


def update(store, name, change):
    """Read-modify-write one batch under the lock; `change(b)` edits the record (new on first use)."""
    if not NAME.fullmatch(name):
        raise Usage(f'bad batch name: {name}')
    with store.lock():
        b = store.read(name + '.json') or new_batch(name)
        change(b)
        store.write(name + '.json', b)


def cmd_set(store, name, args):
    kv = pairs(args, FIELDS)

    def change(b):
        # The same head can be verified again once the worker has reported: a red or missing check can recover without a commit.
        if ('verified_sha' in kv and same_sha(kv['verified_sha'], b.get('findings_sha'))
                and float(b.get('pr_report_at') or 0) < float(b.get('findings_at') or 0)):
            raise Fail(f"verified_sha {kv['verified_sha'][:9]} is the head that had findings; wait for a new head or for "
                       "the worker's new report (set status=pr pr=<n>)")
        before, reviewed, prev_vsha = b.get('status'), b.get('reviewed_sha'), b.get('verified_sha')
        b.update({k: int(v) if k == 'pr' else v for k, v in kv.items()})
        st = b.get('status')
        if 'status' in kv:
            if st == 'passed' and 'reviewed_sha' not in kv:
                raise Fail('status=passed needs reviewed_sha=<sha> in the same call')
            if st == 'released' and not same_sha(b.get('released_sha'), b.get('reviewed_sha')):
                raise Fail(f"status=released needs released_sha equal to reviewed_sha ({b.get('reviewed_sha') or 'unset'})")
            if st == 'parked' and not b.get('reason'):
                raise Fail('status=parked needs reason=<reason>')
            if st == 'pr' and 'pr' not in kv:
                raise Fail('status=pr needs pr=<n> in the same call')
            if st in ('merged', 'closed') and not b.get('pr'):
                raise Fail(f'status={st} needs pr=<n>')
        if 'reviewed_sha' in kv:
            if kv.get('status') != 'passed':
                raise Fail('reviewed_sha=<sha> goes with status=passed in the same call')
            last = (b.get('rounds') or [{}])[-1].get('sha')
            if not same_sha(last, kv['reviewed_sha']):
                raise Fail("status=passed needs reviewed_sha equal to the last round's sha; the last round is at "
                           f"{last or '(none)'}")
            if st != before or not same_sha(reviewed, kv['reviewed_sha']) or in_comment_round(b):
                stamp(b, 'passed')
        if 'status' in kv:
            if st != before and st in ('released', 'parked'):
                stamp(b, 'ended')
            if st != before and st == 'pr':
                b['pr_at'] = time.time()
            if st == 'pr' and b.get('findings_at') is not None:
                b['pr_report_at'] = time.time()
        if 'sha' in kv and st == 'pr' and b.get('findings_at') is not None and not same_sha(kv['sha'], b.get('findings_sha')):
            b['pr_head'] = kv['sha']
        if 'verified_sha' in kv:
            if not same_sha(prev_vsha, kv['verified_sha']) or 'verified_at' not in b:
                b['verified_at'] = time.time()
            for k in ('findings_sha', 'findings_at', 'pr_report_at', 'pr_head'):
                b.pop(k, None)
        if b.get('reason') and st != 'parked':
            raise Fail('reason=<reason> goes with status=parked only')
    update(store, name, change)


def cmd_note(store, name, field, path):
    if field not in TEXTS:
        raise Usage(f'note takes one of {", ".join(TEXTS)}')
    try:
        with open(path, encoding='utf-8') as f:
            lines = [l.rstrip() for l in f.read().splitlines() if l.strip()]
    except OSError as e:
        raise Fail(f'cannot read {path}: {e.strerror}')
    update(store, name, lambda b: b.__setitem__(field, lines))


def cmd_bump(store, name, args):
    if not args or args[0] not in COUNTERS:
        raise Usage('bump takes `pr_rounds [sha=<head>]` or `bounces`')
    field, extra = args[0], args[1:]
    explicit_sha = None
    if extra:
        if field != 'pr_rounds' or len(extra) != 1 or not extra[0].startswith('sha='):
            raise Usage('bump takes `pr_rounds [sha=<head>]` or `bounces`')
        explicit_sha = extra[0][len('sha='):]
        if not explicit_sha or not SHA.fullmatch(explicit_sha):
            raise Fail(f'bad value for sha: {explicit_sha}')
    capped = []

    def change(b):
        cur = int(b.get(field, 0))
        if field == 'pr_rounds' and cur >= 5:
            b['pr_stopped'] = True
            capped.append(cur)
            return
        if field == 'pr_rounds':
            head = explicit_sha or b.get('verified_sha') or b.get('pr_head')
            if not head:
                raise Fail('bump pr_rounds needs a head SHA (no verified_sha or pr_head recorded); pass sha=<head>')
            b[field] = cur + 1
            b['findings_sha'] = head
            b['findings_at'] = time.time()
            for k in ('verified_sha', 'verified_at', 'pr_report_at', 'pr_head'):
                b.pop(k, None)
        else:
            b[field] = cur + 1
    update(store, name, change)
    if capped:
        print(f'{name}: PR fix-round cap reached ({capped[0]} sends); do not send a 6th fix — leave the PR open (W4.4)')


def cmd_stamp(store, name, kind):
    if kind not in STAMPS:
        raise Usage(f'stamp takes one of {", ".join(STAMPS)}')

    def change(b):
        if kind == 'comment_sent' and b.get('status') != 'passed':
            raise Fail(f"stamp comment_sent needs status=passed ({b.get('status') or 'spec'})")
        if kind == 'checked' and b.get('status') != 'merged':
            raise Fail(f"stamp checked needs status=merged ({b.get('status') or 'spec'})")
        if kind == 'booked' and b.get('status') not in TERMINAL:
            raise Fail(f"stamp booked needs status=merged, closed or parked ({b.get('status') or 'spec'})")
        stamp(b, kind)
        if kind == 'comment_sent':
            b['status'] = 'review'
            b.pop('reviewed_sha', None)
    update(store, name, change)


def cmd_task(store, name, args):
    if args[:1] == ['add'] and len(args) in (3, 4) and args[1] in KINDS and TASK_ID.fullmatch(args[2]):
        replaces = None
        if len(args) == 4:
            if args[1] != 'reviewer' or not args[3].startswith('replaces='):
                raise Usage(f'task takes `add <{"|".join(KINDS)}> <id> [replaces=<old id>]`, `verdict <id>` or `done <id>`')
            replaces = args[3][len('replaces='):]
            if not replaces or not TASK_ID.fullmatch(replaces):
                raise Fail(f'bad value for replaces: {replaces}')

        def change(b):
            tasks = b.setdefault('tasks', [])
            if replaces is not None:
                if replaces == args[2]:
                    raise Fail(f'task {args[2]} cannot replace itself')
                if not any(t.get('kind') == 'reviewer' and t.get('id') == replaces for t in tasks):
                    raise Fail(f'no reviewer task {replaces} in {name}')
            if not any(t['id'] == args[2] and t['kind'] == args[1] and t['live'] for t in tasks):
                entry = {'kind': args[1], 'id': args[2], 'added': time.time(), 'verdict': False, 'live': True}
                if replaces is not None:
                    entry['replaces'] = replaces
                tasks.append(entry)
    elif len(args) == 2 and args[0] in ('verdict', 'done'):
        def change(b):
            hits = [t for t in b.get('tasks', []) if t['id'] == args[1]]
            if not hits:
                raise Fail(f'no task {args[1]} in {name}')
            if args[0] == 'verdict':
                hits[-1]['verdict'] = True
            else:
                now = time.time()
                for t in hits:
                    if t.get('live') or t.get('done_at') is None:
                        t['done_at'] = now
                    t['live'] = False
    else:
        raise Usage(f'task takes `add <{"|".join(KINDS)}> <id> [replaces=<old id>]`, `verdict <id>` or `done <id>`')
    update(store, name, change)


def fallthrough_ok(v):
    return all(re.fullmatch(r'[A-Za-z0-9_-]+:(' + '|'.join(WHYS) + r')', x) for x in v.split(','))


ROUND = {'r': lambda v: INT.fullmatch(v) and v != '0', 'sha': SHA.fullmatch, 'entry': INT.fullmatch,
         'fallthrough': fallthrough_ok, 'explore': lambda v: v in ('pass', 'revise', 'none'),
         'crit': INT.fullmatch, 'imp': INT.fullmatch, 'minor': INT.fullmatch}


def cmd_add_round(store, name, args):
    kv = pairs(args, ROUND)
    missing = [k for k in ROUND if k != 'fallthrough' and k not in kv]
    if missing:
        raise Fail('add-round needs ' + ', '.join(f'{k}=' for k in missing))
    r = {k: int(v) if k in ('r', 'entry', 'crit', 'imp', 'minor') else v for k, v in kv.items() if k != 'fallthrough'}
    r['fallthrough'] = kv['fallthrough'].split(',') if 'fallthrough' in kv else []
    r['at'] = time.time()
    update(store, name, lambda b: b.setdefault('rounds', []).append(r))


def worker_time(b, now):
    """Seconds the worker spent in the spec phase: each `spec_ready` or `stopped` minus the `sent` before it, plus
    now minus an open `sent`; an interval opened by `comment_sent` doesn't count, and `ended` closes any."""
    total, opened = 0.0, None
    for kind, t in b.get('stamps', []):
        if kind == 'sent':
            opened = t
        elif kind == 'comment_sent':
            opened = None
        elif kind in ('spec_ready', 'stopped', 'ended'):
            if opened is not None:
                total += t - opened
            opened = None
    if opened is not None:
        total += now - opened
    return int(total)


def settings(store):
    """(the reviewer chain, the 1-based position of its first entry eligible in spec mode or None, spec_phase_timeout)."""
    conf = cfg.load(store.main, use_env=False)
    chain = cfg.chain(store.main, use_env=False)
    first = next((i for i, e in enumerate(chain, 1) if spec_eligible(*e)), None)
    timeout = conf.get('spec_phase_timeout') or cfg.DEFAULTS['spec_phase_timeout']
    return chain, first, int(timeout)


def spec_eligible(use, model, _effort):
    """True when review.sh --spec would run this entry: its adapter carries `# foreman: reads-repo` and, for
    `custom`, its command uses both {prompt_file} and {base} (custom.sh falls through otherwise)."""
    path = os.path.join(HERE, '..', 'reviewers', f'{use}.sh')
    if not NAME.fullmatch(use or '') or not os.path.isfile(path):
        return False
    with open(path, encoding='utf-8') as f:
        if not re.search(r'^# foreman: reads-repo', f.read(), re.M):
            return False
    return use != 'custom' or ('{prompt_file}' in model and '{base}' in model)


def degraded(b, first):
    """'yes' when the last round's review wasn't the chain's first spec-eligible entry (or none landed, or no
    entry is eligible), 'no' when it was, '' before any round."""
    if first is None:
        return 'yes'
    rounds = b.get('rounds') or []
    if not rounds:
        return ''
    return 'no' if rounds[-1].get('entry') == first else 'yes'


def computed(b, conf, now):
    _, first, timeout = conf
    wt = worker_time(b, now)
    return dict(b, degraded=degraded(b, first), worker_time=wt, remaining=max(0, timeout * 60 - wt))


def cmd_show(store, args):
    as_json = '--json' in args
    names = [a for a in args if a != '--json']
    if len(names) > 1:
        raise Usage('show takes at most one batch')
    if names:
        b = store.read(names[0] + '.json') if NAME.fullmatch(names[0]) else None
        if b is None:
            raise Fail(f'no batch {names[0]} in session {store.sid}')
        out = computed(b, settings(store), time.time())
        if as_json:
            print(json.dumps(out, indent=1, sort_keys=True))
        else:
            for k in sorted(out):
                print(f'{k}: {json.dumps(out[k]) if isinstance(out[k], (list, dict)) else out[k]}')
        return
    conf, now = settings(store), time.time()
    out = [computed(b, conf, now) for b in store.batches()]
    if as_json:
        print(json.dumps(out, indent=1, sort_keys=True))
    else:
        for b in out:
            live = ' '.join(f"{t['kind']}:{t['id']}" for t in b.get('tasks', []) if t.get('live'))
            print(f"{b['batch']}  {status_cell(b)}  rounds {len(b.get('rounds') or [])}  "
                  f"remaining {b['remaining'] // 60}m  live tasks: {live or 'none'}")


# ---- next --------------------------------------------------------------------------------------------------------

REVIEWER_TIMEOUT = 20 * 60


def _bcmd(*parts, session=None):
    tail = ('--session', session) if session else ()
    return f'python3 {HERE}/batches.py ' + ' '.join((*parts, *tail))


bcmd = _bcmd


def hcmd(*parts):
    return f'python3 {HERE}/hooks.py ' + ' '.join(parts)


def in_comment_round(b):
    """True while a `comment_sent` stamp has not yet been closed by a later `passed` or `ended` stamp."""
    last = None
    for k, _ in b.get('stamps') or []:
        if k in ('comment_sent', 'passed', 'ended'):
            last = k
    return last == 'comment_sent'


def last_stamp_time(b, kind):
    ts = [t for k, t in b.get('stamps') or [] if k == kind]
    return float(ts[-1]) if ts else None


def is_booked(b):
    return any(k == 'booked' for k, _ in b.get('stamps') or [])


def is_checked(b):
    return any(k == 'checked' for k, _ in b.get('stamps') or [])


def round_for_current(last_round, sha, spec_ready_time, comment_sent_time):
    """True when `last_round` is a completed round for the current `spec_ready` at `sha`.
    Old batch files without `at` on rounds fall back to the round-at-sha rule."""
    if not last_round or not same_sha(last_round.get('sha'), sha):
        return False
    rat = last_round.get('at')
    if rat is not None:
        rat = float(rat)
        if comment_sent_time is not None and rat <= comment_sent_time:
            return False
        if spec_ready_time and rat < spec_ready_time:
            return False
    return True


def reviewer_slots(round_reviewers):
    """Group a round's reviewer tasks into slots so parallel reviewers (W3.5 step 2c) each get their own single
    re-dispatch, while sequential retries without `replaces` (or legacy tasks without `done_at`) share a slot."""
    by_id = {t['id']: t for t in round_reviewers if t.get('id')}
    explicit_targets = {t['replaces'] for t in round_reviewers if t.get('replaces') in by_id}
    slots, root_of = {}, {}
    for t in round_reviewers:
        root_key = None
        if t.get('replaces'):
            cur, seen = t, {id(t)}
            while cur.get('replaces') and cur['replaces'] in by_id:
                nxt = by_id[cur['replaces']]
                if id(nxt) in root_of:
                    root_key = root_of[id(nxt)]
                    break
                if id(nxt) in seen:
                    break
                seen.add(id(nxt))
                cur = nxt
            if root_key is None:
                root_key = id(cur)
        elif id(t) in slots:
            root_key = id(t)
        else:
            t_added = float(t.get('added', 0))
            for skey, members in slots.items():
                if len(members) != 1:
                    continue
                u = members[0]
                if u.get('live') or u.get('verdict') or u.get('replaces'):
                    continue
                if u.get('done_at') is None:
                    if u.get('id') in explicit_targets:
                        continue
                elif float(u['done_at']) > t_added:
                    continue
                root_key = skey
                break
            if root_key is None:
                root_key = id(t)
        root_of[id(t)] = root_key
        slots.setdefault(root_key, []).append(t)
    unreplaced_failed_roots, exhausted_failed_slots = [], []
    for members in slots.values():
        if any(x.get('verdict') for x in members) or any(x.get('live') for x in members):
            continue
        if len(members) == 1 and not members[0].get('replaces'):
            unreplaced_failed_roots.append(members[0])
        else:
            exhausted_failed_slots.append(members)
    return slots, root_of, unreplaced_failed_roots, exhausted_failed_slots


def added_after_exhausted(t, exhausted_failed_slots):
    t_added = float(t.get('added', 0))
    return any(float(x.get('added', 0)) <= t_added
               for sl in exhausted_failed_slots
               for i, x in enumerate(sl) if i > 0 or x.get('replaces'))


def can_redispatch_reviewer(t, slots, root_of, exhausted_failed_slots):
    if t.get('replaces'):
        return False
    if len(slots.get(root_of.get(id(t)), [t])) > 1:
        return False
    return not added_after_exhausted(t, exhausted_failed_slots)


def pr_reviewer_since(b):
    """Epoch cutoff for W4.2b failed PR reviewers on the current PR head.
    Old batch files without `verified_at` fall back to when the batch became `pr` (or `ended`), else 0."""
    if b.get('verified_sha') and b.get('verified_at') is not None:
        return float(b['verified_at'])
    if b.get('pr_at') is not None:
        return float(b['pr_at'])
    for kind in ('pr', 'ended'):
        t = last_stamp_time(b, kind)
        if t is not None:
            return t
    return 0.0


def _omit_hooks_cmd(step, session):
    """Drop any hooks.py command when asking about another session: hooks.py always acts on the invoking session."""
    action, why, cmd = step
    if cmd.startswith(hcmd()):
        return (action, f'{why}; must be run from session {session}', '')
    return step


def next_step(b, limits, now, session=None, same_session=False):
    """Pure decision for one batch (no I/O, no clock): returns (action, why, command). Never returns a merge command."""
    step = _next_step(b, limits, now, session=session)
    if session and not same_session:
        return _omit_hooks_cmd(step, session)
    return step


def _next_step(b, limits, now, session=None):
    def bcmd(*parts):
        return _bcmd(*parts, session=session)
    name = b['batch']
    st = b.get('status') or 'spec'
    tasks = b.get('tasks') or []
    live_tasks = [t for t in tasks if t.get('live')]
    live_workers = [t for t in live_tasks if t.get('kind') == 'worker']
    live_chains = [t for t in live_tasks if t.get('kind') == 'chain']
    live_reviewers = [t for t in live_tasks if t.get('kind') == 'reviewer']
    if st in TERMINAL:
        if is_booked(b):
            return ('done', status_cell(b), '')
        if live_workers:
            ids = ', '.join(t['id'] for t in live_workers)
            return ('stop-task', f'{status_cell(b)}; stop live worker ({ids}) with hooks.py stopping, TaskStop, '
                    'and task done', hcmd('stopping', name))
        live_other = live_reviewers + live_chains
        if live_other:
            t = live_other[0]
            return ('stop-task', f"{status_cell(b)}; TaskStop live {t['kind']} {t['id']} and mark done",
                    bcmd('task', name, 'done', t['id']))
        if st == 'merged' and limits.get('post_merge_check') and not is_checked(b):
            pmc = limits['post_merge_check']
            what = f'`{pmc}`' if isinstance(pmc, str) else 'post_merge_check'
            return ('post-merge-check', f'{status_cell(b)}; run post_merge_check ({what}) on updated main '
                    'and stamp checked when it passes (W4.7)', bcmd('stamp', name, 'checked'))
        if st == 'closed':
            return ('bookkeep', f'{status_cell(b)}; W5 bookkeeping not recorded — closed without merging, keep rows '
                    'ready (replace done with append notes; after the bookkeeping PR that covers it is open)',
                    bcmd('stamp', name, 'booked'))
        return ('bookkeep', f'{status_cell(b)}; W5 bookkeeping not recorded '
                '(after the bookkeeping PR that covers it is open)', bcmd('stamp', name, 'booked'))
    if st not in STATUSES:
        return ('unclear', f'unknown status: {st}', '')
    max_rounds = int(limits.get('spec_review_rounds', 3))
    spec_timeout = int(limits.get('spec_phase_timeout', 60))
    worker_timeout = int(limits.get('parallel_worker_timeout', 90))
    auto = bool(limits.get('auto', False))
    rounds = b.get('rounds') or []
    counted = [r for r in rounds if r.get('explore') != 'none']
    failed_rounds = [r for r in rounds if r.get('explore') == 'none']

    comment = in_comment_round(b)
    if st in ('spec', 'review') or (st == 'passed' and comment):
        clock = [(k, float(t)) for k, t in b.get('stamps') or []
                 if k in ('sent', 'comment_sent', 'spec_ready', 'stopped')]
        if not clock:
            if st == 'spec' and not b.get('sha') and not rounds and not live_chains and not live_reviewers:
                return ('launch', 'never sent; finish launch (worker task, stamp sent, background timer)',
                        bcmd('stamp', name, 'sent'))
            if st == 'review' and not b.get('sha') and not live_chains and not live_reviewers:
                return ('unclear', 'status=review with no stamps, sha, or live tasks', '')
            last_kind, last_time = 'spec_ready', 0.0
        else:
            last_kind, last_time = clock[-1]

        if last_kind in ('sent', 'comment_sent'):
            if comment:
                cs_time = last_stamp_time(b, 'comment_sent') or last_time
                rem = max(0, worker_timeout * 60 - int(now - cs_time))
                if rem == 0:
                    return ('park', f'comment round timed out after {worker_timeout}m (W3.6)',
                            bcmd('set', name, 'status=parked', 'reason=comment-failed'))
                return ('wait', f'worker in comment round ({minutes(rem)} left)', '')
            rem = max(0, spec_timeout * 60 - worker_time(b, now))
            if rem == 0:
                return ('park', f'spec phase timed out ({spec_timeout}m worker time used; W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=timed-out'))
            return ('wait', f'worker working ({minutes(rem)} left)', '')

        if last_kind == 'stopped':
            if comment:
                cs_time = last_stamp_time(b, 'comment_sent') or last_time
                if now - cs_time >= worker_timeout * 60:
                    return ('park', f'comment round timed out after {worker_timeout}m (W3.6)',
                            bcmd('set', name, 'status=parked', 'reason=comment-failed'))
            elif worker_time(b, now) >= spec_timeout * 60:
                return ('park', f'spec phase timed out ({spec_timeout}m worker time used; W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=timed-out'))
            stopped_count = sum(1 for k, _ in clock if k == 'stopped')
            bounces = int(b.get('bounces', 0))
            if stopped_count >= 2:
                reason = 'comment-failed' if comment else 'spec-incomplete'
                return ('park', 'second stop without SPEC READY (W3.5)',
                        bcmd('set', name, 'status=parked', f'reason={reason}'))
            if bounces >= 2:
                reason = 'comment-failed' if comment else 'bounces'
                return ('park', f'stopped with {bounces} bounces already used (W3.5)',
                        bcmd('set', name, 'status=parked', f'reason={reason}'))
            return ('resume', f'stopped without SPEC READY (bounces {bounces}/2); resume worker, bump bounces, '
                    'stamp sent (or park stopped-by-human if user stopped it)', bcmd('bump', name, 'bounces'))

        # last_kind == 'spec_ready'
        sha = b.get('sha')
        if not sha:
            return ('unclear', 'spec_ready stamped without sha', '')
        cs_time = last_stamp_time(b, 'comment_sent') if comment else None
        last_round_at = max((float(r['at']) for r in rounds if r.get('at') is not None), default=0.0)
        round_since = max(last_time, last_round_at)
        round_chains = [x for x in tasks if x.get('kind') == 'chain' and float(x.get('added', 0)) >= round_since]
        round_reviewers = [x for x in tasks if x.get('kind') == 'reviewer' and float(x.get('added', 0)) >= round_since]
        passed_since = [x for x in round_reviewers if x.get('verdict')]
        slots, root_of, unreplaced_failed, exhausted_slots = reviewer_slots(round_reviewers)
        retryable_failed = [u for u in unreplaced_failed if not added_after_exhausted(u, exhausted_slots)]
        for t in live_reviewers:
            if t.get('verdict'):
                return ('stop-task', f"reviewer {t['id']} has a verdict; TaskStop it and mark done",
                        bcmd('task', name, 'done', t['id']))
        for t in live_reviewers:
            age = now - float(t.get('added', now))
            if age >= REVIEWER_TIMEOUT:
                if can_redispatch_reviewer(t, slots, root_of, exhausted_slots):
                    return ('redispatch', f"reviewer {t['id']} live {minutes(age)} without verdict; TaskStop, "
                            f"mark done, re-dispatch once with replaces={t['id']} (W3.5)",
                            bcmd('task', name, 'done', t['id']))
                other_viable = len(live_reviewers) > 1 or bool(passed_since) or bool(retryable_failed)
                if other_viable:
                    return ('stop-task', f"re-dispatched reviewer {t['id']} live {minutes(age)} without verdict "
                            '(retry used); TaskStop and mark done, do not re-dispatch (W3.5)',
                            bcmd('task', name, 'done', t['id']))
                if comment:
                    return ('park', f"re-dispatched reviewer {t['id']} timed out in comment round (W3.6)",
                            bcmd('set', name, 'status=parked', 'reason=comment-failed'))
                if len(failed_rounds) >= 1:
                    return ('park', f"re-dispatched reviewer {t['id']} timed out (2nd round with no verdict; W3.5)",
                            bcmd('set', name, 'status=parked', 'reason=review-failed'))
                return ('record-failed-round', f"re-dispatched reviewer {t['id']} timed out; TaskStop, mark done, "
                        'record no-verdict round (does not count)',
                        bcmd('add-round', name, f'r={len(rounds) + 1}', f'sha={sha}', 'entry=0',
                             'explore=none', 'crit=0', 'imp=0', 'minor=0'))
        last_round = rounds[-1] if rounds else None
        has_current_round = round_for_current(last_round, sha, last_time, cs_time)
        round_open = ((not has_current_round and (not rounds or rounds[-1].get('at') is not None or last_time > 0))
                      or (has_current_round and last_round.get('explore') == 'none'
                          and last_round.get('at') is not None))
        if round_open and retryable_failed:
            u = retryable_failed[0]
            return ('redispatch', f"reviewer {u['id']} produced no verdict; re-dispatch once with "
                    f"replaces={u['id']} (W3.5)", '')
        if live_chains or live_reviewers:
            desc = ', '.join(f"{t['kind']}:{t['id']}" for t in live_chains + live_reviewers)
            return ('wait', f'round still running ({desc})', '')

        if round_open and exhausted_slots and not retryable_failed and not passed_since:
            if comment:
                return ('park', 're-dispatched reviewer produced no verdict in comment round (W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=comment-failed'))
            if len(failed_rounds) >= 1:
                return ('park', 're-dispatched reviewer produced no verdict (2nd round with no verdict; W3.5)',
                        bcmd('set', name, 'status=parked', 'reason=review-failed'))
            return ('record-failed-round', 're-dispatched reviewer produced no verdict; record no-verdict round '
                    '(does not count)',
                    bcmd('add-round', name, f'r={len(rounds) + 1}', f'sha={sha}', 'entry=0',
                         'explore=none', 'crit=0', 'imp=0', 'minor=0'))
        if round_open and passed_since:
            return ('record-round', f'round {len(rounds) + 1} reviewer verdict in at {sha[:9]}; '
                    'record the round with add-round (W3.5)', '')
        if round_open and round_chains and not round_reviewers:
            return ('dispatch-reviewer', f'round {len(rounds) + 1} chain done at {sha[:9]}; '
                    'dispatch the read-only reviewer (W3.5 step 2b/2c)', '')
        if not has_current_round:
            if not comment:
                if worker_time(b, now) >= spec_timeout * 60:
                    return ('park', f'spec phase timed out ({spec_timeout}m worker time used; W3.6)',
                            bcmd('set', name, 'status=parked', 'reason=timed-out'))
                if len(failed_rounds) >= 2:
                    return ('park', f'{len(failed_rounds)} rounds produced no verdict (limit 1; W3.5)',
                            bcmd('set', name, 'status=parked', 'reason=review-failed'))
                if len(counted) >= max_rounds:
                    return ('park', f'no pass in {len(counted)}/{max_rounds} rounds (W3.5/W3.6)',
                            bcmd('set', name, 'status=parked', 'reason=no-pass'))
            return ('review', f'spec_ready at {sha[:9]} with no round yet; run W3.5 pre-checks, then round '
                    f'{len(rounds) + 1}', bcmd('set', name, 'status=review'))

        exp = last_round.get('explore')
        if exp == 'none':
            if comment:
                return ('park', 'comment round produced no verdict (W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=comment-failed'))
            if len(failed_rounds) >= 2:
                return ('park', f'{len(failed_rounds)} rounds produced no verdict (limit 1; W3.5)',
                        bcmd('set', name, 'status=parked', 'reason=review-failed'))
            if worker_time(b, now) >= spec_timeout * 60:
                return ('park', f'spec phase timed out ({spec_timeout}m worker time used; W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=timed-out'))
            if len(counted) >= max_rounds:
                return ('park', f'no pass in {len(counted)}/{max_rounds} rounds (W3.5/W3.6)',
                        bcmd('set', name, 'status=parked', 'reason=no-pass'))
            return ('review', f"round {last_round.get('r')} produced no verdict (does not count); run round "
                    f'{len(rounds) + 1} at {sha[:9]}', bcmd('set', name, 'status=review'))
        if exp not in ('pass', 'revise'):
            return ('unclear', f'unexpected round explore value: {exp}', '')
        crit, imp = int(last_round.get('crit', 0)), int(last_round.get('imp', 0))
        if exp == 'pass' and crit == 0 and imp == 0:
            return ('pass', f"round {last_round.get('r')} passed at {sha[:9]} (record minors/questions notes if any)",
                    bcmd('set', name, 'status=passed', f'reviewed_sha={sha}'))
        if comment:
            return ('park', f"comment round {last_round.get('r')} did not pass (explore={exp}, crit={crit}, imp={imp})",
                    bcmd('set', name, 'status=parked', 'reason=comment-failed'))
        if len(counted) >= max_rounds:
            return ('park', f'no pass in {len(counted)}/{max_rounds} rounds (W3.5/W3.6)',
                    bcmd('set', name, 'status=parked', 'reason=no-pass'))
        if worker_time(b, now) >= spec_timeout * 60:
            return ('park', f'spec phase timed out ({spec_timeout}m worker time used; W3.6)',
                    bcmd('set', name, 'status=parked', 'reason=timed-out'))
        return ('revise', f"round {last_round.get('r')} did not pass (crit={crit}, imp={imp}); send findings to "
                'worker, stamp sent, arm timer', bcmd('stamp', name, 'sent'))

    if st == 'passed':
        rsha = b.get('reviewed_sha')
        if not rsha:
            return ('unclear', 'status=passed without reviewed_sha', '')
        if auto:
            return ('release', f'passed at {rsha[:9]} (--auto-merge); release, send approval, set status=released',
                    hcmd('release', name, rsha))
        return ('checkpoint', f'passed at {rsha[:9]} (manual); hold until wave {wave_of(name)} is ready for checkpoint',
                bcmd('table', 'checkpoint', wave_of(name)))

    if st == 'released':
        workers = [t for t in tasks if t.get('kind') == 'worker']
        rel_time = last_stamp_time(b, 'ended')
        if workers and not any(t.get('live') for t in workers):
            return ('reconcile', 'released with no live worker; reconcile PR state', bcmd('reconcile', name))
        if rel_time is not None and now - rel_time >= worker_timeout * 60:
            return ('reconcile', f'released {minutes(now - rel_time)} ago (>= {worker_timeout}m silence limit); '
                    'reconcile PR state or check if worker is stuck', bcmd('reconcile', name))
        return ('wait', 'released; wait for worker report, or reconcile if PR is already open',
                bcmd('reconcile', name))

    if st == 'pr':
        pr = b.get('pr')
        if not pr:
            return ('unclear', 'status=pr without pr number', '')
        pr_rounds = int(b.get('pr_rounds', 0))
        if b.get('pr_stopped') or pr_rounds >= 6:
            if live_reviewers:
                ids = ', '.join(t['id'] for t in live_reviewers)
                return ('stop', f'PR #{pr} reached fix-round cap ({pr_rounds} rounds); TaskStop live reviewer '
                        f'({ids}) and mark done; leave open for human (W4.4)',
                        bcmd('task', name, 'done', live_reviewers[0]['id']))
            return ('stop', f'PR #{pr} reached fix-round cap ({pr_rounds} rounds); leave open for human (W4.4)', '')
        for t in live_reviewers:
            if t.get('verdict'):
                return ('stop-task', f"PR #{pr} reviewer {t['id']} has a verdict; TaskStop it and mark done",
                        bcmd('task', name, 'done', t['id']))
        since = pr_reviewer_since(b)
        prior_failed = [x for x in tasks if x.get('kind') == 'reviewer' and not x.get('live')
                        and not x.get('verdict') and float(x.get('added', 0)) >= since]
        for t in live_reviewers:
            age = now - float(t.get('added', now))
            if age >= REVIEWER_TIMEOUT:
                if not prior_failed:
                    return ('redispatch', f"PR #{pr} W4.2b reviewer {t['id']} live {minutes(age)} without verdict; "
                            'TaskStop, mark done, re-dispatch once (W4.2b)', bcmd('task', name, 'done', t['id']))
                return ('stop', f"PR #{pr} re-dispatched W4.2b reviewer {t['id']} live {minutes(age)} without verdict; "
                        'TaskStop it, mark done, leave PR open with a note and list it in the run report (W4.2b)',
                        bcmd('task', name, 'done', t['id']))
        if live_reviewers:
            desc = ', '.join(f"reviewer:{t['id']}" for t in live_reviewers)
            return ('wait', f'PR #{pr} W4.2b reviewer still running ({desc})', '')
        vsha = b.get('verified_sha')
        if vsha and same_sha(vsha, b.get('findings_sha')):
            vsha = None
        if not vsha:
            findings_at = b.get('findings_at')
            findings_sha = b.get('findings_sha')
            pr_report_at = b.get('pr_report_at')
            pr_head = b.get('pr_head')
            got_new_report = pr_report_at is not None and findings_at is not None and float(pr_report_at) >= float(findings_at)
            got_new_head = bool(pr_head and (not findings_sha or not same_sha(pr_head, findings_sha)))
            if findings_at is not None and not got_new_report and not got_new_head:
                workers = [t for t in tasks if t.get('kind') == 'worker']
                if workers and not any(t.get('live') for t in workers):
                    return ('check-worker', f'PR #{pr} findings sent (round {pr_rounds}) with no live worker; '
                            'launch or resume worker (W4.4) or reconcile PR state', bcmd('reconcile', name))
                elapsed = max(0.0, now - float(findings_at))
                rem = max(0, worker_timeout * 60 - int(elapsed))
                if rem == 0:
                    return ('check-worker', f'PR #{pr} findings sent {minutes(elapsed)} ago (>= {worker_timeout}m '
                            'parallel_worker_timeout); check on the worker or reconcile PR state', bcmd('reconcile', name))
                head_note = f' for {findings_sha[:9]}' if findings_sha else ''
                return ('wait', f'PR #{pr} findings sent{head_note} (round {pr_rounds}); wait for worker report '
                        f'or new head ({minutes(rem)} left)', '')
            return ('verify', f'PR #{pr} head not verified yet; check CI, bots, threads and mergeStateStatus (W4.1), '
                    'then set verified_sha',
                    f'gh pr view {pr} --json headRefOid,mergeStateStatus,statusCheckRollup')
        passed_reviewers = [x for x in tasks if x.get('kind') == 'reviewer' and x.get('verdict')
                            and float(x.get('added', 0)) >= since]
        if len(prior_failed) >= 2 and not passed_reviewers:
            return ('stop', f'PR #{pr} W4.2b reviewer failed twice at {vsha[:9]}; leave PR open with a note and list '
                    'it in the run report (W4.2b)', '')
        if len(prior_failed) == 1 and not passed_reviewers:
            return ('redispatch', f"PR #{pr} W4.2b reviewer {prior_failed[0]['id']} produced no verdict at {vsha[:9]}; "
                    're-dispatch once (W4.2b)', '')
        if passed_reviewers:
            next_phase = 'W4.6 merge and reconcile' if auto else 'W4.5 human approval'
            return ('finish-pr', f'PR #{pr} W4.2b verdict in at {vsha[:9]}; if clean, run the spec round first when an '
                    'accepted deviation adds a file outside the outline or changes acceptance (W4.2b), then W4.3 surface '
                    f'check, then {next_phase} (else W4.4 findings)', '')
        if auto:
            return ('audit', f'PR #{pr} verified at {vsha[:9]}; run W4.2 diff audit, W4.2b verifier, W4.3 surface '
                    'check, then W4.6 merge and reconcile', '')
        return ('audit', f'PR #{pr} verified at {vsha[:9]}; run W4.2 diff audit, W4.2b spec reviewer, W4.3 surface '
                'check, then W4.5 human approval', '')

    return ('unclear', f'unhandled status: {st}', '')


def next_limits(store):
    """Limits dict from config plus `auto` from the newest live run marker of this session."""
    conf = cfg.load(store.main, use_env=False)
    best = None
    for d in store.dirs:
        m = state.read_json(os.path.join(d, 'runs', store.sid + '.json'))
        if isinstance(m, dict) and 'alias' not in m and time.time() - float(m.get('touched', 0)) < RUN_TTL:
            if best is None or float(m.get('touched', 0)) > float(best.get('touched', 0)):
                best = m
    auto = bool(best) and bool({'loop', '--auto-merge'} & set(str(best.get('args') or '').split()))
    pmc = conf.get('post_merge_check') or conf.get('gate')   # the documented default
    return {
        'spec_review_rounds': int(conf.get('spec_review_rounds') or cfg.DEFAULTS['spec_review_rounds']),
        'spec_phase_timeout': int(conf.get('spec_phase_timeout') or cfg.DEFAULTS['spec_phase_timeout']),
        'parallel_worker_timeout': int(conf.get('parallel_worker_timeout') or cfg.DEFAULTS['parallel_worker_timeout']),
        'post_merge_check': pmc if isinstance(pmc, str) and pmc.strip() else '',
        'auto': auto,
    }


def format_next(name, action, why, cmd):
    return f'{name}  {action}: {why}' + (f'  | {cmd}' if cmd else '')


def cmd_next(store, args):
    if len(args) > 1 or any(a.startswith('-') for a in args):
        raise Usage('next takes at most one batch')
    limits, now = next_limits(store), time.time()
    env_sid = os.environ.get('FOREMAN_SESSION')
    env_canon = canonical(store.dirs, env_sid) if env_sid and NAME.fullmatch(env_sid) else None
    session = None if env_canon == store.sid else store.sid
    same_session = store.sid == invoking_session(store.dirs)

    def decide(b):
        step = next_step(b, limits, now, session=session, same_session=True)
        return step if same_session else _omit_hooks_cmd(step, store.sid)

    if args:
        if not NAME.fullmatch(args[0]):
            raise Usage(f'bad batch name: {args[0]}')
        b = store.read(args[0] + '.json')
        if b is None:
            raise Fail(f'no batch {args[0]} in session {store.sid}')
        print(format_next(b['batch'], *decide(b)))
        return
    for b in store.batches():
        step = decide(b)
        if step[0] == 'done':
            continue
        print(format_next(b['batch'], *step))


# ---- reconcile ---------------------------------------------------------------------------------------------------

GH_TIMEOUT = 20
PR_STATE = {'OPEN': 'pr', 'MERGED': 'merged', 'CLOSED': 'closed'}


def parse_iso(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def gh_timeout():
    raw = os.environ.get('FOREMAN_GH_TIMEOUT')
    try:
        v = float(raw) if raw else GH_TIMEOUT
        return v if v > 0 else GH_TIMEOUT
    except ValueError:
        return GH_TIMEOUT


def gh_json(cwd, argv):
    """Run `gh <argv>` in `cwd` and parse stdout as JSON; raise Fail on any error or timeout."""
    try:
        p = subprocess.run(['gh', *argv], cwd=cwd, capture_output=True, text=True, timeout=gh_timeout())
    except subprocess.TimeoutExpired:
        raise Fail(f'gh {argv[0]} {argv[1]} timed out')
    except OSError as e:
        raise Fail(f'could not run gh: {e}')
    if p.returncode != 0:
        err = (p.stderr or p.stdout or '').strip().splitlines()
        raise Fail(f'gh exited {p.returncode}' + (f': {err[0][:120]}' if err else ''))
    try:
        return json.loads(p.stdout)
    except ValueError as e:
        raise Fail(f'bad gh JSON: {e}')


def pr_number(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def reconcile_one(store, b, dry_run):
    """Reconcile one `released` or `pr` batch against GitHub. Runs `gh` outside the lock; writes under it."""
    name, old_status, old_pr, old_branch = b['batch'], b.get('status'), b.get('pr'), b.get('branch')
    if old_pr:
        data = gh_json(store.main, ['pr', 'view', str(old_pr), '--json', 'number,state,headRefName,headRefOid'])
        if not isinstance(data, dict):
            raise Fail('unexpected gh pr view JSON')
        new_status = PR_STATE.get(str(data.get('state', '')).upper())
        num = pr_number(data.get('number'))
        head_oid = data.get('headRefOid')
        if not new_status or not num:
            raise Fail('unexpected gh pr view JSON')
    elif old_branch:
        data = gh_json(store.main, ['pr', 'list', '--head', str(old_branch), '--state', 'all', '--json',
                                    'number,state,createdAt,headRefOid,isCrossRepository'])
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise Fail('unexpected gh pr list JSON')
        bt = batch_time(name)
        kept = []
        for p in data:
            if p.get('isCrossRepository'):
                continue
            if bt > 0:
                ts = parse_iso(p.get('createdAt'))
                if ts is None:
                    raise Fail('bad createdAt in gh pr list JSON')
                if ts < bt:
                    continue
            kept.append(p)
        if not kept:
            print(f'{name}  left: no PR')
            return
        if len(kept) > 1:
            nums = ', '.join(f"PR #{p.get('number')}" for p in kept)
            print(f'{name}  left: ambiguous ({nums})')
            return
        new_status = PR_STATE.get(str(kept[0].get('state', '')).upper())
        num = pr_number(kept[0].get('number'))
        head_oid = kept[0].get('headRefOid')
        if not new_status or not num:
            raise Fail('unexpected gh pr list JSON')
    else:
        print(f'{name}  left: no branch or pr')
        return
    new_head = (old_status == new_status == 'pr' and old_pr == num
                and b.get('findings_at') is not None and bool(b.get('findings_sha'))
                and isinstance(head_oid, str) and bool(SHA.fullmatch(head_oid))
                and not same_sha(head_oid, b.get('findings_sha'))
                and not same_sha(head_oid, b.get('pr_head')))
    if old_status == new_status and old_pr == num and not new_head:
        print(f'{name}  unchanged  PR #{num}')
        return
    if dry_run:
        if new_head:
            print(f'{name}  would: new head {head_oid[:9]}  PR #{num}')
        else:
            print(f'{name}  would: {old_status} -> {new_status}  PR #{num}')
        return
    with store.lock():
        cur = store.read(name + '.json')
        if not isinstance(cur, dict):
            print(f'{name}  changed, skipped (missing)')
            return
        diffs = []
        if cur.get('status') != old_status:
            diffs.append(f"status {old_status} -> {cur.get('status')}")
        if cur.get('pr') != old_pr:
            diffs.append(f"pr {old_pr} -> {cur.get('pr')}")
        if cur.get('branch') != old_branch:
            diffs.append(f"branch {old_branch} -> {cur.get('branch')}")
        if diffs:
            print(f"{name}  changed, skipped ({', '.join(diffs)})")
            return
        if new_head:
            if cur.get('findings_at') != b.get('findings_at') or same_sha(head_oid, cur.get('findings_sha')):
                print(f'{name}  changed, skipped (findings changed)')
                return
            cur['pr_head'] = head_oid
            store.write(name + '.json', cur)
            print(f'{name}  new head {head_oid[:9]}  PR #{num}')
            return
        if cur.get('status') != 'pr' and new_status == 'pr':
            cur['pr_at'] = time.time()
        cur['status'] = new_status
        cur['pr'] = num
        store.write(name + '.json', cur)
    print(f'{name}  {old_status} -> {new_status}  PR #{num}')


def cmd_reconcile(store, args):
    all_flag = False
    dry_run = False
    names = []
    for a in args:
        if a == '--all':
            all_flag = True
        elif a == '--dry-run':
            dry_run = True
        elif a.startswith('-'):
            raise Usage(f'unknown option for reconcile: {a}')
        else:
            names.append(a)
    if len(names) > 1 or (all_flag and names):
        raise Usage('reconcile takes at most one batch, or --all')
    had_error = False
    if names:
        if not NAME.fullmatch(names[0]):
            raise Usage(f'bad batch name: {names[0]}')
        b = store.read(names[0] + '.json')
        if b is None:
            raise Fail(f'no batch {names[0]} in session {store.sid}')
        targets = [(store, b)]
    elif all_flag:
        targets = []
        for s in all_stores(store.main, store.dirs):
            for n in s.batch_names():
                try:
                    b = s.read(n + '.json')
                except Fail as e:
                    print(f'batches.py: reconcile {n} (session {s.sid}): {e}', file=sys.stderr)
                    had_error = True
                    continue
                if not isinstance(b, dict) or not b.get('batch'):
                    print(f'batches.py: reconcile {n} (session {s.sid}): corrupt batch state', file=sys.stderr)
                    had_error = True
                    continue
                targets.append((s, b))
    else:
        targets = [(store, b) for b in store.batches()]
    for s, b in targets:
        if b.get('status') not in ('released', 'pr'):
            continue
        try:
            reconcile_one(s, b, dry_run)
        except Fail as e:
            print(f"batches.py: reconcile {b['batch']}: {e}", file=sys.stderr)
            had_error = True
    return 1 if had_error else 0


# ---- tables ------------------------------------------------------------------------------------------------------

def status_cell(b):
    st = b.get('status') or 'spec'
    if st == 'parked':
        return 'parked: ' + REASONS.get(b.get('reason'), b.get('reason') or '?').format(n=len(b.get('rounds') or []))
    if st == 'pr':
        return f"PR #{b.get('pr')}"
    if st in ('merged', 'closed'):
        return f"PR #{b.get('pr')} {st}"
    return st


def text_cell(b, field):
    items = [l.replace('|', '\\|') for l in b.get(field) or []]
    if not items:
        return '—'
    out = '; '.join(items[:3])
    return out + (f"; +{len(items) - 3} more (batches.py show {b['batch']})" if len(items) > 3 else '')


def reviewer_label(chain, entry):
    if not entry:
        return 'none'
    if entry > len(chain):
        return f'#{entry}'
    use, model, _ = chain[entry - 1]
    return f'{use} {model}'.strip() if use != 'custom' else 'custom'


def minutes(seconds):
    m = int(seconds // 60)
    return f'{m // 60}h{m % 60:02d}m' if m >= 60 else f'{m}m'


def wall_clock(b):
    sent = [t for k, t in b.get('stamps', []) if k == 'sent']
    ended = [t for k, t in b.get('stamps', []) if k == 'ended']
    return minutes(ended[-1] - sent[0]) if sent and ended else '—'


def table(head, rows):
    lines = ['| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head)]
    lines += ['| ' + ' | '.join(r) + ' |' for r in rows]
    return '\n'.join(lines)


def table_id(text):
    return hashlib.sha1(text.encode()).hexdigest()[:8]


def render_checkpoint(store, wave, batches):
    """(text, id) of the W3.6 table for the wave's batches. No cell depends on the clock."""
    chain, first, _ = settings(store)
    rows = []
    for b in batches:
        rounds = b.get('rounds') or []
        last = rounds[-1] if rounds else None
        rev = '—'
        if last:
            rev = reviewer_label(chain, last.get('entry')) + (' ⚠ degraded' if degraded(b, first) == 'yes' else '')
        rows.append([b['batch'], (b.get('rows') or '—').replace(',', ', '), b.get('spec') or '—', str(len(rounds)),
                     rev, last.get('explore') if last else '—', text_cell(b, 'minors'), text_cell(b, 'questions'),
                     status_cell(b)])
    body = table(['batch', 'rows', 'spec', 'rounds', 'chain reviewer', 'read-only verdict', 'Minor findings',
                  'open questions', 'status'], rows)
    tid = table_id(body)
    return f'foreman checkpoint {wave} {tid}\n{body}', tid


def render_report(store, batches):
    """(text, id) of the W6 spec-phase table for the given batches."""
    chain, first, _ = settings(store)
    rows = []
    for b in batches:
        rounds = b.get('rounds') or []
        landed = '—'
        if rounds:
            last = rounds[-1]
            if not last.get('entry'):
                landed = 'no cross-model review'
            else:
                landed = reviewer_label(chain, last['entry'])
                if last.get('fallthrough'):
                    landed += ' (after ' + ', '.join(last['fallthrough']) + ')'
        rows.append([b['batch'], wall_clock(b), str(len(rounds)), landed, degraded(b, first) or '—',
                     b.get('reviewer_model') or '—', status_cell(b),
                     str(b.get('pr_rounds', 0)) if b.get('pr') else '—'])
    body = table(['batch', 'spec wall-clock', 'rounds', 'reviewer', 'degraded', 'reviewer model', 'status',
                  'rounds after the PR'], rows)
    tid = table_id(body)
    return f'foreman report {store.sid} {tid}\n{body}', tid


def cmd_table(store, args):
    if args[:1] == ['checkpoint'] and len(args) == 2 and NAME.fullmatch(args[1]):
        wave = args[1]
        with store.lock():
            bs = [b for b in store.batches() if wave_of(b['batch']) == wave]
            if not bs:
                raise Fail(f'no batches in wave {wave} (session {store.sid})')
            text, tid = render_checkpoint(store, wave, bs)
            store.write(f'{wave}.shown', {'at': time.time(), 'id': tid, 'text': text})
    elif args == ['report']:
        with store.lock():
            text, tid = render_report(store, store.batches())
            store.write('report.shown', {'at': time.time(), 'id': tid, 'text': text})
    else:
        raise Usage('table takes `checkpoint <wave>` or `report`')
    print(text)


# ---- CLI ---------------------------------------------------------------------------------------------------------

def run(argv):
    args = list(argv)
    given = None
    if '--session' in args:
        i = args.index('--session')
        if i + 1 >= len(args):
            raise Usage('--session needs an id')
        given = args[i + 1]
        del args[i:i + 2]
    if not args:
        raise Usage('no command')
    cmd, rest = args[0], args[1:]
    if cmd not in ('set', 'note', 'bump', 'stamp', 'task', 'add-round', 'show', 'next', 'reconcile', 'table'):
        raise Usage(f'unknown command: {cmd}')
    if cmd not in ('show', 'next', 'reconcile', 'table') and not rest:
        raise Usage(f'{cmd} needs a batch')
    store = open_store(given)
    if cmd == 'show':
        return cmd_show(store, rest)
    if cmd == 'next':
        return cmd_next(store, rest)
    if cmd == 'reconcile':
        return cmd_reconcile(store, rest)
    if cmd == 'table':
        return cmd_table(store, rest)
    name, more = rest[0], rest[1:]
    if not NAME.fullmatch(name):
        raise Usage(f'bad batch name: {name}')
    if cmd == 'set':
        return cmd_set(store, name, more)
    if cmd == 'add-round':
        return cmd_add_round(store, name, more)
    if cmd == 'task':
        return cmd_task(store, name, more)
    if cmd == 'bump':
        return cmd_bump(store, name, more)
    if len(more) != (2 if cmd == 'note' else 1):
        raise Usage(f'{cmd} takes {"a field and a file" if cmd == "note" else "one argument"}')
    return {'note': cmd_note, 'stamp': cmd_stamp}[cmd](store, name, *more)


def main(argv):
    try:
        return run(argv[1:]) or 0
    except Usage as e:
        print(f'batches.py: {e}\n\n{__doc__}', file=sys.stderr)
        return 2
    except Fail as e:
        print(f'batches.py: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
