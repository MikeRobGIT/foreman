# tests/test_batches.py: scripts/batches.py in a temp repo with a temp FOREMAN_HOME and HOME (never ~/.claude/foreman)
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.realpath(os.path.join(HERE, '..', 'scripts'))
BATCHES = os.path.join(SCRIPTS, 'batches.py')
HOOKS = os.path.join(SCRIPTS, 'hooks.py')
sys.path.insert(0, SCRIPTS)
import batches  # noqa: E402
import state  # noqa: E402

CONFIG = '---\ngate: echo gated\nreviewers:\n  - { use: codex, model: gpt-6.1-sol, effort: medium }\n  - { use: codex, model: gpt-5, effort: low }\n---\n'
SHA1, SHA2 = 'a' * 40, 'b' * 40


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def name_at(t, suffix):
    return time.strftime('%Y%m%d-%H%M', time.localtime(t)) + '-' + suffix


class Base(unittest.TestCase):
    config = CONFIG

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='foreman-batches-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, 'work')
        os.makedirs(self.work)
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.work], check=True)
        write(os.path.join(self.work, '.claude/foreman.config.md'), self.config)
        self.home = os.path.join(self.tmp, 'home')
        self.user = os.path.join(self.tmp, 'user')
        os.makedirs(self.user)
        self.env = dict(os.environ, HOME=self.user, FOREMAN_HOME=self.home)
        for k in ('FOREMAN_SESSION', 'FOREMAN_CONFIG', 'CLAUDE_ENV_FILE'):
            self.env.pop(k, None)
        self.key = state.repo_key(self.work)
        self.dirs = [os.path.join(self.home, self.key), os.path.join(self.user, '.claude', 'foreman', self.key)]
        self.t0 = time.time() - 3600   # the run started an hour ago; batch names are dated after it
        self.b1, self.b2 = name_at(self.t0 + 120, 'w1a'), name_at(self.t0 + 120, 'w1b')
        self.marker('S1', started=self.t0)

    def marker(self, sid, started, touched=None, d=0):
        state.write_json(os.path.join(self.dirs[d], 'runs', sid + '.json'),
                         {'started': started, 'touched': touched or time.time(), 'args': ''})

    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, BATCHES, *args], capture_output=True, text=True, cwd=self.work,
                              env=env or self.env)

    def ok(self, *args, **kw):
        p = self.run_cli(*args, '--session', 'S1', **kw)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def refused(self, *args):
        p = self.run_cli(*args, '--session', 'S1')
        self.assertEqual(p.returncode, 1, (args, p.stdout))
        return p.stderr

    def show(self, b):
        return json.loads(self.ok('show', b, '--json'))

    def round_at(self, b, sha, r=1):
        self.ok('add-round', b, f'r={r}', 'sha=' + sha, 'entry=1', 'explore=pass', 'crit=0', 'imp=0', 'minor=0')

    def file(self, b, d=0, sid='S1'):
        return os.path.join(self.dirs[d], 'batches', sid, 'state', b + '.json')

    def store(self, sid='S1'):
        return batches.Store(self.work, self.dirs, sid)

    def put(self, name, sid='S1', **fields):
        """Write a batch file straight into the first state dir (a fixture, not a CLI call)."""
        b = dict(batches.new_batch(name), **fields)
        state.write_json(os.path.join(self.dirs[0], 'batches', sid, 'state', name + '.json'), b)
        return b


class CommandTest(Base):
    def test_set_note_bump_stamp_task_add_round_and_show(self):
        self.ok('set', self.b1, 'status=spec', 'rows=IB-1,IB-2', 'owned=app.py,lib/x.py')
        notes = os.path.join(self.tmp, 'minors.txt')
        write(notes, 'first finding\n\n  \nsecond finding\n')
        self.ok('note', self.b1, 'minors', notes)
        self.ok('bump', self.b1, 'bounces')
        self.ok('bump', self.b1, 'bounces')
        self.ok('stamp', self.b1, 'sent')
        self.ok('task', self.b1, 'add', 'worker', 'fw-' + self.b1)
        self.ok('task', self.b1, 'add', 'reviewer', 'agent-7f3')
        self.ok('task', self.b1, 'verdict', 'agent-7f3')
        self.ok('task', self.b1, 'done', 'agent-7f3')
        self.ok('add-round', self.b1, 'r=1', 'sha=' + SHA1, 'entry=2', 'fallthrough=codex:quota', 'explore=revise',
                'crit=0', 'imp=2', 'minor=1')
        b = self.show(self.b1)
        self.assertEqual((b['status'], b['rows'], b['owned']), ('spec', 'IB-1,IB-2', 'app.py,lib/x.py'))
        self.assertEqual((b['minors'], b['bounces'], b['pr_rounds']), (['first finding', 'second finding'], 2, 0))
        self.assertEqual([k for k, _ in b['stamps']], ['sent'])
        self.assertEqual([(t['kind'], t['id'], t['verdict'], t['live']) for t in b['tasks']],
                         [('worker', 'fw-' + self.b1, False, True), ('reviewer', 'agent-7f3', True, False)])
        self.assertNotIn('done_at', b['tasks'][0])
        self.assertIsInstance(b['tasks'][1].get('done_at'), (int, float))
        self.assertGreaterEqual(b['tasks'][1]['done_at'], b['tasks'][1]['added'])
        first_done_at = b['tasks'][1]['done_at']
        self.ok('task', self.b1, 'done', 'agent-7f3')
        self.assertEqual(self.show(self.b1)['tasks'][1]['done_at'], first_done_at)
        self.assertEqual(len(b['rounds']), 1)
        self.assertIsInstance(b['rounds'][0].get('at'), (int, float))
        self.assertEqual({k: v for k, v in b['rounds'][0].items() if k != 'at'},
                         {'r': 1, 'sha': SHA1, 'entry': 2, 'fallthrough': ['codex:quota'],
                          'explore': 'revise', 'crit': 0, 'imp': 2, 'minor': 1})
        self.assertEqual(b['degraded'], 'yes')   # entry 2 isn't the first eligible entry
        self.assertGreaterEqual(b['remaining'], 60 * 60 - 5)
        listing = self.ok('show')
        self.assertIn(self.b1, listing)
        self.assertIn('worker:fw-' + self.b1, listing)

    def test_next_js_paths_round_trip(self):
        owned = 'app/home/[account]/page.tsx,app/(marketing)/layout.tsx,app/[...slug]/@modal/(.)x+y.tsx'
        spec = 'docs/specs/app/(marketing)/[id]-design.md'
        wt = os.path.join(self.tmp, 'wt/[x]/(y)')
        self.ok('set', self.b1, 'owned=' + owned, 'spec=' + spec, 'worktree=' + wt, 'reviewer_model=opus[1m]')
        b = self.show(self.b1)
        self.assertEqual((b['owned'], b['spec'], b['worktree'], b['reviewer_model']), (owned, spec, wt, 'opus[1m]'))
        for kv in ('owned=a b.tsx', 'owned=a;b', 'owned=$X', 'owned=a{b}', "owned=a'b", 'worktree=rel/[x]',
                   'rows=IB-[1]'):
            self.assertIn('bad value for', self.refused('set', self.b1, kv), kv)

    def test_refusals(self):
        self.assertIn('unknown key: colour', self.refused('set', self.b1, 'colour=red'))
        self.assertIn('bad value for status: done', self.refused('set', self.b1, 'status=done'))
        self.assertIn('bad value for sha: xyz', self.refused('set', self.b1, 'sha=xyz'))
        self.assertIn('bad value for reason: tired', self.refused('set', self.b1, 'status=parked', 'reason=tired'))
        self.assertIn('status=parked needs reason', self.refused('set', self.b1, 'status=parked'))
        self.assertIn('status=passed needs reviewed_sha', self.refused('set', self.b1, 'status=passed'))
        self.assertIn('reason=<reason> goes with status=parked', self.refused('set', self.b1, 'reason=no-pass'))
        self.round_at(self.b1, SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1)
        self.assertIn('released_sha equal to reviewed_sha', self.refused('set', self.b1, 'status=released',
                                                                         'released_sha=' + SHA2))
        self.assertIn('bad value for fallthrough', self.refused('add-round', self.b1, 'r=1', 'sha=' + SHA1, 'entry=1',
                                                                'fallthrough=codex:tired', 'explore=pass', 'crit=0',
                                                                'imp=0', 'minor=0'))
        self.assertIn('add-round needs explore=', self.refused('add-round', self.b1, 'r=1', 'sha=' + SHA1, 'entry=1',
                                                               'crit=0', 'imp=0', 'minor=0'))
        self.assertIn('no task nope', self.refused('task', self.b1, 'done', 'nope'))
        self.assertEqual(self.show(self.b1)['status'], 'passed')   # every refusal left the file as it was
        for args in (('bump', self.b1, 'rounds'), ('stamp', self.b1, 'later'), ('task', self.b1, 'add', 'ghost', 'x'),
                     ('nope',), ('set',), ('set', 'bad name'), ('show', '--session')):
            self.assertEqual(self.run_cli(*args).returncode, 2, args)

    def test_a_release_set_needs_the_reviewed_sha(self):
        self.round_at(self.b1, SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1)
        self.ok('set', self.b1, 'status=released', 'released_sha=' + SHA1[:12])   # an abbreviation of the same SHA
        self.assertEqual([k for k, _ in self.show(self.b1)['stamps']], ['passed', 'ended'])

    def test_a_reviewed_sha_needs_a_pass_at_the_last_rounds_sha(self):
        self.assertIn('reviewed_sha=<sha> goes with status=passed', self.refused('set', self.b1, 'reviewed_sha=' + SHA1))
        self.assertIn('the last round is at (none)', self.refused('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1))
        self.round_at(self.b1, SHA1)
        self.round_at(self.b1, SHA2, r=2)
        self.assertIn(f'the last round is at {SHA2}',
                      self.refused('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1))   # an earlier round's SHA
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA2[:12])
        self.assertIn('reviewed_sha=<sha> goes with status=passed', self.refused('set', self.b1, 'reviewed_sha=' + SHA1))
        self.assertEqual(self.show(self.b1)['reviewed_sha'], SHA2[:12])

    def test_a_re_pass_at_a_new_sha_is_stamped_again(self):
        self.round_at(self.b1, SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1[:12])   # the same SHA: no new stamp
        self.assertEqual([k for k, _ in self.show(self.b1)['stamps']], ['passed'])
        self.round_at(self.b1, SHA2, r=2)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA2)
        b = self.show(self.b1)
        self.assertEqual(([k for k, _ in b['stamps']], b['reviewed_sha']), (['passed', 'passed'], SHA2))

    def test_comment_sent_needs_a_passed_batch(self):
        self.ok('set', self.b1, 'status=parked', 'reason=no-pass')
        self.assertIn('stamp comment_sent needs status=passed (parked)', self.refused('stamp', self.b1, 'comment_sent'))
        self.assertIn('(spec)', self.refused('stamp', self.b2, 'comment_sent'))   # no file yet
        b = self.show(self.b1)
        self.assertEqual((b['status'], b['reason'], b['stamps'][-1][0]), ('parked', 'no-pass', 'ended'))

        # `next` uses the bump/verified_sha lifecycle
    def test_bump_pr_rounds_clears_verified_sha_and_set_pr_does_not_restore(self):
        self.ok('set', self.b1, 'status=pr', 'pr=42')
        b0 = self.show(self.b1)
        self.assertIsInstance(b0.get('pr_at'), (int, float))
        self.ok('set', self.b1, 'verified_sha=' + SHA1)
        b1 = self.show(self.b1)
        self.assertEqual(b1['verified_sha'], SHA1)
        self.assertIsInstance(b1.get('verified_at'), (int, float))
        self.assertIn('  audit: ', self.ok('next', self.b1))
        # bump pr_rounds (findings sent back) remembers findings_sha/findings_at, clears verified_sha -> next waits
        self.ok('bump', self.b1, 'pr_rounds')
        b2 = self.show(self.b1)
        self.assertEqual(b2['pr_rounds'], 1)
        self.assertEqual(b2.get('findings_sha'), SHA1)
        self.assertIsInstance(b2.get('findings_at'), (int, float))
        self.assertNotIn('verified_sha', b2)
        self.assertNotIn('verified_at', b2)
        self.assertIn('  wait: ', self.ok('next', self.b1))
        # setting verified_sha to the head that had findings (full or abbreviated) is refused
        self.assertIn('had findings', self.refused('set', self.b1, 'verified_sha=' + SHA1))
        self.assertIn('had findings', self.refused('set', self.b1, 'verified_sha=' + SHA1[:12]))
        # setting status=pr again records a new report without restoring verified_sha -> next moves to verify
        self.ok('set', self.b1, 'status=pr', 'pr=42')
        b3 = self.show(self.b1)
        self.assertNotIn('verified_sha', b3)
        self.assertIn('  verify: ', self.ok('next', self.b1))
        # a different head is accepted -> audit (the same head after a new report: see the next test)
        self.ok('set', self.b1, 'verified_sha=' + SHA2)
        self.assertIn('  audit: ', self.ok('next', self.b1))

    def test_bump_pr_rounds_explicit_sha_precedence_and_refusal(self):
        sha3 = 'c' * 40
        # First report with red CI: neither verified_sha nor pr_head is set (even if spec-phase sha is set)
        self.ok('set', self.b1, 'status=pr', 'pr=42', 'sha=' + SHA1)
        err = self.refused('bump', self.b1, 'pr_rounds')
        self.assertIn('sha=<head>', err)
        b0 = self.show(self.b1)
        self.assertEqual(b0['pr_rounds'], 0)
        self.assertNotIn('findings_sha', b0)
        self.assertNotIn('findings_at', b0)
        # Bad sha values are refused (exit 1); bad argument shapes are usage errors (exit 2)
        for bad in ('sha=', 'sha=xyz', 'sha=ABCDEF1', 'sha=' + SHA1 + '\n'):
            self.assertIn('bad value for sha', self.refused('bump', self.b1, 'pr_rounds', bad), bad)
        for bad_args in (('bump', self.b1, 'pr_rounds', 'other=' + SHA1),
                         ('bump', self.b1, 'pr_rounds', 'sha=' + SHA1, 'extra'),
                         ('bump', self.b1, 'bounces', 'sha=' + SHA1)):
            self.assertEqual(self.run_cli(*bad_args, '--session', 'S1').returncode, 2, bad_args)
        self.assertEqual(self.show(self.b1)['pr_rounds'], 0)
        # Explicit sha=<head> records findings_sha and blocks verifying that rejected head
        self.ok('bump', self.b1, 'pr_rounds', 'sha=' + SHA1)
        b1 = self.show(self.b1)
        self.assertEqual((b1['pr_rounds'], b1.get('findings_sha')), (1, SHA1))
        self.assertIsInstance(b1.get('findings_at'), (int, float))
        self.assertIn('had findings', self.refused('set', self.b1, 'verified_sha=' + SHA1))
        self.assertIn('had findings', self.refused('set', self.b1, 'verified_sha=' + SHA1[:12]))
        nxt = self.ok('next', self.b1)
        self.assertIn('  wait: ', nxt)
        self.assertIn(SHA1[:9], nxt)
        # A red or missing check can recover at the same head: after the worker's new report it can be verified again
        self.ok('set', self.b1, 'status=pr', 'pr=42')
        self.assertIn('  verify: ', self.ok('next', self.b1))
        self.ok('set', self.b1, 'verified_sha=' + SHA1)
        self.assertEqual(self.show(self.b1).get('verified_sha'), SHA1)
        self.assertIn('  audit: ', self.ok('next', self.b1))
        # Precedence 1: explicit sha wins over both verified_sha and pr_head
        self.put(self.b2, status='pr', pr=43, verified_sha=SHA1, pr_head=SHA2)
        self.ok('bump', self.b2, 'pr_rounds', 'sha=' + sha3)
        b2 = self.show(self.b2)
        self.assertEqual((b2['pr_rounds'], b2.get('findings_sha')), (1, sha3))
        self.assertNotIn('verified_sha', b2)
        self.assertNotIn('pr_head', b2)
        # Precedence 2: without explicit sha, verified_sha wins over pr_head
        self.put(self.b2, status='pr', pr=43, pr_rounds=1, verified_sha=SHA1, pr_head=SHA2)
        self.ok('bump', self.b2, 'pr_rounds')
        self.assertEqual(self.show(self.b2).get('findings_sha'), SHA1)
        # Precedence 3: without explicit sha or verified_sha, pr_head is used
        self.put(self.b2, status='pr', pr=43, pr_rounds=2, pr_head=SHA2)
        self.ok('bump', self.b2, 'pr_rounds')
        b2_3 = self.show(self.b2)
        self.assertEqual((b2_3['pr_rounds'], b2_3.get('findings_sha')), (3, SHA2))
        self.assertNotIn('pr_head', b2_3)
        # After clearing verified_sha and pr_head, a bare bump is refused again
        self.assertIn('sha=<head>', self.refused('bump', self.b2, 'pr_rounds'))
        self.assertEqual(self.show(self.b2)['pr_rounds'], 3)

    def test_bump_pr_rounds_cap_at_5_records_stop_and_keeps_verify_after_5th_send(self):
        self.ok('set', self.b1, 'status=pr', 'pr=42')
        for r in range(1, 6):
            out = self.ok('bump', self.b1, 'pr_rounds', 'sha=' + SHA1)
            self.assertEqual(self.show(self.b1)['pr_rounds'], r)
            self.assertFalse(self.show(self.b1).get('pr_stopped'))
            self.assertEqual(out.strip(), '')
        # After the 5th send, verify and audit still work (pr_rounds=5 is NOT stopped yet)
        self.ok('set', self.b1, 'verified_sha=' + SHA2)
        self.assertIn('  audit: ', self.ok('next', self.b1))
        # Round 6 finding: bump at 5 does NOT go to 6, records the stop, says to leave PR open (W4.4)
        out6 = self.ok('bump', self.b1, 'pr_rounds', 'sha=' + SHA2)
        b6 = self.show(self.b1)
        self.assertEqual(b6['pr_rounds'], 5)
        self.assertTrue(b6.get('pr_stopped'))
        self.assertIn('leave the PR open', out6)
        self.assertIn('W4.4', out6)
        nxt = self.ok('next', self.b1)
        self.assertIn('  stop: ', nxt)
        self.assertIn('W4.4', nxt)

    def test_status_pr_needs_a_pr_number(self):
        self.assertIn('status=pr needs pr=<n> in the same call', self.refused('set', self.b1, 'status=pr'))
        self.ok('set', self.b1, 'status=pr', 'pr=12')
        self.assertEqual(batches.status_cell(self.show(self.b1)), 'PR #12')

    def test_merged_and_closed_statuses(self):
        self.assertIn('status=merged needs pr=<n>', self.refused('set', self.b1, 'status=merged'))
        self.assertIn('status=closed needs pr=<n>', self.refused('set', self.b1, 'status=closed'))
        self.ok('set', self.b1, 'status=merged', 'pr=713')
        b1 = self.show(self.b1)
        self.assertEqual((b1['status'], b1['pr'], batches.status_cell(b1)), ('merged', 713, 'PR #713 merged'))
        self.assertEqual(b1['stamps'], [])   # merged adds no `ended` stamp
        self.ok('set', self.b2, 'status=closed', 'pr=714')
        b2 = self.show(self.b2)
        self.assertEqual((b2['status'], b2['pr'], batches.status_cell(b2)), ('closed', 714, 'PR #714 closed'))
        self.assertEqual(b2['stamps'], [])   # closed adds no `ended` stamp
        # from `pr`, pr is already recorded so status=merged works without repeating pr=
        b3 = name_at(self.t0 + 120, 'w1c')
        self.ok('set', b3, 'status=pr', 'pr=715')
        self.ok('set', b3, 'status=merged')
        self.assertEqual((self.show(b3)['status'], self.show(b3)['pr']), ('merged', 715))
        self.assertEqual(self.show(b3)['stamps'], [])
        # both render in show and report tables
        self.assertIn('PR #713 merged', self.ok('show'))
        self.assertIn('PR #714 closed', self.ok('show'))
        report = self.ok('table', 'report')
        self.assertIn('| PR #713 merged | 0 |', report)
        self.assertIn('| PR #714 closed | 0 |', report)

    def test_booked_stamp_refusals_acceptance_and_invariance(self):
        # refused before batch exists (spec) and for non-terminal statuses
        self.assertIn('stamp booked needs', self.refused('stamp', self.b1, 'booked'))
        self.assertFalse(os.path.exists(self.file(self.b1)))
        for st, extra in (
            ('spec', ()),
            ('review', ()),
            ('pr', ('pr=12',)),
        ):
            self.ok('set', self.b1, f'status={st}', *extra)
            self.assertIn('stamp booked needs', self.refused('stamp', self.b1, 'booked'), st)
        self.round_at(self.b1, SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1)
        self.assertIn('stamp booked needs', self.refused('stamp', self.b1, 'booked'))
        self.ok('set', self.b1, 'status=released', 'released_sha=' + SHA1)
        self.assertIn('stamp booked needs', self.refused('stamp', self.b1, 'booked'))
        # accepted for merged, closed, and parked
        b_m = name_at(self.t0 + 120, 'w1a')
        b_c = name_at(self.t0 + 120, 'w1b')
        b_p = name_at(self.t0 + 120, 'w1c')
        self.ok('set', b_m, 'status=merged', 'pr=713')
        self.ok('set', b_c, 'status=closed', 'pr=714')
        self.ok('set', b_p, 'status=parked', 'reason=no-pass')
        # booked must not affect checkpoint or report tables (text or id)
        store = self.store()
        wave = batches.wave_of(b_m)
        before_cp = batches.render_checkpoint(store, wave, store.batches())
        before_rp = batches.render_report(store, store.batches())
        for b in (b_m, b_c, b_p):
            self.ok('stamp', b, 'booked')
            self.assertIn('booked', [k for k, _ in self.show(b)['stamps']])
        after_cp = batches.render_checkpoint(store, wave, store.batches())
        after_rp = batches.render_report(store, store.batches())
        self.assertEqual(before_cp, after_cp)
        self.assertEqual(before_rp, after_rp)

    def test_checked_stamp_refusals_acceptance_and_invariance(self):
        # refused before batch exists (spec) and for every non-merged status (including closed and parked)
        self.assertIn('stamp checked needs', self.refused('stamp', self.b1, 'checked'))
        for st, extra in (
            ('spec', ()),
            ('review', ()),
            ('pr', ('pr=12',)),
            ('closed', ('pr=12',)),
            ('parked', ('reason=no-pass',)),
        ):
            b = name_at(self.t0 + 120, f'w1{st[0]}')
            self.ok('set', b, f'status={st}', *extra)
            self.assertIn('stamp checked needs', self.refused('stamp', b, 'checked'), st)
        # accepted for merged; does not affect checkpoint or report tables
        self.ok('set', self.b1, 'status=merged', 'pr=713')
        store = self.store()
        before_cp = batches.render_checkpoint(store, batches.wave_of(self.b1), store.batches())
        before_rp = batches.render_report(store, store.batches())
        self.ok('stamp', self.b1, 'checked')
        self.assertIn('checked', [k for k, _ in self.show(self.b1)['stamps']])
        self.assertEqual(before_cp, batches.render_checkpoint(store, batches.wave_of(self.b1), store.batches()))
        self.assertEqual(before_rp, batches.render_report(store, store.batches()))

    def test_task_add_reviewer_replaces_marker(self):
        self.ok('task', self.b1, 'add', 'worker', 'fw-' + self.b1)
        self.ok('task', self.b1, 'add', 'reviewer', 'rev-1')
        self.ok('task', self.b1, 'done', 'rev-1')
        self.ok('task', self.b1, 'add', 'reviewer', 'rev-2', 'replaces=rev-1')
        # idempotent re-add while live
        self.ok('task', self.b1, 'add', 'reviewer', 'rev-2', 'replaces=rev-1')
        revs = [t for t in self.show(self.b1)['tasks'] if t['kind'] == 'reviewer']
        self.assertEqual(len(revs), 2)
        self.assertNotIn('replaces', revs[0])
        self.assertEqual((revs[1]['id'], revs[1].get('replaces'), revs[1]['live']), ('rev-2', 'rev-1', True))
        # refusals: unknown target, non-reviewer target, self-replace, bad id
        self.assertIn('no reviewer task', self.refused('task', self.b1, 'add', 'reviewer', 'rev-3', 'replaces=missing'))
        self.assertIn('no reviewer task', self.refused('task', self.b1, 'add', 'reviewer', 'rev-3',
                                                       'replaces=fw-' + self.b1))
        self.assertIn('replace itself', self.refused('task', self.b1, 'add', 'reviewer', 'rev-1', 'replaces=rev-1'))
        self.assertIn('bad value for replaces', self.refused('task', self.b1, 'add', 'reviewer', 'rev-3', 'replaces='))
        self.assertIn('bad value for replaces',
                      self.refused('task', self.b1, 'add', 'reviewer', 'rev-3', 'replaces=bad id'))
        # usage errors: replaces on non-reviewer kind or unknown extra arg
        self.assertEqual(self.run_cli('task', self.b1, 'add', 'worker', 'fw-2', 'replaces=fw-' + self.b1,
                                      '--session', 'S1').returncode, 2)
        self.assertEqual(self.run_cli('task', self.b1, 'add', 'reviewer', 'rev-3', 'other=rev-1',
                                      '--session', 'S1').returncode, 2)

    def test_a_trailing_newline_is_refused(self):
        self.assertIn('bad value for rows', self.refused('set', self.b1, 'rows=IB-1\n'))
        self.assertIn('bad value for sha', self.refused('set', self.b1, 'sha=' + SHA1 + '\n'))
        self.assertIn('bad value for owned', self.refused('set', self.b1, 'owned=app.py\n'))
        self.assertIn('bad value for r', self.refused('add-round', self.b1, 'r=1\n', 'sha=' + SHA1, 'entry=1',
                                                      'explore=pass', 'crit=0', 'imp=0', 'minor=0'))
        self.assertIn('bad value for fallthrough', self.refused('add-round', self.b1, 'r=1', 'sha=' + SHA1, 'entry=1',
                                                                'fallthrough=codex:quota\n', 'explore=pass',
                                                                'crit=0', 'imp=0', 'minor=0'))
        self.assertEqual(self.run_cli('set', self.b1 + '\n', 'status=spec', '--session', 'S1').returncode, 2)
        self.assertEqual(self.run_cli('show', '--session', 'S1\n').returncode, 2)
        self.assertFalse(os.path.exists(self.file(self.b1)))

    def test_comment_sent_moves_a_passed_batch_back_to_review(self):
        self.round_at(self.b1, SHA1)
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA1)
        self.ok('stamp', self.b1, 'comment_sent')
        b = self.show(self.b1)
        self.assertEqual((b['status'], 'reviewed_sha' in b), ('review', False))
        self.assertIn('released_sha equal to reviewed_sha (unset)',
                      self.refused('set', self.b1, 'status=released', 'released_sha=' + SHA1))

    def test_a_corrupt_file_is_refused_and_left_untouched(self):
        write(self.file(self.b1), '{not json')
        self.assertIn('corrupt batch state: ' + self.file(self.b1), self.refused('set', self.b1, 'status=spec'))
        with open(self.file(self.b1)) as f:
            self.assertEqual(f.read(), '{not json')

    def test_no_temp_file_is_left_behind(self):
        self.ok('set', self.b1, 'status=spec')
        self.refused('set', self.b1, 'status=passed')
        for d in (0, 1):
            left = os.listdir(os.path.dirname(self.file(self.b1, d)))
            self.assertEqual(sorted(left), sorted([self.b1 + '.json'] + (['.lock'] if d == 0 else [])))

    def test_concurrent_calls_all_land(self):
        procs = [subprocess.Popen([sys.executable, BATCHES, 'bump', self.b1, 'bounces', '--session', 'S1'],
                                  cwd=self.work, env=self.env) for _ in range(12)]
        procs += [subprocess.Popen([sys.executable, BATCHES, 'set', self.b1, kv, '--session', 'S1'], cwd=self.work,
                                   env=self.env) for kv in ('rows=IB-1', 'owned=app.py')]
        self.assertEqual([p.wait() for p in procs], [0] * 14)
        b = self.show(self.b1)
        self.assertEqual((b['bounces'], b['rows'], b['owned']), (12, 'IB-1', 'app.py'))

    def test_a_worktree_cwd_writes_the_main_checkouts_state(self):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@e', 'commit', '-q', '--allow-empty', '-m', 'i'],
                       cwd=self.work, check=True)
        wt = os.path.join(self.tmp, 'wt')
        subprocess.run(['git', 'worktree', 'add', '-q', wt, '-b', 'w1'], cwd=self.work, check=True)
        p = subprocess.run([sys.executable, BATCHES, 'set', self.b1, 'status=spec', '--session', 'S1'],
                           capture_output=True, text=True, cwd=wt, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(state.read_json(self.file(self.b1))['status'], 'spec')

    def test_writes_reach_every_state_dir(self):
        self.ok('set', self.b1, 'status=spec')
        for d in (0, 1):
            self.assertEqual(state.read_json(self.file(self.b1, d))['status'], 'spec')

    def test_readers_take_the_newest_copy(self):
        self.ok('set', self.b1, 'status=spec')
        newer = dict(state.read_json(self.file(self.b1, 1)), status='review')
        state.write_json(self.file(self.b1, 1), newer)
        os.utime(self.file(self.b1, 0), (time.time() - 60, time.time() - 60))
        self.assertEqual(self.show(self.b1)['status'], 'review')
        self.ok('bump', self.b1, 'bounces')   # a write starts from the newest copy and brings both dirs level
        self.assertEqual(state.read_json(self.file(self.b1, 0))['status'], 'review')

    def test_a_partial_write_exits_0_with_a_note_and_a_retry_is_not_needed(self):
        self.ok('set', self.b1, 'status=spec')
        os.remove(self.file(self.b1, 1))
        os.makedirs(self.file(self.b1, 1))   # the second dir's target can't be replaced
        p = self.run_cli('stamp', self.b1, 'sent', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f'{self.b1}.json not written in {os.path.dirname(self.file(self.b1, 1))}', p.stderr)
        self.assertEqual([k for k, _ in self.show(self.b1)['stamps']], ['sent'])
        self.assertEqual([f for f in os.listdir(os.path.dirname(self.file(self.b1, 1))) if f.endswith('.tmp')], [])

    def test_hooks_forget_leaves_the_state_file(self):
        self.ok('set', self.b1, 'status=parked', 'reason=no-pass')
        self.marker('S1', started=self.t0, d=1)   # hooks.py sees the default home only when FOREMAN_HOME is unset
        env = dict(self.env)
        env.pop('FOREMAN_HOME')
        payload = {'hook_event_name': 'PreToolUse', 'session_id': 'S1', 'cwd': self.work, 'tool_name': 'Bash',
                   'tool_input': {'command': f'python3 {HOOKS} forget {self.b1}'}}
        p = subprocess.run([sys.executable, HOOKS, 'pretool'], input=json.dumps(payload), capture_output=True,
                           text=True, env=env, cwd=self.work)
        self.assertEqual((p.returncode, p.stdout), (0, ''), p.stderr)
        self.assertTrue(os.path.exists(self.file(self.b1, 1)))
        self.assertIn(f'| {self.b1} |', self.ok('table', 'report'))


class SessionTest(Base):
    def test_session_flag_env_newest_marker_and_nosession(self):
        self.ok('set', self.b1, 'status=spec')
        self.assertEqual(json.loads(self.run_cli('show', '--json', env=self.env).stdout)[0]['batch'], self.b1)
        env = dict(self.env, FOREMAN_SESSION='S9')
        self.assertEqual(self.run_cli('set', self.b2, 'status=spec', env=env).returncode, 0)
        self.assertTrue(os.path.exists(self.file(self.b2, sid='S9')))
        self.marker('S2', started=self.t0, touched=time.time() + 5)
        p = self.run_cli('set', self.b2, 'status=review')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('2 live runs; using session S2', p.stderr)
        self.assertTrue(os.path.exists(self.file(self.b2, sid='S2')))
        for sid in ('S1', 'S2'):
            os.remove(os.path.join(self.dirs[0], 'runs', sid + '.json'))
        p = self.run_cli('set', self.b2, 'status=spec')
        self.assertEqual((p.returncode, p.stderr), (0, ''))
        self.assertTrue(os.path.exists(self.file(self.b2, sid='nosession')))
        self.assertEqual(self.run_cli('show', '--session', '../S1').returncode, 2)

    def test_an_alias_names_the_run_it_continues(self):
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S2.json'), {'alias': 'S1', 'touched': time.time() + 5})
        p = self.run_cli('set', self.b1, 'status=spec', '--session', 'S2')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.exists(self.file(self.b1)))
        self.assertFalse(os.path.exists(self.file(self.b1, sid='S2')))
        for env in (dict(self.env, FOREMAN_SESSION='S2'), self.env):   # the env, and the newest-marker fallback
            p = self.run_cli('show', '--json', env=env)
            self.assertEqual(([b['batch'] for b in json.loads(p.stdout)], p.stderr), ([self.b1], ''))
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S3.json'), {'alias': '../S1', 'touched': time.time()})
        self.assertEqual(json.loads(self.run_cli('show', '--json', '--session', 'S3').stdout), [])

    def test_outside_a_foreman_repo(self):
        os.remove(os.path.join(self.work, '.claude/foreman.config.md'))
        p = self.run_cli('show', '--session', 'S1')
        self.assertEqual(p.returncode, 1)
        self.assertIn('no state dir', p.stderr)


class WorkerTimeTest(unittest.TestCase):
    def test_comment_rounds_and_stops_are_left_out(self):
        b = {'stamps': [['sent', 100], ['spec_ready', 400], ['sent', 1000], ['stopped', 1100], ['sent', 2000],
                        ['spec_ready', 2050], ['passed', 2050], ['comment_sent', 3000], ['spec_ready', 9000],
                        ['sent', 10000]]}
        self.assertEqual(batches.worker_time(b, now=10030), 300 + 100 + 50 + 30)
        b['stamps'].append(['ended', 10060])   # parking ends the open interval
        self.assertEqual(batches.worker_time(b, now=99999), 300 + 100 + 50 + 60)

    def test_booked_does_not_affect_worker_time_spec_clock_or_comment_round(self):
        stamps = [['sent', 1000], ['spec_ready', 1600], ['passed', 1700], ['comment_sent', 2000]]
        b_cr = {'stamps': list(stamps)}
        b_cr_booked = {'stamps': list(stamps) + [['booked', 2500]]}
        self.assertEqual(batches.worker_time(b_cr, now=3000), batches.worker_time(b_cr_booked, now=3000))
        self.assertTrue(batches.in_comment_round(b_cr_booked))
        # open sent interval + ended spec wall-clock
        b_open = {'stamps': [['sent', 1000], ['booked', 1500]]}
        self.assertEqual(batches.worker_time(b_open, now=2000), 1000)
        b_done = {'stamps': [['sent', 1000], ['ended', 4600]]}
        b_done_booked = {'stamps': [['sent', 1000], ['ended', 4600], ['booked', 9000]]}
        self.assertEqual(batches.wall_clock(b_done), batches.wall_clock(b_done_booked))
        self.assertEqual(batches.wall_clock(b_done_booked), '1h00m')


class ScopeTest(Base):
    def test_run_scope(self):
        old = name_at(self.t0 - 7200, 'w1a')    # a batch of an earlier run in this session (/loop)
        self.put(old, status='released')
        self.put(self.b1, status='spec')
        self.assertEqual([b['batch'] for b in self.store().batches()], [self.b1])
        self.assertNotIn(old, self.ok('table', 'report'))
        self.assertNotIn(old, self.ok('show'))
        self.assertIn(self.b1, self.ok('show'))
        os.remove(os.path.join(self.dirs[0], 'runs', 'S1.json'))   # no live marker: the whole session
        self.assertEqual([b['batch'] for b in self.store().batches()], [old, self.b1])

    def test_corrupt_old_batch_does_not_break_current_run_reads(self):
        old = name_at(self.t0 - 7200, 'w1a')
        write(self.file(old), '{corrupt json')
        self.put(self.b1, status='spec')
        self.assertEqual([b['batch'] for b in self.store().batches()], [self.b1])
        self.assertIn(self.b1, self.ok('show'))
        self.assertIn(self.b1, self.ok('next'))
        self.assertIn(self.b1, self.ok('table', 'report'))
        self.assertEqual(self.ok('reconcile'), '')


class TableTest(Base):
    def fixture(self):
        self.put(self.b1, status='passed', rows='IB-1,IB-2', spec='docs/superpowers/specs/x-design.md',
                 reviewed_sha=SHA1, minors=['a | b', 'two', 'three', 'four'], questions=['- **Non-blocking:** colour?'],
                 rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0,
                          'imp': 1, 'minor': 0},
                         {'r': 2, 'sha': SHA2, 'entry': 2, 'fallthrough': ['codex:quota'], 'explore': 'pass',
                          'crit': 0, 'imp': 0, 'minor': 4}],
                 stamps=[['sent', 1000], ['spec_ready', 1500], ['passed', 1600]], reviewer_model='opus')
        self.put(self.b2, status='parked', reason='no-pass', rows='IB-3', spec='docs/superpowers/specs/y-design.md',
                 rounds=[{'r': k, 'sha': SHA1, 'entry': 0, 'fallthrough': ['codex:quota', 'codex:error'],
                          'explore': 'revise', 'crit': 1, 'imp': 0, 'minor': 0} for k in (1, 2, 3)],
                 stamps=[['sent', 1000], ['ended', 1000 + 3 * 3600 + 5 * 60]])

    CHECKPOINT = '''| batch | rows | spec | rounds | chain reviewer | read-only verdict | Minor findings | open questions | status |
|---|---|---|---|---|---|---|---|---|
| {b1} | IB-1, IB-2 | docs/superpowers/specs/x-design.md | 2 | codex gpt-5 ⚠ degraded | pass | a \\| b; two; three; +1 more (batches.py show {b1}) | - **Non-blocking:** colour? | passed |
| {b2} | IB-3 | docs/superpowers/specs/y-design.md | 3 | none ⚠ degraded | revise | — | — | parked: no pass in 3 rounds |'''

    REPORT = '''| batch | spec wall-clock | rounds | reviewer | degraded | reviewer model | status | rounds after the PR |
|---|---|---|---|---|---|---|---|
| {b1} | — | 2 | codex gpt-5 (after codex:quota) | yes | opus | passed | — |
| {b2} | 3h05m | 3 | no cross-model review | yes | — | parked: no pass in 3 rounds | — |'''

    def test_both_tables_against_fixed_fixtures(self):
        self.fixture()
        body = self.CHECKPOINT.format(b1=self.b1, b2=self.b2)
        out = self.ok('table', 'checkpoint', batches.wave_of(self.b1))
        self.assertEqual(out, f'foreman checkpoint {batches.wave_of(self.b1)} {batches.table_id(body)}\n{body}\n')
        stamp = state.read_json(os.path.join(self.dirs[0], 'batches', 'S1', 'state', batches.wave_of(self.b1) + '.shown'))
        self.assertEqual((stamp['text'] + '\n', stamp['id']), (out, batches.table_id(body)))
        body = self.REPORT.format(b1=self.b1, b2=self.b2)
        out = self.ok('table', 'report')
        self.assertEqual(out, f'foreman report S1 {batches.table_id(body)}\n{body}\n')
        self.assertTrue(os.path.exists(os.path.join(self.dirs[1], 'batches', 'S1', 'state', 'report.shown')))

    def test_no_rendered_cell_depends_on_the_clock(self):
        self.fixture()
        self.put(self.b2, status='review', stamps=[['sent', 1000]], tasks=[{'kind': 'timer', 'id': 'bg1',
                 'added': 1000, 'verdict': False, 'live': True}])
        store, bs = self.store(), self.store().batches()
        wave = batches.wave_of(self.b1)
        first = (batches.render_checkpoint(store, wave, bs), batches.render_report(store, bs))
        real = time.time
        try:
            time.time = lambda: real() + 7 * 86400
            again = (batches.render_checkpoint(store, wave, bs), batches.render_report(store, bs))
        finally:
            time.time = real
        self.assertEqual(first, again)

    def checkpoint_id(self):
        store = self.store()
        wave = batches.wave_of(self.b1)
        return batches.render_checkpoint(store, wave, [b for b in store.batches() if batches.wave_of(b['batch']) == wave])[1]

    def test_the_checkpoint_id_follows_the_wave_and_nothing_else(self):
        self.fixture()
        other = name_at(self.t0 + 120, 'w2a')
        self.put(other, status='spec')
        ids = [self.checkpoint_id()]
        self.ok('set', other, 'status=review')                    # another wave: same id
        ids.append(self.checkpoint_id())
        self.ok('stamp', self.b1, 'comment_sent')                 # a status change
        ids.append(self.checkpoint_id())
        self.ok('add-round', self.b1, 'r=3', 'sha=' + SHA2, 'entry=1', 'explore=pass', 'crit=0', 'imp=0', 'minor=1')
        ids.append(self.checkpoint_id())                          # a new round
        self.ok('set', self.b1, 'status=passed', 'reviewed_sha=' + SHA2)
        ids.append(self.checkpoint_id())                          # passed again after the comment round (scenario A')
        notes = os.path.join(self.tmp, 'm.txt')
        write(notes, 'a new minor finding\n')
        self.ok('note', self.b1, 'minors', notes)
        ids.append(self.checkpoint_id())                          # new Minor findings
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(set(ids[1:])), 5, ids)

    def test_text_cells(self):
        b = {'batch': 'x', 'minors': ['a|b', 'c', 'd', 'e', 'f']}
        self.assertEqual(batches.text_cell(b, 'minors'), 'a\\|b; c; d; +2 more (batches.py show x)')
        self.assertEqual(batches.text_cell(dict(b, minors=['one', 'two']), 'minors'), 'one; two')
        self.assertEqual(batches.text_cell(b, 'questions'), '—')

    def test_an_empty_wave_is_refused(self):
        self.assertIn('no batches in wave', self.refused('table', 'checkpoint', batches.wave_of(self.b1)))


class DegradedTest(Base):
    def first(self, config):
        write(os.path.join(self.work, '.claude/foreman.config.md'), config)
        return batches.settings(self.store())[1]

    def test_the_first_entry_eligible_in_spec_mode(self):
        rounds = lambda e: {'rounds': [{'entry': e}]}   # noqa: E731
        first = self.first(CONFIG)
        self.assertEqual((first, batches.degraded(rounds(1), first), batches.degraded(rounds(2), first),
                          batches.degraded(rounds(0), first), batches.degraded({}, first)), (1, 'no', 'yes', 'yes', ''))
        # the first entry can't run in spec mode (no reads-repo marker), so the second is the one to land
        first = self.first('---\nreviewers:\n  - { use: prime-agent, model: m }\n  - { use: codex, model: m }\n---\n')
        self.assertEqual((first, batches.degraded(rounds(2), first)), (2, 'no'))
        # a legacy extra_reviewers command without both placeholders is never eligible
        first = self.first('---\nextra_reviewers:\n  - codex review --base main\n---\n')
        self.assertEqual((first, batches.degraded(rounds(1), first)), (None, 'yes'))
        first = self.first('---\nextra_reviewers:\n  - cat {prompt_file}; echo {base}\n---\n')
        self.assertEqual(first, 1)
        first = self.first('---\ngate: x\n---\n')   # an empty chain is always degraded
        self.assertEqual((first, batches.degraded({}, first)), (None, 'yes'))


class ReconcileTest(Base):
    """batches.py reconcile against a fake `gh` on PATH (no network, no real gh)."""

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp, 'bin')
        os.makedirs(self.bin, exist_ok=True)
        self.gh_log = os.path.join(self.tmp, 'gh.log')
        self.env = dict(self.env, PATH=self.bin + os.pathsep + self.env['PATH'], FAKE_GH_LOG=self.gh_log)

    def set_gh(self, body):
        path = os.path.join(self.bin, 'gh')
        write(path, '#!/bin/sh\necho "$@" >> "$FAKE_GH_LOG"\n' + body + '\n')
        os.chmod(path, 0o755)

    def iso_at(self, t):
        return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))

    def gh_calls(self):
        if not os.path.exists(self.gh_log):
            return []
        with open(self.gh_log) as f:
            return f.read().splitlines()

    def test_open_merged_closed_by_branch_and_by_pr_and_skips_others(self):
        after = self.iso_at(self.t0 + 600)
        b_open = name_at(self.t0 + 120, 'w1a')
        b_merged = name_at(self.t0 + 120, 'w1b')
        b_closed = name_at(self.t0 + 120, 'w1c')
        b_pr = name_at(self.t0 + 120, 'w1d')
        b_spec = name_at(self.t0 + 120, 'w1e')
        self.put(b_open, status='released', branch='feat-open')
        self.put(b_merged, status='released', branch='feat-merged')
        self.put(b_closed, status='released', branch='feat-closed')
        self.put(b_pr, status='pr', pr=713, branch='feat-pr')
        self.put(b_spec, status='spec', branch='feat-spec')
        self.set_gh(f'''
case "$1 $2 $3 $4" in
  "pr list --head feat-open") echo '[{{"number":101,"state":"OPEN","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  "pr list --head feat-merged") echo '[{{"number":102,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  "pr list --head feat-closed") echo '[{{"number":103,"state":"CLOSED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  "pr view 713 --json") echo '{{"number":713,"state":"MERGED","headRefName":"feat-pr","headRefOid":"{SHA1}"}}' ;;
  *) echo "unexpected: $@" >&2; exit 2 ;;
esac''')
        p = self.run_cli('reconcile', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertIn(f'{b_open}  released -> pr  PR #101', lines)
        self.assertIn(f'{b_merged}  released -> merged  PR #102', lines)
        self.assertIn(f'{b_closed}  released -> closed  PR #103', lines)
        self.assertIn(f'{b_pr}  pr -> merged  PR #713', lines)
        self.assertEqual((self.show(b_open)['status'], self.show(b_open)['pr']), ('pr', 101))
        self.assertIsInstance(self.show(b_open).get('pr_at'), (int, float))
        self.assertEqual((self.show(b_merged)['status'], self.show(b_merged)['pr']), ('merged', 102))
        self.assertEqual((self.show(b_closed)['status'], self.show(b_closed)['pr']), ('closed', 103))
        self.assertEqual((self.show(b_pr)['status'], self.show(b_pr)['pr']), ('merged', 713))
        self.assertEqual(self.show(b_merged)['stamps'], [])   # reconcile adds no ended stamp
        self.assertEqual(self.show(b_spec)['status'], 'spec')
        # exact gh flags used: pr view for recorded pr, pr list for branch, never for spec
        calls = self.gh_calls()
        self.assertIn('pr view 713 --json number,state,headRefName,headRefOid', calls)
        self.assertIn('pr list --head feat-open --state all --json number,state,createdAt,headRefOid,isCrossRepository', calls)
        self.assertFalse(any('feat-spec' in c for c in calls))

    def test_idempotent_second_run(self):
        after = self.iso_at(self.t0 + 600)
        self.put(self.b1, status='released', branch='feat-a')
        self.put(self.b2, status='released', branch='feat-b')
        self.set_gh(f'''
case "$1 $2 $3 $4" in
  "pr list --head feat-a") echo '[{{"number":10,"state":"OPEN","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  "pr list --head feat-b") echo '[{{"number":11,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  "pr view 10 --json") echo '{{"number":10,"state":"OPEN","headRefName":"feat-a","headRefOid":"{SHA1}"}}' ;;
  *) exit 2 ;;
esac''')
        self.assertEqual(self.run_cli('reconcile', '--session', 'S1').returncode, 0)
        p2 = self.run_cli('reconcile', '--session', 'S1')
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn(self.b1, p2.stdout)
        self.assertNotIn('->', p2.stdout)
        self.assertNotIn(self.b2, p2.stdout)   # merged is skipped on the second run
        self.assertEqual((self.show(self.b1)['status'], self.show(self.b2)['status']), ('pr', 'merged'))

    def test_none_several_cross_repo_older_and_no_branch(self):
        after = self.iso_at(self.t0 + 600)
        before = self.iso_at(self.t0 - 3600)   # older than batch name time
        b_none = name_at(self.t0 + 120, 'w1a')
        b_many = name_at(self.t0 + 120, 'w1b')
        b_filt = name_at(self.t0 + 120, 'w1c')
        b_bare = name_at(self.t0 + 120, 'w1d')
        self.put(b_none, status='released', branch='feat-none')
        self.put(b_many, status='released', branch='feat-many')
        self.put(b_filt, status='released', branch='feat-filt')
        self.put(b_bare, status='released')
        self.set_gh(f'''
case "$4" in
  feat-none) echo '[]' ;;
  feat-many) echo '[{{"number":20,"state":"OPEN","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}},{{"number":21,"state":"CLOSED","createdAt":"{after}","headRefOid":"{SHA2}","isCrossRepository":false}}]' ;;
  feat-filt) echo '[{{"number":30,"state":"MERGED","createdAt":"{before}","headRefOid":"{SHA1}","isCrossRepository":false}},{{"number":31,"state":"OPEN","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":true}},{{"number":32,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA2}","isCrossRepository":false}}]' ;;
  *) exit 2 ;;
esac''')
        p = self.run_cli('reconcile', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        by_b = {l.split()[0]: l for l in p.stdout.splitlines()}
        self.assertIn('no PR', by_b[b_none])
        self.assertIn('ambiguous', by_b[b_many])
        self.assertIn('#20', by_b[b_many])
        self.assertIn('#21', by_b[b_many])
        self.assertIn('released -> merged  PR #32', by_b[b_filt])   # dropped older #30 and cross-repo #31
        self.assertIn('no branch', by_b[b_bare].lower())
        self.assertEqual(self.show(b_none)['status'], 'released')
        self.assertEqual(self.show(b_many)['status'], 'released')
        self.assertEqual((self.show(b_filt)['status'], self.show(b_filt)['pr']), ('merged', 32))
        self.assertEqual(self.show(b_bare)['status'], 'released')

    def test_gh_failure_bad_json_and_timeout_leave_unchanged_and_exit_1_after_others(self):
        after = self.iso_at(self.t0 + 600)
        b_fail = name_at(self.t0 + 120, 'w1a')
        b_bad = name_at(self.t0 + 120, 'w1b')
        b_slow = name_at(self.t0 + 120, 'w1c')
        b_ok = name_at(self.t0 + 120, 'w1d')
        self.put(b_fail, status='released', branch='feat-fail')
        self.put(b_bad, status='released', branch='feat-bad')
        self.put(b_slow, status='released', branch='feat-slow')
        self.put(b_ok, status='released', branch='feat-ok')
        self.set_gh(f'''
case "$4" in
  feat-fail) echo "auth error" >&2; exit 1 ;;
  feat-bad) echo "not json" ;;
  feat-slow) sleep 5 ;;
  feat-ok) echo '[{{"number":40,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
esac''')
        env = dict(self.env, FOREMAN_GH_TIMEOUT='0.4')
        p = self.run_cli('reconcile', '--session', 'S1', env=env)
        self.assertEqual(p.returncode, 1)
        for name in (b_fail, b_bad, b_slow):
            self.assertIn(name, p.stderr)
            self.assertNotIn('no PR', p.stdout)
            self.assertEqual(self.show(name)['status'], 'released')
        # other batches still reconciled despite earlier failures
        self.assertIn(f'{b_ok}  released -> merged  PR #40', p.stdout)
        self.assertEqual((self.show(b_ok)['status'], self.show(b_ok)['pr']), ('merged', 40))

    def test_dry_run_single_batch_and_all_sessions(self):
        after = self.iso_at(self.t0 + 600)
        old = name_at(self.t0 - 7200, 'w1a')
        other = name_at(self.t0 - 7200, 'w1b')
        self.put(self.b1, status='released', branch='feat-1')
        self.put(self.b2, status='released', branch='feat-2')
        self.put(old, status='released', branch='feat-old')
        self.put(other, sid='S2', status='released', branch='feat-s2')
        self.set_gh(f'''
case "$4" in
  feat-1) echo '[{{"number":51,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  feat-2) echo '[{{"number":52,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  feat-old) echo '[{{"number":53,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  feat-s2) echo '[{{"number":54,"state":"CLOSED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
esac''')
        # --dry-run writes nothing and says `would`
        p = self.run_cli('reconcile', '--dry-run', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('would', p.stdout)
        self.assertIn(self.b1, p.stdout)
        self.assertIn(self.b2, p.stdout)
        self.assertNotIn(old, p.stdout)   # outside current run scope
        self.assertEqual(self.show(self.b1)['status'], 'released')
        # single batch covers only that one
        p = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.show(self.b1)['status'], self.show(self.b2)['status']), ('merged', 'released'))
        # --all covers every session and earlier runs of this repo
        p = self.run_cli('reconcile', '--all', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.show(self.b2)['status'], 'merged')
        self.assertEqual(state.read_json(self.file(old, sid='S1'))['status'], 'merged')
        self.assertEqual(state.read_json(self.file(other, sid='S2'))['status'], 'closed')

    def test_reconcile_all_reports_and_skips_unreadable_files(self):
        after = self.iso_at(self.t0 + 600)
        old_bad = name_at(self.t0 - 7200, 'w1a')
        s2_bad = name_at(self.t0 - 7200, 'w1b')
        s2_ok = name_at(self.t0 - 7200, 'w1c')
        write(self.file(old_bad, sid='S1'), '{not valid json')
        write(self.file(s2_bad, sid='S2'), '["not-a-dict"]')
        self.put(self.b1, status='released', branch='feat-ok1')
        self.put(s2_ok, sid='S2', status='released', branch='feat-ok2')
        self.set_gh(f'''
case "$4" in
  feat-ok1) echo '[{{"number":71,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  feat-ok2) echo '[{{"number":72,"state":"CLOSED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]' ;;
  *) exit 2 ;;
esac''')
        p = self.run_cli('reconcile', '--all', '--session', 'S1')
        self.assertEqual(p.returncode, 1)
        self.assertIn(old_bad, p.stderr)
        self.assertIn(s2_bad, p.stderr)
        self.assertIn(f'{self.b1}  released -> merged  PR #71', p.stdout)
        self.assertIn(f'{s2_ok}  released -> closed  PR #72', p.stdout)
        self.assertEqual(self.show(self.b1)['status'], 'merged')
        self.assertEqual(state.read_json(self.file(s2_ok, sid='S2'))['status'], 'closed')

    def test_status_changed_meanwhile_does_not_overwrite_and_gh_runs_unlocked(self):
        after = self.iso_at(self.t0 + 600)
        self.put(self.b1, status='released', branch='feat-race')
        # while gh is running, acquire the store lock via batches.py set (proves gh runs outside the lock!)
        # and change status to parked so reconcile must not clobber it
        self.set_gh(f'''
"{sys.executable}" "{BATCHES}" set {self.b1} status=parked reason=worker-stuck --session S1 || exit 9
echo '[{{"number":60,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]'
''')
        p = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.show(self.b1)['status'], 'parked')
        self.assertIn('changed, skipped', p.stdout.lower())

    def test_pr_or_branch_changed_meanwhile_does_not_overwrite(self):
        after = self.iso_at(self.t0 + 600)
        # 1. status stays `pr`, but `pr` changes while gh pr view runs -> write nothing, report changed, skipped
        self.put(self.b1, status='pr', pr=42, branch='feat-pr')
        self.set_gh(f'''
"{sys.executable}" "{BATCHES}" set {self.b1} status=pr pr=99 --session S1 || exit 9
echo '{{"number":42,"state":"CLOSED","headRefName":"feat-pr","headRefOid":"{SHA1}"}}'
''')
        p1 = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p1.returncode, 0, p1.stderr)
        b1 = self.show(self.b1)
        self.assertEqual((b1['status'], b1['pr']), ('pr', 99))
        self.assertIn('changed, skipped', p1.stdout.lower())
        # 2. status stays `released`, `pr` stays unset, but `branch` used for lookup changes -> write nothing
        self.put(self.b2, status='released', branch='feat-old')
        self.set_gh(f'''
"{sys.executable}" "{BATCHES}" set {self.b2} branch=feat-new --session S1 || exit 9
echo '[{{"number":61,"state":"MERGED","createdAt":"{after}","headRefOid":"{SHA1}","isCrossRepository":false}}]'
''')
        p2 = self.run_cli('reconcile', self.b2, '--session', 'S1')
        self.assertEqual(p2.returncode, 0, p2.stderr)
        b2 = self.show(self.b2)
        self.assertEqual((b2['status'], b2['branch'], b2.get('pr')), ('released', 'feat-new', None))
        self.assertIn('changed, skipped', p2.stdout.lower())

    def test_newer_findings_meanwhile_do_not_get_the_older_head(self):
        self.put(self.b1, status='pr', pr=42, branch='feat-pr', pr_rounds=1, findings_sha=SHA1, findings_at=self.t0)
        self.set_gh(f'''
"{sys.executable}" "{BATCHES}" bump {self.b1} pr_rounds sha={'c' * 40} --session S1 || exit 9
echo '{{"number":42,"state":"OPEN","headRefName":"feat-pr","headRefOid":"{SHA2}"}}'
''')
        p = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('changed, skipped', p.stdout)
        self.assertNotIn('pr_head', self.show(self.b1))
        self.assertIn('  wait: ', self.ok('next', self.b1))

    def test_reconcile_usage_and_missing_batch(self):
        self.assertEqual(self.run_cli('reconcile', self.b1, '--all', '--session', 'S1').returncode, 2)
        self.assertEqual(self.run_cli('reconcile', '--bogus', '--session', 'S1').returncode, 2)
        self.assertEqual(self.run_cli('reconcile', self.b1, self.b2, '--session', 'S1').returncode, 2)
        self.assertIn('no batch', self.refused('reconcile', 'missing-batch'))

    def test_reconcile_records_new_head_after_findings_and_ignores_same_head(self):
        self.put(self.b1, status='pr', pr=42, branch='feat-fix', pr_rounds=1,
                 findings_sha=SHA1, findings_at=time.time() - 60)
        # Same head as findings_sha -> still unchanged, next still waits
        self.set_gh(f'echo \'{{"number":42,"state":"OPEN","headRefName":"feat-fix","headRefOid":"{SHA1}"}}\'')
        p1 = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn('unchanged', p1.stdout)
        self.assertIn('  wait: ', self.ok('next', self.b1))
        # Different head pushed -> reconcile records pr_head, next moves to verify
        self.set_gh(f'echo \'{{"number":42,"state":"OPEN","headRefName":"feat-fix","headRefOid":"{SHA2}"}}\'')
        p2 = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn(SHA2[:9], p2.stdout)
        self.assertEqual(self.show(self.b1).get('pr_head'), SHA2)
        self.assertIn('  verify: ', self.ok('next', self.b1))

    def test_reconcile_recognises_new_head_after_first_report_red_ci_bump_with_sha(self):
        self.ok('set', self.b1, 'status=pr', 'pr=42', 'branch=feat-fix')
        self.ok('bump', self.b1, 'pr_rounds', 'sha=' + SHA1)
        self.assertIn('had findings', self.refused('set', self.b1, 'verified_sha=' + SHA1))
        # Still on rejected head -> unchanged, next waits
        self.set_gh(f'echo \'{{"number":42,"state":"OPEN","headRefName":"feat-fix","headRefOid":"{SHA1}"}}\'')
        p1 = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn('unchanged', p1.stdout)
        self.assertIn('  wait: ', self.ok('next', self.b1))
        # Worker pushes new head -> reconcile records pr_head, next moves to verify
        self.set_gh(f'echo \'{{"number":42,"state":"OPEN","headRefName":"feat-fix","headRefOid":"{SHA2}"}}\'')
        p2 = self.run_cli('reconcile', self.b1, '--session', 'S1')
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn(SHA2[:9], p2.stdout)
        self.assertEqual(self.show(self.b1).get('pr_head'), SHA2)
        self.assertIn('  verify: ', self.ok('next', self.b1))


class NextStepTest(unittest.TestCase):
    """Every branch of the pure function batches.next_step(b, limits, now)."""
    LIMITS = {'spec_review_rounds': 3, 'spec_phase_timeout': 60, 'parallel_worker_timeout': 90, 'auto': False}
    B = '20261004-0930-w1a'

    def rec(self, **kw):
        return dict(batches.new_batch(self.B), **kw)

    def step(self, b, now=10_000, **limits):
        lim = dict(self.LIMITS, **limits)
        action, why, cmd = batches.next_step(b, lim, now)
        self.assertNotIn('pr merge', cmd)
        self.assertNotIn('gt merge', cmd)
        return action, why, cmd

    def test_spec_never_sent_finishes_launch(self):
        action, why, cmd = self.step(self.rec(status='spec'))
        self.assertEqual(action, 'launch')
        self.assertIn('stamp', cmd)
        self.assertIn(self.B, cmd)

    def test_worker_working_wait_and_timed_out(self):
        b = self.rec(status='spec', stamps=[['sent', 1000]])
        action, why, cmd = self.step(b, now=1000 + 30 * 60)
        self.assertEqual((action, cmd), ('wait', ''))
        self.assertIn('30m', why)
        action, why, cmd = self.step(b, now=1000 + 60 * 60)
        self.assertEqual(action, 'park')
        self.assertIn('status=parked reason=timed-out', cmd)

    def test_spec_ready_no_round_at_sha_runs_prechecks_and_round_r(self):
        b = self.rec(status='spec', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        action, why, cmd = self.step(b, now=1600)
        self.assertEqual(action, 'review')
        self.assertIn('round 1', why)
        self.assertIn(f'set {self.B} status=review', cmd)
        # round 1 was at SHA1; new SPEC READY is at SHA2 -> round 2
        b2 = self.rec(status='review', sha=SHA2, stamps=[['sent', 1000], ['spec_ready', 1500], ['sent', 1600],
                      ['spec_ready', 2000]],
                      rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0}])
        action, why, cmd = self.step(b2, now=2100)
        self.assertEqual(action, 'review')
        self.assertIn('round 2', why)

    def test_round_in_progress_is_resumed_not_restarted(self):
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        # 1. Chain task done, no reviewer dispatched yet -> dispatch the read-only reviewer (W3.5 step b/c)
        b_chain_done = dict(base, tasks=[
            {'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': True},
            {'kind': 'chain', 'id': 'bg1', 'added': 1600, 'done_at': 1800, 'verdict': False, 'live': False},
        ])
        action, why, cmd = self.step(b_chain_done, now=1900)
        self.assertEqual((action, cmd), ('dispatch-reviewer', ''))
        self.assertIn('read-only reviewer', why.lower())
        self.assertNotIn('pre-check', why.lower())
        # 2. Reviewer verdict in (marked done) and round not recorded yet -> record the round (add-round)
        b_verdict_in = dict(base, tasks=[
            {'kind': 'chain', 'id': 'bg1', 'added': 1600, 'done_at': 1800, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1850, 'done_at': 2000, 'verdict': True, 'live': False},
        ])
        action, why, cmd = self.step(b_verdict_in, now=2100)
        self.assertEqual((action, cmd), ('record-round', ''))
        self.assertIn('add-round', why)
        self.assertNotIn('pre-check', why.lower())
        # 3. Even when worker_time >= spec_phase_timeout, an in-progress round is resumed, not parked/restarted
        timed_stamps = [['sent', 1000], ['spec_ready', 1000 + 60 * 60]]
        self.assertEqual(self.step(dict(b_chain_done, stamps=timed_stamps,
                                        tasks=[{'kind': 'chain', 'id': 'bg1', 'added': 5000, 'done_at': 5100,
                                                'verdict': False, 'live': False}]), now=5200)[0], 'dispatch-reviewer')
        self.assertEqual(self.step(dict(b_verdict_in, stamps=timed_stamps,
                                        tasks=[{'kind': 'reviewer', 'id': 'ag1', 'added': 5000, 'done_at': 5100,
                                                'verdict': True, 'live': False}]), now=5200)[0], 'record-round')
        # 4. Round 2 at same SHA after round 1 explore=none (with `at`): resumes chain-done and verdict-in
        r1_none = {'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none',
                   'crit': 0, 'imp': 0, 'minor': 0, 'at': 3000}
        b_r2_chain = dict(base, rounds=[r1_none], tasks=[
            {'kind': 'chain', 'id': 'bg1', 'added': 1600, 'done_at': 1800, 'verdict': False, 'live': False},
            {'kind': 'chain', 'id': 'bg2', 'added': 3100, 'done_at': 3200, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(b_r2_chain, now=3300)[0], 'dispatch-reviewer')
        b_r2_verdict = dict(base, rounds=[r1_none], tasks=[
            {'kind': 'reviewer', 'id': 'ag3', 'added': 3300, 'done_at': 3500, 'verdict': True, 'live': False},
        ])
        self.assertEqual(self.step(b_r2_verdict, now=3600)[0], 'record-round')
        # 5. Old file with round 1 at SHA1 (no `at`), new spec_ready at SHA2 with chain done -> dispatch-reviewer
        old_r1 = {'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                  'crit': 0, 'imp': 1, 'minor': 0}
        b_old_r2 = self.rec(status='review', sha=SHA2, rounds=[old_r1],
                            stamps=[['sent', 1000], ['spec_ready', 1500], ['sent', 1600], ['spec_ready', 2000]],
                            tasks=[{'kind': 'chain', 'id': 'bg2', 'added': 2100, 'done_at': 2200,
                                    'verdict': False, 'live': False}])
        self.assertEqual(self.step(b_old_r2, now=2300)[0], 'dispatch-reviewer')
        # 6. Only a round with NO chain/reviewer tasks since spec_ready says run pre-checks and start
        b_no_round_tasks = self.rec(status='spec', sha=SHA2, rounds=[old_r1],
                                    stamps=[['sent', 1000], ['spec_ready', 1500], ['sent', 1600], ['spec_ready', 2000]],
                                    tasks=[
                                        {'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': True},
                                        {'kind': 'chain', 'id': 'bg1', 'added': 1550, 'done_at': 1580, 'verdict': False, 'live': False},
                                        {'kind': 'reviewer', 'id': 'ag1', 'added': 1585, 'done_at': 1595, 'verdict': True, 'live': False},
                                        {'kind': 'timer', 'id': 'tm1', 'added': 2005, 'verdict': False, 'live': False},
                                    ])
        action, why, cmd = self.step(b_no_round_tasks, now=2100)
        self.assertEqual(action, 'review')
        self.assertIn('pre-check', why.lower())
        self.assertIn(f'set {self.B} status=review', cmd)

    def test_live_chain_or_reviewer_waits_and_over_20m_redispatches_once(self):
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        # live chain -> wait
        b_chain = dict(base, tasks=[{'kind': 'chain', 'id': 'bg1', 'added': 1600, 'verdict': False, 'live': True}])
        action, why, cmd = self.step(b_chain, now=1600 + 25 * 60)
        self.assertEqual((action, cmd), ('wait', ''))
        self.assertIn('chain:bg1', why)
        # live reviewer under 20 min -> wait
        b_rev = dict(base, tasks=[{'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': True}])
        self.assertEqual(self.step(b_rev, now=1600 + 1199)[0], 'wait')
        # live reviewer >= 20 min without verdict -> re-dispatch once
        action, why, cmd = self.step(b_rev, now=1600 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('ag1', why)
        self.assertIn(f'task {self.B} done ag1', cmd)
        # live reviewer already has verdict -> stop task
        b_done = dict(base, tasks=[{'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': True, 'live': True}])
        action, _, cmd = self.step(b_done, now=1600 + 1300)
        self.assertEqual(action, 'stop-task')
        self.assertIn(f'task {self.B} done ag1', cmd)
        # already re-dispatched once in this round and 2nd reviewer also >20m -> 1st failed round doesn't count
        b_twice = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': True},
        ])
        action, _, cmd = self.step(b_twice, now=2900 + 1200)
        self.assertEqual(action, 'record-failed-round')
        self.assertIn('explore=none', cmd)
        # second round that produces no verdict -> park review-failed
        b_twice_2 = dict(b_twice, rounds=[{'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none',
                                           'crit': 0, 'imp': 0, 'minor': 0}])
        action, _, cmd = self.step(b_twice_2, now=2900 + 1200)
        self.assertEqual(action, 'park')
        self.assertIn('reason=review-failed', cmd)

    def test_last_round_at_sha_pass_revise_and_no_pass(self):
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        # pass: explore=pass, crit=imp=0
        b_pass = dict(base, rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass',
                                     'crit': 0, 'imp': 0, 'minor': 2}])
        action, _, cmd = self.step(b_pass, now=2000)
        self.assertEqual(action, 'pass')
        self.assertIn(f'set {self.B} status=passed reviewed_sha={SHA1}', cmd)
        # not a pass (explore=revise or crit/imp > 0) with rounds remaining -> revise
        for r in ({'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0},
                  {'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass', 'crit': 1, 'imp': 0, 'minor': 0}):
            action, _, cmd = self.step(dict(base, rounds=[r]), now=2000)
            self.assertEqual(action, 'revise')
            self.assertIn(f'stamp {self.B} sent', cmd)
        # rounds used up -> park no-pass
        three = [{'r': i, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0}
                 for i in (1, 2, 3)]
        action, _, cmd = self.step(dict(base, rounds=three), now=2000)
        self.assertEqual(action, 'park')
        self.assertIn('reason=no-pass', cmd)
        # a round with explore=none does NOT count toward spec_review_rounds
        two_plus_none = [
            {'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none', 'crit': 0, 'imp': 0, 'minor': 0},
            {'r': 2, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0},
            {'r': 3, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0},
        ]
        self.assertEqual(self.step(dict(base, rounds=two_plus_none), now=2000)[0], 'revise')
        # 2 explore=none rounds -> park review-failed
        two_none = [{'r': i, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none', 'crit': 0, 'imp': 0, 'minor': 0}
                    for i in (1, 2)]
        action, _, cmd = self.step(dict(base, rounds=two_none), now=2000)
        self.assertEqual(action, 'park')
        self.assertIn('reason=review-failed', cmd)

    def test_comment_round_exempt_from_both_bounds_and_parks_comment_failed(self):
        # already used 60m worker time AND 3 review rounds before comment_sent
        three = [{'r': i, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass' if i == 3 else 'revise',
                  'crit': 0, 'imp': 0 if i == 3 else 1, 'minor': 0} for i in (1, 2, 3)]
        working = self.rec(status='review', sha=SHA1, rounds=three,
                           stamps=[['sent', 1000], ['spec_ready', 1000 + 60 * 60], ['passed', 5000],
                                   ['comment_sent', 6000]])
        # exempt from spec_phase_timeout (60m already spent): waits up to parallel_worker_timeout (90m)
        action, _, cmd = self.step(working, now=6000 + 80 * 60)
        self.assertEqual((action, cmd), ('wait', ''))
        # exceeds parallel_worker_timeout -> parks comment-failed
        action, _, cmd = self.step(working, now=6000 + 90 * 60)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)
        # comment round passes on round 4 (exempt from spec_review_rounds=3) -> pass
        passed_cr = dict(working, sha=SHA2, stamps=working['stamps'] + [['spec_ready', 7000]],
                         rounds=three + [{'r': 4, 'sha': SHA2, 'entry': 1, 'fallthrough': [], 'explore': 'pass',
                                          'crit': 0, 'imp': 0, 'minor': 0}])
        action, _, cmd = self.step(passed_cr, now=7100)
        self.assertEqual(action, 'pass')
        self.assertIn(f'set {self.B} status=passed reviewed_sha={SHA2}', cmd)
        # comment round fails on round 4 -> parks comment-failed (not no-pass)
        failed_cr = dict(working, sha=SHA2, stamps=working['stamps'] + [['spec_ready', 7000]],
                         rounds=three + [{'r': 4, 'sha': SHA2, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                                          'crit': 0, 'imp': 1, 'minor': 0}])
        action, _, cmd = self.step(failed_cr, now=7100)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)

    def test_comment_round_with_status_still_passed_follows_comment_round_rules(self):
        # status is still `passed` (with reviewed_sha set) while a comment_sent stamp is open
        three = [{'r': i, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass' if i == 3 else 'revise',
                  'crit': 0, 'imp': 0 if i == 3 else 1, 'minor': 0} for i in (1, 2, 3)]
        working = self.rec(status='passed', sha=SHA1, reviewed_sha=SHA1, rounds=three,
                           stamps=[['sent', 1000], ['spec_ready', 1000 + 60 * 60], ['passed', 5000],
                                   ['comment_sent', 6000]])
        for auto in (False, True):
            action, _, cmd = self.step(working, now=6000 + 80 * 60, auto=auto)
            self.assertEqual((action, cmd), ('wait', ''), f'auto={auto}')
            action, _, cmd = self.step(working, now=6000 + 90 * 60, auto=auto)
            self.assertEqual(action, 'park', f'auto={auto}')
            self.assertIn('reason=comment-failed', cmd)
        # SPEC READY on a new SHA while status is still `passed` -> review (not checkpoint/release)
        ready = dict(working, sha=SHA2, stamps=working['stamps'] + [['spec_ready', 7000]])
        for auto in (False, True):
            action, _, cmd = self.step(ready, now=7100, auto=auto)
            self.assertEqual(action, 'review', f'auto={auto}')
            self.assertIn(f'set {self.B} status=review', cmd)
        # comment round passes -> pass command; fails -> park comment-failed
        passed_cr = dict(ready, rounds=three + [{'r': 4, 'sha': SHA2, 'entry': 1, 'fallthrough': [],
                                                'explore': 'pass', 'crit': 0, 'imp': 0, 'minor': 0}])
        action, _, cmd = self.step(passed_cr, now=7100, auto=False)
        self.assertEqual(action, 'pass')
        self.assertIn(f'set {self.B} status=passed reviewed_sha={SHA2}', cmd)
        failed_cr = dict(ready, rounds=three + [{'r': 4, 'sha': SHA2, 'entry': 1, 'fallthrough': [],
                                                'explore': 'revise', 'crit': 0, 'imp': 1, 'minor': 0}])
        action, _, cmd = self.step(failed_cr, now=7100, auto=True)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)
        # once a later `passed` stamp closes the comment round, normal checkpoint/release resumes
        closed_cr = dict(passed_cr, reviewed_sha=SHA2, stamps=passed_cr['stamps'] + [['passed', 7200]])
        self.assertEqual(self.step(closed_cr, now=7300, auto=False)[0], 'checkpoint')
        self.assertEqual(self.step(closed_cr, now=7300, auto=True)[0], 'release')

    def test_comment_round_same_sha_does_not_reuse_original_pass(self):
        # Fix 1: after comment_sent and a new SPEC READY at the SAME sha, only a round recorded AFTER comment_sent counts
        orig = {'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass', 'crit': 0, 'imp': 0, 'minor': 0,
                'at': 1550}
        b = self.rec(status='review', sha=SHA1, rounds=[orig],
                     stamps=[['sent', 1000], ['spec_ready', 1500], ['passed', 1600],
                             ['comment_sent', 2000], ['spec_ready', 2500]])
        action, _, cmd = self.step(b, now=2600)
        self.assertEqual(action, 'review')
        self.assertIn(f'set {self.B} status=review', cmd)
        # also when status is still `passed` with comment_sent open at same sha
        b_st_passed = dict(b, status='passed', reviewed_sha=SHA1)
        self.assertEqual(self.step(b_st_passed, now=2600)[0], 'review')
        # round recorded AFTER comment_sent at the same sha counts (pass -> pass, revise -> park comment-failed)
        after_pass = dict(b, rounds=[orig, {'r': 2, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass',
                                            'crit': 0, 'imp': 0, 'minor': 0, 'at': 2600}])
        action, _, cmd = self.step(after_pass, now=2700)
        self.assertEqual(action, 'pass')
        self.assertIn(f'set {self.B} status=passed reviewed_sha={SHA1}', cmd)
        after_fail = dict(b, rounds=[orig, {'r': 2, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                                            'crit': 0, 'imp': 1, 'minor': 0, 'at': 2600}])
        action, _, cmd = self.step(after_fail, now=2700)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)
        # old batch file without `at` on rounds still loads, falling back to the round-at-sha rule
        old_orig = {'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass', 'crit': 0, 'imp': 0, 'minor': 0}
        b_old_new_sha = dict(b, sha=SHA2, rounds=[old_orig])
        self.assertEqual(self.step(b_old_new_sha, now=2600)[0], 'review')
        b_old_same_sha = dict(b, sha=SHA1, rounds=[old_orig])
        self.assertEqual(self.step(b_old_same_sha, now=2600)[0], 'pass')
        # normal round with `at` before a later spec_ready at the same sha also does not reuse the earlier round
        b_norm = self.rec(status='review', sha=SHA1,
                          rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                                   'crit': 0, 'imp': 1, 'minor': 0, 'at': 1550}],
                          stamps=[['sent', 1000], ['spec_ready', 1500], ['sent', 1700], ['spec_ready', 2000]])
        self.assertEqual(self.step(b_norm, now=2100)[0], 'review')

    def test_spec_ready_at_or_over_timeout_parks_before_review_but_keeps_pass(self):
        # Fix 2: worker_time >= spec_phase_timeout at spec_ready, outside comment round, no round run/running -> park timed-out
        timed = self.rec(status='spec', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1000 + 60 * 60]])
        action, _, cmd = self.step(timed, now=1000 + 60 * 60 + 10)
        self.assertEqual(action, 'park')
        self.assertIn('reason=timed-out', cmd)
        # a round currently running is not discarded by the clock -> wait
        running = dict(timed, status='review',
                       tasks=[{'kind': 'chain', 'id': 'bg1', 'added': 5000, 'verdict': False, 'live': True}])
        self.assertEqual(self.step(running, now=5100)[0], 'wait')
        # a pass already returned by a round is NOT discarded by the clock -> pass
        passed = dict(timed, status='review',
                      rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass',
                               'crit': 0, 'imp': 0, 'minor': 0, 'at': 5000}])
        action, _, cmd = self.step(passed, now=5100)
        self.assertEqual(action, 'pass')
        self.assertIn(f'set {self.B} status=passed reviewed_sha={SHA1}', cmd)
        # a failed no-verdict round at timeout also parks timed-out instead of starting another round
        no_verdict = dict(timed, status='review',
                          rounds=[{'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none',
                                   'crit': 0, 'imp': 0, 'minor': 0, 'at': 5000}])
        action, _, cmd = self.step(no_verdict, now=5100)
        self.assertEqual(action, 'park')
        self.assertIn('reason=timed-out', cmd)
        # inside a comment round, spec_phase_timeout does not apply -> review
        in_cr = self.rec(status='review', sha=SHA2,
                         stamps=[['sent', 1000], ['spec_ready', 1000 + 60 * 60], ['passed', 5000],
                                 ['comment_sent', 6000], ['spec_ready', 6500]])
        self.assertEqual(self.step(in_cr, now=6600)[0], 'review')
        # audit check: spec_ready outside comment round with spec_review_rounds already exhausted -> park no-pass
        three = [{'r': i, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                  'crit': 0, 'imp': 1, 'minor': 0, 'at': 1500 + i * 10} for i in (1, 2, 3)]
        over_rounds = self.rec(status='review', sha=SHA2, rounds=three,
                               stamps=[['sent', 1000], ['spec_ready', 1200], ['sent', 2000], ['spec_ready', 2200]])
        action, _, cmd = self.step(over_rounds, now=2300)
        self.assertEqual(action, 'park')
        self.assertIn('reason=no-pass', cmd)
        # audit check: stopped during comment round past parallel_worker_timeout -> park comment-failed
        cr_stopped = self.rec(status='review', sha=SHA1,
                              stamps=[['sent', 1000], ['spec_ready', 1500], ['passed', 1600],
                                      ['comment_sent', 2000], ['stopped', 2000 + 90 * 60]])
        action, _, cmd = self.step(cr_stopped, now=2000 + 90 * 60 + 5)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)

    def test_reviewer_redispatch_is_per_round_at_same_sha(self):
        # Fix 3: a second round at the SAME sha gets its own re-dispatch (count failed reviewers only since max(spec_ready, last_round.at))
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]],
                        rounds=[{'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none',
                                 'crit': 0, 'imp': 0, 'minor': 0, 'at': 4150}])
        r2_first = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag3', 'added': 4200, 'verdict': False, 'live': True},
        ])
        action, why, cmd = self.step(r2_first, now=4200 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('ag3', why)
        self.assertIn(f'task {self.B} done ag3', cmd)
        # second reviewer in round 2 also timing out -> park review-failed (2nd round with no verdict)
        r2_second = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag3', 'added': 4200, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag4', 'added': 5500, 'verdict': False, 'live': True},
        ])
        action, _, cmd = self.step(r2_second, now=5500 + 1200)
        self.assertEqual(action, 'park')
        self.assertIn('reason=review-failed', cmd)
        # once ag4 is also marked done without verdict (no live reviewers), still parks review-failed
        r2_both_done = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag3', 'added': 4200, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag4', 'added': 5500, 'verdict': False, 'live': False},
        ])
        action, _, cmd = self.step(r2_both_done, now=6800)
        self.assertEqual(action, 'park')
        self.assertIn('reason=review-failed', cmd)

    def test_parallel_reviewers_have_independent_retries_and_never_loop(self):
        # W3.5 step 2c: parallel reviewers each get their own single re-dispatch (never consuming another slot's)
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        # 1. opus times out while sonnet is still under 20m -> redispatch opus (with replaces=opus hint)
        t_both = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': True},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': True},
        ])
        action, why, cmd = self.step(t_both, now=1600 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('opus1', why)
        self.assertIn('replaces=opus1', why)
        self.assertIn(f'task {self.B} done opus1', cmd)
        # 2. opus1 replaced by opus2 (replaces=opus1); then sonnet1 hits 20m -> sonnet1 STILL gets its 1 re-dispatch
        t_sonnet_to = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': True},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': True, 'replaces': 'opus1'},
        ])
        action, why, cmd = self.step(t_sonnet_to, now=1650 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        self.assertIn('replaces=sonnet1', why)
        self.assertIn(f'task {self.B} done sonnet1', cmd)
        # 3. even after BOTH opus1 and opus2 failed, sonnet1 still has its 1 re-dispatch
        t_opus_exhausted = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': True},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 1700, 'verdict': False, 'live': False, 'replaces': 'opus1'},
        ])
        action, why, cmd = self.step(t_opus_exhausted, now=1650 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        # 4. opus slot exhausted and sonnet1 died fast (not yet replaced, no live reviewers) -> redispatch sonnet1
        t_sonnet_dead_once = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 1700, 'verdict': False, 'live': False, 'replaces': 'opus1'},
        ])
        action, why, _ = self.step(t_sonnet_dead_once, now=2000)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        self.assertIn('replaces=sonnet1', why)
        # 5. opus2 (re-dispatch) hits 20m while sonnet2 is STILL running -> stop-task opus2, do NOT re-dispatch or fail round
        t_opus2_to_sonnet_live = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': True, 'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 3500, 'verdict': False, 'live': True, 'replaces': 'sonnet1'},
        ])
        action, why, cmd = self.step(t_opus2_to_sonnet_live, now=2810 + 1200)
        self.assertEqual(action, 'stop-task')
        self.assertIn('opus2', why)
        self.assertIn(f'task {self.B} done opus2', cmd)
        # 6. opus2 hits 20m while sonnet already returned a verdict -> stop-task opus2 (never record failed round)
        t_opus2_to_sonnet_verdict = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': True, 'live': False},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': True, 'replaces': 'opus1'},
        ])
        action, why, cmd = self.step(t_opus2_to_sonnet_verdict, now=2810 + 1200)
        self.assertEqual(action, 'stop-task')
        self.assertIn(f'task {self.B} done opus2', cmd)
        # 7. both slots exhaust their single retry (sonnet2 also hits 20m) -> record-failed-round / park review-failed / comment-failed
        t_all_exhausted_live = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 3500, 'verdict': False, 'live': True, 'replaces': 'sonnet1'},
        ])
        action, _, cmd = self.step(t_all_exhausted_live, now=3500 + 1200)
        self.assertEqual(action, 'record-failed-round')
        self.assertIn('explore=none', cmd)
        # 2nd failed round -> park review-failed
        t_all_exhausted_r2 = dict(t_all_exhausted_live,
                                  rounds=[{'r': 1, 'sha': SHA1, 'entry': 0, 'fallthrough': [], 'explore': 'none',
                                           'crit': 0, 'imp': 0, 'minor': 0, 'at': 1550}])
        action, _, cmd = self.step(t_all_exhausted_r2, now=3500 + 1200)
        self.assertEqual(action, 'park')
        self.assertIn('reason=review-failed', cmd)
        # comment round -> park comment-failed
        t_all_exhausted_cr = dict(t_all_exhausted_live,
                                  stamps=[['sent', 1000], ['spec_ready', 1200], ['passed', 1300],
                                          ['comment_sent', 1400], ['spec_ready', 1500]])
        action, _, cmd = self.step(t_all_exhausted_cr, now=3500 + 1200)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)
        # all 4 marked done with no verdict -> record-failed-round
        t_all_dead = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1650, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 3500, 'verdict': False, 'live': False, 'replaces': 'sonnet1'},
        ])
        self.assertEqual(self.step(t_all_dead, now=5000)[0], 'record-failed-round')
        # 8. N=3 parallel reviewers dispatched together: each slot gets 1 retry, then round fails
        t_n3 = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'r1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r2', 'added': 1601, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r3', 'added': 1602, 'verdict': False, 'live': True},
            {'kind': 'reviewer', 'id': 'r1b', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'r1'},
            {'kind': 'reviewer', 'id': 'r2b', 'added': 2820, 'verdict': False, 'live': False, 'replaces': 'r2'},
        ])
        action, why, _ = self.step(t_n3, now=1602 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('r3', why)
        t_n3_done = dict(base, tasks=t_n3['tasks'][:-3] + [
            {'kind': 'reviewer', 'id': 'r3', 'added': 1602, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r1b', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'r1'},
            {'kind': 'reviewer', 'id': 'r2b', 'added': 2820, 'verdict': False, 'live': False, 'replaces': 'r2'},
            {'kind': 'reviewer', 'id': 'r3b', 'added': 4100, 'verdict': False, 'live': True, 'replaces': 'r3'},
        ])
        self.assertEqual(self.step(t_n3_done, now=4100 + 1200)[0], 'record-failed-round')
        # 9. Never endless re-dispatch: chained replacement, forked replacement, or post-exhaustion root
        for extra_tasks in (
            # chained opus3 replaces opus2
            [
                {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
                {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'opus1'},
                {'kind': 'reviewer', 'id': 'opus3', 'added': 4020, 'verdict': False, 'live': True, 'replaces': 'opus2'},
            ],
            # forked opus3 also replaces opus1
            [
                {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
                {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'opus1'},
                {'kind': 'reviewer', 'id': 'opus3', 'added': 4020, 'verdict': False, 'live': True, 'replaces': 'opus1'},
            ],
            # brand-new unmarked root added AFTER opus1/opus2 already exhausted
            [
                {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'verdict': False, 'live': False},
                {'kind': 'reviewer', 'id': 'opus2', 'added': 2810, 'verdict': False, 'live': False, 'replaces': 'opus1'},
                {'kind': 'reviewer', 'id': 'rogue', 'added': 4020, 'verdict': False, 'live': True},
            ],
        ):
            action, _, _ = self.step(dict(base, tasks=extra_tasks), now=4020 + 1200)
            self.assertEqual(action, 'record-failed-round', extra_tasks)
        # 10. Single reviewer WITH replaces= behaves identically to single reviewer without it
        t_single_rep = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': True, 'replaces': 'ag1'},
        ])
        self.assertEqual(self.step(t_single_rep, now=2900 + 1200)[0], 'record-failed-round')

    def test_parallel_reviewers_both_failed_before_redispatch_and_done_at_rules(self):
        base = self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]])
        # 1. Both parallel reviewers overlap and fail before ANY re-dispatch (no replaces links yet)
        both_failed = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'done_at': 2000, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1605, 'done_at': 2010, 'verdict': False, 'live': False},
        ])
        action, why, _ = self.step(both_failed, now=2100)
        self.assertEqual(action, 'redispatch')
        self.assertIn('opus1', why)
        self.assertIn('replaces=opus1', why)
        # After replacing opus1 (while opus2 is live, and also if opus2 already failed) -> redispatch sonnet1
        for opus2 in (
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'verdict': False, 'live': True, 'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'done_at': 2500, 'verdict': False, 'live': False,
             'replaces': 'opus1'},
        ):
            action, why, _ = self.step(dict(base, tasks=both_failed['tasks'] + [opus2]), now=2600)
            self.assertEqual(action, 'redispatch', opus2)
            self.assertIn('sonnet1', why)
            self.assertIn('replaces=sonnet1', why)
        # Once both replacements fail -> record-failed-round (both live timeout and marked done)
        both_replaced_live = dict(base, tasks=both_failed['tasks'] + [
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'done_at': 2500, 'verdict': False, 'live': False,
             'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 2600, 'verdict': False, 'live': True,
             'replaces': 'sonnet1'},
        ])
        action, _, cmd = self.step(both_replaced_live, now=2600 + 1200)
        self.assertEqual(action, 'record-failed-round')
        self.assertIn('explore=none', cmd)
        both_replaced_done = dict(base, tasks=both_failed['tasks'] + [
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'done_at': 2500, 'verdict': False, 'live': False,
             'replaces': 'opus1'},
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 2600, 'done_at': 3800, 'verdict': False, 'live': False,
             'replaces': 'sonnet1'},
        ])
        self.assertEqual(self.step(both_replaced_done, now=3900)[0], 'record-failed-round')
        # First failed fast while overlapping second is still live and hits 20m -> redispatch second (not fail round)
        first_dead_second_to = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'opus1', 'added': 1600, 'done_at': 2000, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'sonnet1', 'added': 1605, 'verdict': False, 'live': True},
        ])
        action, why, cmd = self.step(first_dead_second_to, now=1605 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        self.assertIn(f'task {self.B} done sonnet1', cmd)
        # Parallel replacements that forget replaces= still consume the failed slots and stay bounded
        unmarked_par = dict(base, tasks=both_failed['tasks'] + [
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'done_at': 2500, 'verdict': False, 'live': False},
        ])
        action, why, _ = self.step(unmarked_par, now=2600)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        unmarked_par_done = dict(base, tasks=unmarked_par['tasks'] + [
            {'kind': 'reviewer', 'id': 'sonnet2', 'added': 2600, 'done_at': 3000, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(unmarked_par_done, now=3100)[0], 'record-failed-round')
        # 2. Sequential retry without replaces= marker (done_at <= next.added) -> used up after two, never loops
        seq_live = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'done_at': 2800, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2800, 'verdict': False, 'live': True},
        ])
        self.assertEqual(self.step(seq_live, now=2800 + 1200)[0], 'record-failed-round')
        seq_done = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'done_at': 2800, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'done_at': 4100, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(seq_done, now=4200)[0], 'record-failed-round')
        # Forgotten marker on a 3rd reviewer after sequential retry must not create a new slot
        seq_third_live = dict(base, tasks=seq_done['tasks'] + [
            {'kind': 'reviewer', 'id': 'ag3', 'added': 4200, 'verdict': False, 'live': True},
        ])
        self.assertEqual(self.step(seq_third_live, now=4200 + 1200)[0], 'record-failed-round')
        seq_third_done = dict(base, tasks=seq_done['tasks'] + [
            {'kind': 'reviewer', 'id': 'ag3', 'added': 4200, 'done_at': 4500, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(seq_third_done, now=4600)[0], 'record-failed-round')
        # 3. Old file without done_at -> today's rule (two failed = used up, never loops)
        old_two_failed = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 1605, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(old_two_failed, now=2100)[0], 'record-failed-round')
        old_one_live = dict(base, tasks=[
            {'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'ag2', 'added': 1605, 'verdict': False, 'live': True},
        ])
        self.assertEqual(self.step(old_one_live, now=1605 + 1200)[0], 'record-failed-round')
        # 4. Comment round with both parallel reviewers failed -> redispatch (not park), then park once both exhausted
        cr_stamps = [['sent', 1000], ['spec_ready', 1200], ['passed', 1300],
                     ['comment_sent', 1400], ['spec_ready', 1500]]
        cr_both_failed = dict(both_failed, stamps=cr_stamps)
        action, why, _ = self.step(cr_both_failed, now=2100)
        self.assertEqual(action, 'redispatch')
        self.assertIn('opus1', why)
        cr_second = dict(cr_both_failed, tasks=both_failed['tasks'] + [
            {'kind': 'reviewer', 'id': 'opus2', 'added': 2100, 'done_at': 2500, 'verdict': False, 'live': False,
             'replaces': 'opus1'},
        ])
        action, why, _ = self.step(cr_second, now=2600)
        self.assertEqual(action, 'redispatch')
        self.assertIn('sonnet1', why)
        cr_exhausted = dict(both_replaced_done, stamps=cr_stamps)
        action, _, cmd = self.step(cr_exhausted, now=3900)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)
        # Old file without done_at in a comment round still parks comment-failed
        cr_old = dict(old_two_failed, stamps=cr_stamps)
        action, _, cmd = self.step(cr_old, now=2100)
        self.assertEqual(action, 'park')
        self.assertIn('reason=comment-failed', cmd)

    def test_stopped_resumes_or_parks_by_bounces(self):
        b0 = self.rec(status='spec', bounces=0, stamps=[['sent', 1000], ['stopped', 1200]])
        action, _, cmd = self.step(b0, now=1300)
        self.assertEqual(action, 'resume')
        self.assertIn(f'bump {self.B} bounces', cmd)
        b1 = dict(b0, bounces=1)
        self.assertEqual(self.step(b1, now=1300)[0], 'resume')
        b2 = dict(b0, bounces=2)
        action, _, cmd = self.step(b2, now=1300)
        self.assertEqual(action, 'park')
        self.assertIn('reason=bounces', cmd)
        # second stop without SPEC READY parks spec-incomplete even with bounces=1
        b_two_stops = self.rec(status='spec', bounces=1,
                               stamps=[['sent', 1000], ['stopped', 1200], ['sent', 1300], ['stopped', 1400]])
        action, _, cmd = self.step(b_two_stops, now=1500)
        self.assertEqual(action, 'park')
        self.assertIn('reason=spec-incomplete', cmd)

    def test_passed_auto_vs_manual(self):
        b = self.rec(status='passed', reviewed_sha=SHA1)
        action, _, cmd = self.step(b, auto=True)
        self.assertEqual(action, 'release')
        self.assertIn(f'hooks.py release {self.B} {SHA1}', cmd)
        action, _, cmd = self.step(b, auto=False)
        self.assertEqual(action, 'checkpoint')
        self.assertIn(f'table checkpoint {batches.wave_of(self.B)}', cmd)

    def test_released_wait_or_reconcile(self):
        b = self.rec(status='released', branch='feat', stamps=[['sent', 1000], ['ended', 2000]],
                     tasks=[{'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': True}])
        action, _, cmd = self.step(b, now=2000 + 30 * 60)
        self.assertEqual(action, 'wait')
        self.assertIn(f'reconcile {self.B}', cmd)
        # past parallel_worker_timeout -> reconcile
        action, _, cmd = self.step(b, now=2000 + 90 * 60)
        self.assertEqual(action, 'reconcile')
        self.assertIn(f'reconcile {self.B}', cmd)
        # worker already done while status is still released -> reconcile immediately
        b_done = dict(b, tasks=[{'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': False}])
        self.assertEqual(self.step(b_done, now=2100)[0], 'reconcile')

    def test_pr_verify_then_audit_and_never_prints_merge(self):
        b = self.rec(status='pr', pr=42)
        action, why, cmd = self.step(b)
        self.assertEqual(action, 'verify')
        self.assertIn('gh pr view 42', cmd)
        self.assertNotRegex(cmd, r'\bmerge\b')
        b_ver = dict(b, verified_sha=SHA2)
        for auto in (False, True):
            action, why, cmd = self.step(b_ver, auto=auto)
            self.assertEqual(action, 'audit')
            self.assertEqual(cmd, '')   # never prints a command that merges
            self.assertIn(SHA2[:9], why)
        # pr_rounds cap (round 6 stops)
        b_cap = dict(b, pr_rounds=6)
        self.assertEqual(self.step(b_cap)[0], 'stop')
        # W4.2b live reviewer waiting and >20m redispatch
        b_rev = dict(b_ver, tasks=[{'kind': 'reviewer', 'id': 'r1', 'added': 1000, 'verdict': False, 'live': True}])
        self.assertEqual(self.step(b_rev, now=1500)[0], 'wait')
        self.assertEqual(self.step(b_rev, now=1000 + 1200)[0], 'redispatch')

    def test_pr_w42b_reviewer_second_timeout_stops_per_head_with_old_file_fallback(self):
        # Fix 4: W4.2b allows one re-dispatch per PR head (since verified_at); second timeout -> stop
        b = self.rec(status='pr', pr=42, verified_sha=SHA2, verified_at=3000, pr_at=2000,
                     tasks=[
                         {'kind': 'reviewer', 'id': 'spec-r', 'added': 1500, 'verdict': False, 'live': False},
                         {'kind': 'reviewer', 'id': 'old-head-r', 'added': 2500, 'verdict': False, 'live': False},
                         {'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': False, 'live': True},
                     ])
        # prior failed reviewers before verified_at do not count -> r1 gets its 1 re-dispatch
        action, why, cmd = self.step(b, now=3100 + 1200)
        self.assertEqual(action, 'redispatch')
        self.assertIn('r1', why)
        # re-dispatched r2 also passes 20m -> stop (leave PR open with a note and list in run report)
        b2 = dict(b, tasks=[
            {'kind': 'reviewer', 'id': 'spec-r', 'added': 1500, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r2', 'added': 4400, 'verdict': False, 'live': True},
        ])
        action, why, cmd = self.step(b2, now=4400 + 1200)
        self.assertEqual(action, 'stop')
        self.assertIn('r2', why)
        self.assertIn('run report', why)
        self.assertIn(f'task {self.B} done r2', cmd)
        # after r2 is marked done, still stop at this head (does not regress to audit)
        b2_done = dict(b, tasks=[
            {'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r2', 'added': 4400, 'verdict': False, 'live': False},
        ])
        self.assertEqual(self.step(b2_done, now=5700)[0], 'stop')
        # new PR head (new verified_at) resets the per-head count -> audit / fresh re-dispatch
        b_new_head = dict(b2_done, verified_sha=SHA1, verified_at=6000)
        self.assertEqual(self.step(b_new_head, now=6100)[0], 'audit')
        # old file without verified_at: count since batch became pr (pr_at / ended), else all no-verdict reviewers
        old_with_pr = self.rec(status='pr', pr=42, verified_sha=SHA2, stamps=[['sent', 1000], ['ended', 2000]],
                               tasks=[
                                   {'kind': 'reviewer', 'id': 'spec-r', 'added': 1500, 'verdict': False, 'live': False},
                                   {'kind': 'reviewer', 'id': 'r1', 'added': 2100, 'verdict': False, 'live': True},
                               ])
        self.assertEqual(self.step(old_with_pr, now=2100 + 1200)[0], 'redispatch')
        old_with_pr_2 = dict(old_with_pr, tasks=[
            {'kind': 'reviewer', 'id': 'spec-r', 'added': 1500, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r1', 'added': 2100, 'verdict': False, 'live': False},
            {'kind': 'reviewer', 'id': 'r2', 'added': 3400, 'verdict': False, 'live': True},
        ])
        self.assertEqual(self.step(old_with_pr_2, now=3400 + 1200)[0], 'stop')
        old_bare = self.rec(status='pr', pr=42, verified_sha=SHA2,
                            tasks=[
                                {'kind': 'reviewer', 'id': 'r1', 'added': 1000, 'verdict': False, 'live': False},
                                {'kind': 'reviewer', 'id': 'r2', 'added': 2300, 'verdict': False, 'live': True},
                            ])
        self.assertEqual(self.step(old_bare, now=2300 + 1200)[0], 'stop')

    def test_pr_rounds_cap_stops_before_reviewer_and_verification_branches(self):
        # After 5th send (pr_rounds=5, not stopped): verify and audit still work
        self.assertEqual(self.step(self.rec(status='pr', pr=42, pr_rounds=5), now=5000)[0], 'verify')
        self.assertEqual(self.step(self.rec(status='pr', pr=42, pr_rounds=5, verified_sha=SHA2), now=5000)[0], 'audit')
        # Round 6 stop recorded (pr_rounds=5, pr_stopped=True) OR legacy pr_rounds>=6 -> stop before reviewer/verify
        for cap_fields in ({'pr_rounds': 5, 'pr_stopped': True}, {'pr_rounds': 6}):
            b_ver = self.rec(status='pr', pr=42, verified_sha=SHA2, **cap_fields)
            action, why, cmd = self.step(b_ver, now=5000)
            self.assertEqual((action, cmd), ('stop', ''), cap_fields)
            self.assertIn('W4.4', why)
            for vsha in (None, SHA2):
                for verdict, age in ((False, 100), (False, 1300), (True, 100)):
                    extra = {'verified_sha': vsha} if vsha else {}
                    b_live = self.rec(status='pr', pr=42,
                                      tasks=[{'kind': 'reviewer', 'id': 'r9', 'added': 1000, 'verdict': verdict, 'live': True}],
                                      **cap_fields, **extra)
                    action, why, cmd = self.step(b_live, now=1000 + age)
                    self.assertEqual(action, 'stop', (cap_fields, vsha, verdict, age))
                    self.assertIn('r9', why, (cap_fields, vsha, verdict, age))
                    self.assertIn(f'task {self.B} done r9', cmd, (cap_fields, vsha, verdict, age))

    def test_pr_findings_waits_for_new_report_or_head_with_timeout(self):
        b = self.rec(status='pr', pr=42, pr_rounds=1, findings_sha=SHA1, findings_at=5000)
        # Under parallel_worker_timeout (90m) -> wait
        action, why, cmd = self.step(b, now=5000 + 30 * 60)
        self.assertEqual((action, cmd), ('wait', ''))
        self.assertIn(SHA1[:9], why)
        self.assertIn('1h00m', why)
        # Even if verified_sha was somehow set to findings_sha (or abbreviation), it is ignored -> still wait
        b_same = dict(b, verified_sha=SHA1[:12])
        self.assertEqual(self.step(b_same, now=5000 + 30 * 60)[0], 'wait')
        # At/past parallel_worker_timeout -> check on the worker
        action, why, cmd = self.step(b, now=5000 + 90 * 60)
        self.assertEqual(action, 'check-worker')
        self.assertIn('worker', why.lower())
        self.assertIn(f'reconcile {self.B}', cmd)
        # New report recorded after findings_at -> verify
        b_rep = dict(b, pr_report_at=5100)
        self.assertEqual(self.step(b_rep, now=5200)[0], 'verify')
        # Different head recorded -> verify
        b_head = dict(b, pr_head=SHA2)
        self.assertEqual(self.step(b_head, now=5200)[0], 'verify')
        # Same head recorded as pr_head -> still wait
        b_same_head = dict(b, pr_head=SHA1)
        self.assertEqual(self.step(b_same_head, now=5200)[0], 'wait')
        # Different verified_sha recorded -> audit
        b_ver = dict(b, verified_sha=SHA2)
        self.assertEqual(self.step(b_ver, now=5200)[0], 'audit')
        # Old batch file with pr_rounds=1 and no findings_at still loads and goes to verify
        b_old = self.rec(status='pr', pr=42, pr_rounds=1)
        self.assertEqual(self.step(b_old, now=5200)[0], 'verify')

    def test_terminal_and_unclear_states(self):
        for st, extra, cell in (
            ('merged', {'pr': 10}, 'PR #10 merged'),
            ('closed', {'pr': 11}, 'PR #11 closed'),
            ('parked', {'reason': 'no-pass'}, 'parked: no pass in 0 rounds'),
        ):
            # without a `booked` stamp: listed as bookkeep with the stamp command
            action, why, cmd = self.step(self.rec(status=st, **extra))
            self.assertEqual(action, 'bookkeep', st)
            self.assertIn(f'{cell}; W5 bookkeeping not recorded', why)
            self.assertIn('after the bookkeeping PR that covers it is open', why)
            self.assertIn(f'batches.py stamp {self.B} booked', cmd)
            # with a `booked` stamp: done
            action, why, cmd = self.step(self.rec(status=st, stamps=[['booked', 5000]], **extra))
            self.assertEqual((action, why, cmd), ('done', cell, ''), st)
        # Closed PR reason explicitly says closed without merging and keep rows ready
        _, closed_why, _ = self.step(self.rec(status='closed', pr=11))
        self.assertIn('closed without merging', closed_why)
        self.assertIn('keep rows ready', closed_why)
        self.assertIn('append', closed_why)
        for bad in (
            self.rec(status='mystery'),
            self.rec(status='spec', stamps=[['sent', 1000], ['spec_ready', 1200]]),    # spec_ready without sha
            self.rec(status='review'),                                                  # review with no stamps/sha/tasks
            self.rec(status='passed'),                                                  # passed without reviewed_sha
            self.rec(status='pr'),                                                      # pr without pr number
        ):
            action, why, cmd = self.step(bad)
            self.assertEqual((action, cmd), ('unclear', ''), bad)
            self.assertTrue(why)

    def test_merged_post_merge_check_before_bookkeep_and_skip_when_unconfigured(self):
        b_m = self.rec(status='merged', pr=10)
        # Without post_merge_check configured: skip straight to bookkeep
        self.assertEqual(self.step(b_m)[0], 'bookkeep')
        # With post_merge_check configured: must run post_merge_check and stamp checked before bookkeep
        action, why, cmd = self.step(b_m, post_merge_check='echo whole-tree')
        self.assertEqual(action, 'post-merge-check')
        self.assertIn('post_merge_check', why)
        self.assertIn('echo whole-tree', why)
        self.assertIn(f'batches.py stamp {self.B} checked', cmd)
        # With session pinned, carries --session
        _, _, pinned = batches.next_step(b_m, dict(self.LIMITS, post_merge_check='echo whole-tree'), 10_000, session='S1')
        self.assertTrue(pinned.endswith(' --session S1'), pinned)
        # Once checked is stamped -> bookkeep
        b_checked = dict(b_m, stamps=[['checked', 4000]])
        self.assertEqual(self.step(b_checked, post_merge_check='echo whole-tree')[0], 'bookkeep')
        # Old already-booked merged batch without checked -> done
        b_booked = dict(b_m, stamps=[['booked', 5000]])
        self.assertEqual(self.step(b_booked, post_merge_check='echo whole-tree')[0], 'done')
        # Closed and parked batches never require post_merge_check
        self.assertEqual(self.step(self.rec(status='closed', pr=11), post_merge_check='echo whole-tree')[0], 'bookkeep')
        self.assertEqual(self.step(self.rec(status='parked', reason='no-pass'), post_merge_check='echo whole-tree')[0], 'bookkeep')

    def test_recorded_states_not_ignored_in_pr_and_terminal(self):
        # 1. PR verified with 1 failed W4.2b reviewer marked done -> redispatch once (not audit from scratch)
        b_one_fail = self.rec(status='pr', pr=42, verified_sha=SHA2, verified_at=3000,
                              tasks=[{'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': False, 'live': False}])
        action, why, cmd = self.step(b_one_fail, now=3500)
        self.assertEqual((action, cmd), ('redispatch', ''))
        self.assertIn('r1', why)
        self.assertIn('W4.2b', why)
        # 2. PR verified with W4.2b verdict already recorded -> finish-pr (does not ask to re-run W4.2b)
        b_verdict = self.rec(status='pr', pr=42, verified_sha=SHA2, verified_at=3000,
                             tasks=[{'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': True, 'live': False}])
        for auto, expect in ((True, 'W4.6'), (False, 'W4.5')):
            action, why, cmd = self.step(b_verdict, now=3500, auto=auto)
            self.assertEqual((action, cmd), ('finish-pr', ''), auto)
            self.assertIn('verdict in', why)
            self.assertIn(expect, why)
            self.assertIn('spec round first', why)
        # 3. PR waiting after findings with all recorded workers dead -> check-worker immediately
        b_dead_w = self.rec(status='pr', pr=42, pr_rounds=1, findings_sha=SHA1, findings_at=5000,
                            tasks=[{'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': False}])
        action, why, cmd = self.step(b_dead_w, now=5060)
        self.assertEqual(action, 'check-worker')
        self.assertIn('no live worker', why)
        self.assertIn(f'reconcile {self.B}', cmd)
        # 4. Unbooked terminal batch with live worker or live reviewer -> stop-task before post-merge-check/bookkeep
        b_m_live_w = self.rec(status='merged', pr=10,
                              tasks=[{'kind': 'worker', 'id': 'fw-' + self.B, 'added': 1000, 'verdict': False, 'live': True}])
        action, why, cmd = self.step(b_m_live_w, now=5000, post_merge_check='echo whole-tree')
        self.assertEqual(action, 'stop-task')
        self.assertIn('fw-' + self.B, why)
        self.assertIn(f'hooks.py stopping {self.B}', cmd)
        b_p_live_r = self.rec(status='parked', reason='no-pass',
                              tasks=[{'kind': 'reviewer', 'id': 'r1', 'added': 1000, 'verdict': False, 'live': True}])
        action, why, cmd = self.step(b_p_live_r, now=5000)
        self.assertEqual(action, 'stop-task')
        self.assertIn('r1', why)
        self.assertIn(f'task {self.B} done r1', cmd)
        # Already booked terminal batch stays done even if a stale task wasn't cleaned up
        b_m_booked = dict(b_m_live_w, stamps=[['booked', 6000]])
        self.assertEqual(self.step(b_m_booked, now=7000)[0], 'done')

    def test_next_step_with_session_appends_flag_to_batches_commands_only(self):
        cases = (
            self.rec(status='spec'),                                                                    # launch
            self.rec(status='spec', stamps=[['sent', 1000]]),                                           # park timed-out
            self.rec(status='spec', bounces=0, stamps=[['sent', 1000], ['stopped', 1200]]),             # resume
            self.rec(status='spec', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]]),           # review
            self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]],          # stop-task
                     tasks=[{'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': True, 'live': True}]),
            self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]],          # record-failed-round
                     tasks=[{'kind': 'reviewer', 'id': 'ag1', 'added': 1600, 'verdict': False, 'live': False},
                            {'kind': 'reviewer', 'id': 'ag2', 'added': 2900, 'verdict': False, 'live': False}]),
            self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]],          # pass
                     rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'pass',
                              'crit': 0, 'imp': 0, 'minor': 0}]),
            self.rec(status='review', sha=SHA1, stamps=[['sent', 1000], ['spec_ready', 1500]],          # revise
                     rounds=[{'r': 1, 'sha': SHA1, 'entry': 1, 'fallthrough': [], 'explore': 'revise',
                              'crit': 0, 'imp': 1, 'minor': 0}]),
            self.rec(status='passed', reviewed_sha=SHA1),                                               # checkpoint
            self.rec(status='released', branch='feat', stamps=[['sent', 1000], ['ended', 2000]]),       # reconcile
            self.rec(status='merged', pr=10),                                                           # bookkeep
            self.rec(status='pr', pr=42, pr_rounds=6,                                                   # pr stop w/ live rev
                     tasks=[{'kind': 'reviewer', 'id': 'r9', 'added': 1000, 'verdict': False, 'live': True}]),
        )
        for b in cases:
            _, _, bare = batches.next_step(b, self.LIMITS, 10_000)
            _, _, pinned = batches.next_step(b, self.LIMITS, 10_000, session='S1')
            self.assertIn('batches.py ', bare)
            self.assertNotIn('--session', bare)
            self.assertEqual(pinned, bare + ' --session S1')
        # hooks.py commands act on the invoking session and have no --session option:
        # for another session, keep the action, omit the command, and name the session in the reason
        action, why, rel = batches.next_step(self.rec(status='passed', reviewed_sha=SHA1),
                                             dict(self.LIMITS, auto=True), 10_000, session='S1')
        self.assertEqual((action, rel), ('release', ''))
        self.assertIn('session S1', why)
        # when the asked-about session is the invoking session, print the hooks.py command as today
        action, why, rel = batches.next_step(self.rec(status='passed', reviewed_sha=SHA1),
                                             dict(self.LIMITS, auto=True), 10_000, session='S1', same_session=True)
        self.assertEqual(action, 'release')
        self.assertIn('hooks.py release ', rel)
        self.assertNotIn('--session', rel)
        # any other hooks.py command (such as stopping or forget) follows the same rule
        for verb in ('stopping', 'forget'):
            action, why, cmd = batches._omit_hooks_cmd(('stop', 'reason', batches.hcmd(verb, self.B)), 'S1')
            self.assertEqual((action, cmd), ('stop', ''))
            self.assertIn('session S1', why)
        # session-independent non-batches.py commands still print without --session
        _, _, ver = batches.next_step(self.rec(status='pr', pr=42), self.LIMITS, 10_000, session='S1')
        self.assertIn('gh pr view 42', ver)
        self.assertNotIn('--session', ver)


class NextCliTest(Base):
    def test_next_cli_lists_unfinished_current_run_batches_and_single_batch(self):
        old = name_at(self.t0 - 7200, 'w1a')
        b_done = name_at(self.t0 + 120, 'w1c')
        self.put(old, status='spec')
        self.put(self.b1, status='passed', reviewed_sha=SHA1)
        self.put(self.b2, status='pr', pr=12)
        self.put(b_done, status='merged', stamps=[['checked', 1000]], pr=9)
        # manual mode: unbooked merged batch is still listed as bookkeep
        out = self.ok('next')
        lines = out.splitlines()
        self.assertEqual(len(lines), 3, lines)
        self.assertTrue(lines[0].startswith(f'{self.b1}  checkpoint: '))
        self.assertIn(f'  | python3 {SCRIPTS}/batches.py table checkpoint ', lines[0])
        self.assertTrue(lines[1].startswith(f'{self.b2}  verify: '))
        self.assertTrue(lines[2].startswith(f'{b_done}  bookkeep: PR #9 merged; W5 bookkeeping not recorded'))
        self.assertIn(f'  | python3 {SCRIPTS}/batches.py stamp {b_done} booked', lines[2])
        self.assertNotIn(old, out)
        # stamping booked turns it into done and drops it from `next`
        self.ok('stamp', b_done, 'booked')
        out2 = self.ok('next')
        self.assertEqual(len(out2.splitlines()), 2, out2)
        self.assertNotIn(b_done, out2)
        # --auto-merge in the run marker switches passed -> release
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S1.json'),
                         {'started': self.t0, 'touched': time.time(), 'args': 'parallel 2 --auto-merge'})
        out_auto = self.ok('next', self.b1)
        self.assertIn('  release: ', out_auto)
        self.assertIn(f'hooks.py release {self.b1} {SHA1}', out_auto)
        # single booked terminal batch shows done; missing batch exits 1; extra args exit 2
        self.assertIn('done: PR #9 merged', self.ok('next', b_done))
        self.assertIn('no batch', self.refused('next', 'missing-batch'))
        self.assertEqual(self.run_cli('next', self.b1, self.b2, '--session', 'S1').returncode, 2)

    def test_w5_mixed_wave_open_prs_stuck_released_and_skill_wording(self):
        # Mixed wave: merged, closed, parked, W4.2b 2nd-failure PR, W4.4 round-6 PR, W6 stuck released
        b_m = name_at(self.t0 + 120, 'w1a')
        b_c = name_at(self.t0 + 120, 'w1b')
        b_p = name_at(self.t0 + 120, 'w1c')
        b_w42b = name_at(self.t0 + 120, 'w1d')
        b_w44 = name_at(self.t0 + 120, 'w1e')
        b_stuck = name_at(self.t0 + 120, 'w1f')
        self.put(b_m, status='merged', stamps=[['checked', 1000]], pr=10)
        self.put(b_c, status='closed', pr=11)
        self.put(b_p, status='parked', reason='no-pass')
        self.put(b_w42b, status='pr', pr=12, verified_sha=SHA1, verified_at=3000,
                 tasks=[
                     {'kind': 'reviewer', 'id': 'r1', 'added': 3100, 'verdict': False, 'live': False},
                     {'kind': 'reviewer', 'id': 'r2', 'added': 4400, 'verdict': False, 'live': False},
                 ])
        self.put(b_w44, status='pr', pr=13, pr_rounds=6, verified_sha=SHA2)
        self.put(b_stuck, status='released', branch='feat-stuck', stamps=[['sent', 1000], ['ended', 2000]],
                 tasks=[{'kind': 'worker', 'id': 'fw-' + b_stuck, 'added': 1000, 'verdict': False, 'live': False}])
        by_batch = {l.split()[0]: l for l in self.ok('next').splitlines()}
        self.assertIn('  bookkeep: ', by_batch[b_m])
        self.assertIn('  bookkeep: ', by_batch[b_c])
        self.assertIn('  bookkeep: ', by_batch[b_p])
        self.assertIn('  stop: ', by_batch[b_w42b])
        self.assertIn('  stop: ', by_batch[b_w44])
        self.assertIn('  reconcile: ', by_batch[b_stuck])
        # stamp booked succeeds ONLY for merged, closed, parked; refused for open PRs and stuck released
        for b in (b_m, b_c, b_p):
            self.ok('stamp', b, 'booked')
        for b in (b_w42b, b_w44, b_stuck):
            self.assertIn('stamp booked needs', self.refused('stamp', b, 'booked'), b)
        after = {l.split()[0]: l for l in self.ok('next').splitlines()}
        self.assertEqual(set(after), {b_w42b, b_w44, b_stuck})
        # SKILL.md W3.5 step 4 and W5 wording checks (+ no $0-$9 tokens)
        skill_path = os.path.join(HERE, '..', 'skills', 'foreman', 'SKILL.md')
        with open(skill_path, encoding='utf-8') as f:
            skill = f.read()
        self.assertNotRegex(skill, r'\$[0-9]')
        self.assertIn('replaces=<old id>', skill)
        self.assertNotIn('it needs no new state', skill)
        self.assertIn('at 5 records the stop', skill)
        self.assertIn('bump <batch> pr_rounds sha=<head>', skill)
        self.assertNotIn('`bump <batch> pr_rounds`', skill)
        w5_start = skill.index('- **W5 End of wave.**')
        w6_start = skill.index('- **W6 Next wave or stop.**')
        w5 = skill[w5_start:w6_start]
        self.assertNotIn('only `bookkeep` lines should remain', w5)
        self.assertIn('`bookkeep`', w5)
        self.assertIn('`done`', w5)
        self.assertIn('`stop`', w5)
        self.assertIn('W4.2b', w5)
        self.assertIn('W4.3', w5)
        self.assertIn('W4.4', w5)
        self.assertIn('W6', w5)
        self.assertIn('`merged`, `closed` or `parked`', w5)
        self.assertIn('run report', w5)
        # W5 documents Closed batches: rows stay ready, replace done with append
        self.assertIn('Closed batches', w5)
        self.assertIn('stay `ready`', w5)
        self.assertIn('`append`', w5)
        # Verify bk.py already supports a closed-PR report (append, no done) leaving the row ready
        backlog_path = os.path.join(self.work, '.claude/improvement-backlog.md')
        write(backlog_path, '| id | title | risk | status | acceptance | source |\n|---|---|---|---|---|---|\n'
                            '| IB-1 | sample row | low | ready | pass tests | seed |\n')
        rep_path = os.path.join(self.tmp, 'closed-report.json')
        write(rep_path, json.dumps({'pr': 11, 'append': [{'id': 'IB-1', 'note': 'PR #11 closed without merging — superseded'}]}))
        p_bk = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'bk.py'), self.work, '--no-fetch', rep_path],
                              capture_output=True, text=True, cwd=self.work, env=self.env)
        self.assertEqual(p_bk.returncode, 0, p_bk.stdout + p_bk.stderr)
        with open(backlog_path, encoding='utf-8') as f:
            bl = f.read()
        self.assertIn('| IB-1 | sample row | low | ready | pass tests PR #11 closed without merging — superseded | seed |', bl)
        self.assertNotIn('done (#11)', bl)

    def _permission_allowed(self, command, sid='S1'):
        payload = {'hook_event_name': 'PermissionRequest', 'session_id': sid, 'cwd': self.work,
                   'tool_name': 'Bash', 'tool_input': {'command': command}}
        p = subprocess.run([sys.executable, HOOKS, 'permission'], input=json.dumps(payload),
                           capture_output=True, text=True, cwd=self.work, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return bool(p.stdout.strip()) and json.loads(p.stdout)['hookSpecificOutput']['decision']['behavior'] == 'allow'

    def test_next_carries_session_when_explicit_or_non_default_and_omits_for_default(self):
        # S2 is touched after S1, so S2 is the default session
        self.marker('S2', started=self.t0, touched=time.time() + 10)
        b_rel = name_at(self.t0 + 120, 'w1c')
        b_pr = name_at(self.t0 + 120, 'w1d')
        self.put(self.b1, sid='S1', status='merged', stamps=[['checked', 1000]], pr=10)
        self.put(self.b2, sid='S1', status='passed', reviewed_sha=SHA1)
        self.put(b_rel, sid='S1', status='released', branch='feat-s1', stamps=[['sent', 1000], ['ended', 2000]])
        self.put(b_pr, sid='S1', status='pr', pr=42)
        # S2 also has self.b1 (unbooked) so following a bare command would mutate S2 instead of S1
        self.put(self.b1, sid='S2', status='merged', stamps=[['checked', 1000]], pr=20)

        # 1. Explicit --session S1 while S2 is default: every batches.py command carries --session S1
        p = self.run_cli('next', '--session', 'S1')
        self.assertEqual(p.returncode, 0, p.stderr)
        by_b = {l.split()[0]: l for l in p.stdout.splitlines()}
        cmds = {k: v.split('  | ', 1)[1] for k, v in by_b.items()}
        for k in (self.b1, self.b2, b_rel):
            self.assertTrue(cmds[k].endswith(' --session S1'), cmds[k])
            self.assertTrue(self._permission_allowed(cmds[k], sid='S1'), cmds[k])
        self.assertNotIn('--session', cmds[b_pr])   # gh pr view is not a batches.py command

        # Following the suggested command verbatim mutates S1 and leaves S2 untouched
        run_cmd = shlex.split(cmds[self.b1])
        run_cmd[0] = sys.executable
        res = subprocess.run(run_cmd, capture_output=True, text=True, cwd=self.work, env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('booked', [k for k, _ in self.show(self.b1)['stamps']])
        self.assertNotIn('booked', [k for k, _ in state.read_json(self.file(self.b1, sid='S2'))['stamps']])

        # 2. Resolved via FOREMAN_SESSION=S1 (even while S2 is default): FOREMAN_SESSION pins it, so leave --session out
        p_env = self.run_cli('next', self.b2, env=dict(self.env, FOREMAN_SESSION='S1'))
        self.assertEqual(p_env.returncode, 0, p_env.stderr)
        self.assertNotIn('--session', p_env.stdout)

        # 2b. FOREMAN_SESSION set to a DIFFERENT session (S2) with --session S1: carries --session S1
        p_other = self.run_cli('next', self.b2, '--session', 'S1', env=dict(self.env, FOREMAN_SESSION='S2'))
        self.assertEqual(p_other.returncode, 0, p_other.stderr)
        self.assertTrue(p_other.stdout.strip().endswith(' --session S1'), p_other.stdout)

        # 3. Resolved via alias S1_alias -> S1 with FOREMAN_SESSION unset: carries canonical --session S1
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S1_alias.json'),
                         {'alias': 'S1', 'touched': time.time() + 20})
        p_alias = self.run_cli('next', self.b2, '--session', 'S1_alias')
        self.assertEqual(p_alias.returncode, 0, p_alias.stderr)
        self.assertTrue(p_alias.stdout.strip().endswith(' --session S1'), p_alias.stdout)
        # With FOREMAN_SESSION=S1_alias (resolves to S1), leave --session out
        p_env_alias = self.run_cli('next', self.b2, env=dict(self.env, FOREMAN_SESSION='S1_alias'))
        self.assertEqual(p_env_alias.returncode, 0, p_env_alias.stderr)
        self.assertNotIn('--session', p_env_alias.stdout)

        # 4. Explicit --session S2 with FOREMAN_SESSION unset (even when S2 is default): carries --session S2
        p_exp = self.run_cli('next', self.b1, '--session', 'S2')
        self.assertEqual(p_exp.returncode, 0, p_exp.stderr)
        self.assertTrue(p_exp.stdout.strip().endswith(' --session S2'), p_exp.stdout)

        # 5. Bare command with FOREMAN_SESSION unset (even for default session S2): carries --session S2
        p_def = self.run_cli('next', self.b1)
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        def_cmd = p_def.stdout.strip().split('  | ', 1)[1]
        self.assertTrue(def_cmd.endswith(' --session S2'), def_cmd)
        self.assertTrue(self._permission_allowed(def_cmd, sid='S2'), def_cmd)

        # 6. Single live run: bare command without FOREMAN_SESSION still carries --session S1; with FOREMAN_SESSION=S1 omits it
        os.remove(os.path.join(self.dirs[0], 'runs', 'S2.json'))
        p_single_unset = self.run_cli('next', self.b2)
        self.assertEqual(p_single_unset.returncode, 0, p_single_unset.stderr)
        s1_cmd = p_single_unset.stdout.strip().split('  | ', 1)[1]
        self.assertTrue(s1_cmd.endswith(' --session S1'), s1_cmd)
        self.assertTrue(self._permission_allowed(s1_cmd, sid='S1'), s1_cmd)
        p_match = self.run_cli('next', self.b2, env=dict(self.env, FOREMAN_SESSION='S1'))
        self.assertEqual(p_match.returncode, 0, p_match.stderr)
        self.assertNotIn('--session', p_match.stdout)

    def test_next_omits_hooks_command_for_other_session_and_keeps_for_invoking(self):
        now = time.time()
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S1.json'),
                         {'started': self.t0, 'touched': now, 'args': 'parallel 2 --auto-merge'})
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S2.json'),
                         {'started': self.t0, 'touched': now + 10, 'args': 'parallel 2 --auto-merge'})
        state.write_json(os.path.join(self.dirs[0], 'runs', 'S1_alias.json'),
                         {'alias': 'S1', 'touched': now + 20})
        self.put(self.b1, sid='S1', status='passed', reviewed_sha=SHA1)
        self.put(self.b1, sid='S2', status='passed', reviewed_sha=SHA1)

        # Asking about a session other than the invoking one: keep action, omit hooks.py command, name session in reason
        for args, env, target in (
            (('next', self.b1, '--session', 'S1'), dict(self.env, FOREMAN_SESSION='S2'), 'S1'),
            (('next', self.b1, '--session', 'S1'), self.env, 'S1'),
            (('next', self.b1, '--session', 'S2'), self.env, 'S2'),   # two live runs: which one is asking is a guess
            (('next', self.b1), self.env, 'S2'),
            (('next', self.b1, '--session', 'S2'), dict(self.env, FOREMAN_SESSION='S1'), 'S2'),
            (('next', self.b1, '--session', 'S1_alias'), dict(self.env, FOREMAN_SESSION='S2'), 'S1'),
        ):
            p = self.run_cli(*args, env=env)
            self.assertEqual(p.returncode, 0, (args, p.stderr))
            line = p.stdout.strip()
            self.assertIn('  release: ', line, args)
            self.assertNotIn('  | ', line, args)
            self.assertNotIn('hooks.py', line, args)
            self.assertIn(f'session {target}', line, args)

        # Asking about the invoking session (explicitly named or not, including via alias): print hooks.py release
        for args, env in (
            (('next', self.b1, '--session', 'S1'), dict(self.env, FOREMAN_SESSION='S1')),
            (('next', self.b1), dict(self.env, FOREMAN_SESSION='S1')),
            (('next', self.b1, '--session', 'S1'), dict(self.env, FOREMAN_SESSION='S1_alias')),
            (('next', self.b1, '--session', 'S1_alias'), dict(self.env, FOREMAN_SESSION='S1_alias')),
            (('next', self.b1), dict(self.env, FOREMAN_SESSION='S1_alias')),
        ):
            p = self.run_cli(*args, env=env)
            self.assertEqual(p.returncode, 0, (args, p.stderr))
            line = p.stdout.strip()
            self.assertIn('  release: ', line, args)
            self.assertIn(f'  | python3 {SCRIPTS}/hooks.py release {self.b1} {SHA1}', line, args)
            self.assertNotIn('--session', line, args)

        # One live run: the invoking session is known without FOREMAN_SESSION
        for run in ('S1', 'S1_alias'):
            os.remove(os.path.join(self.dirs[0], 'runs', run + '.json'))
        line = self.run_cli('next', self.b1).stdout
        self.assertIn(f'  | python3 {SCRIPTS}/hooks.py release {self.b1} {SHA1}', line)

    def test_merged_post_merge_check_cli_reconcile_and_skill_wording(self):
        # Configure post_merge_check in this repo
        write(os.path.join(self.work, '.claude/foreman.config.md'),
              self.config.replace('gate: echo gated\n', 'gate: echo gated\npost_merge_check: echo whole-tree\n'))
        # Reconcile a MERGED PR -> status=merged, NEVER sets `checked`
        bin_dir = os.path.join(self.tmp, 'bin')
        os.makedirs(bin_dir, exist_ok=True)
        gh_path = os.path.join(bin_dir, 'gh')
        write(gh_path, f'#!/bin/sh\necho \'{{"number":88,"state":"MERGED","headRefName":"feat-m","headRefOid":"{SHA1}"}}\'\n')
        os.chmod(gh_path, 0o755)
        self.put(self.b1, status='pr', pr=88, branch='feat-m')
        env = dict(self.env, PATH=bin_dir + os.pathsep + self.env['PATH'])
        p = self.run_cli('reconcile', self.b1, '--session', 'S1', env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        b1 = self.show(self.b1)
        self.assertEqual(b1['status'], 'merged')
        self.assertNotIn('checked', [k for k, _ in b1['stamps']])
        # next says post-merge-check with stamp checked command allowed by script_allow
        out = self.ok('next', self.b1)
        self.assertIn('  post-merge-check: ', out)
        cmd = out.strip().split('  | ', 1)[1]
        self.assertTrue(cmd.endswith(' --session S1'), cmd)
        self.assertIn(f'stamp {self.b1} checked', cmd)
        self.assertTrue(self._permission_allowed(cmd, sid='S1'), cmd)
        # Stamping checked moves next to bookkeep
        self.ok('stamp', self.b1, 'checked')
        self.assertIn('  bookkeep: ', self.ok('next', self.b1))
        # SKILL.md W4.7 documents the checked stamp (no $0-$9 tokens)
        with open(os.path.join(HERE, '..', 'skills', 'foreman', 'SKILL.md'), encoding='utf-8') as f:
            skill = f.read()
        self.assertNotRegex(skill, r'\$[0-9]')
        w47 = skill[skill.index('7. **After every merge**'):skill.index('- **W5 End of wave.**')]
        self.assertIn('stamp <batch> checked', w47)


if __name__ == '__main__':
    unittest.main()
