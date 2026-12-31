#!/usr/bin/env python3
"""Offline tests for scripts/pr-wait.py using a fake `gh` on PATH and an injected clock/sleep."""
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.realpath(os.path.join(HERE, '..', 'scripts'))
PR_WAIT_PATH = os.path.join(SCRIPTS, 'pr-wait.py')
sys.path.insert(0, SCRIPTS)
import state  # noqa: E402


def load_pr_wait():
    spec = importlib.util.spec_from_file_location('pr_wait', PR_WAIT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(cwd, *args):
    return subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@e', *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys

state_file = os.environ['FAKE_GH_STATE']
with open(state_file, encoding='utf-8') as f:
    st = json.load(f)

argv = sys.argv[1:]
st.setdefault('calls', []).append(argv)

def pop_reply(key):
    val = st.get('routes', {}).get(key)
    if isinstance(val, dict) and '__seq__' in val:
        seq = val['__seq__']
        idx = st.setdefault('seq_idx', {}).get(key, 0)
        st['seq_idx'][key] = idx + 1
        return seq[min(idx, len(seq) - 1)]
    return val

# Global override sequence (e.g. simulate transient failures across any call)
gseq = st.get('global_seq')
reply = None
if gseq is not None:
    gidx = st.get('global_idx', 0)
    if gidx < len(gseq):
        st['global_idx'] = gidx + 1
        if gseq[gidx] is not None:
            reply = gseq[gidx]

if reply is None:
    if argv[:2] == ['pr', 'view']:
        reply = pop_reply('pr_view')
    elif argv[:1] == ['api'] and len(argv) >= 2:
        endpoint = argv[1]
        reply = pop_reply(endpoint)
        if reply is None:
            # Match without query string if exact match absent
            reply = pop_reply(endpoint.split('?', 1)[0])

with open(state_file, 'w', encoding='utf-8') as f:
    json.dump(st, f)

if reply is None:
    sys.stderr.write(f'fake gh: no route for {argv!r}\\n')
    sys.exit(1)

if isinstance(reply, dict) and '__raw__' in reply:
    sys.stdout.write(reply['__raw__'])
    sys.stderr.write(reply.get('__stderr__', ''))
    sys.exit(reply.get('__exit__', 0))

if isinstance(reply, dict) and '__exit__' in reply:
    if 'body' in reply:
        sys.stdout.write(json.dumps(reply['body']))
    sys.stderr.write(reply.get('__stderr__', ''))
    sys.exit(reply['__exit__'])

sys.stdout.write(json.dumps(reply))
'''


class FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.t = float(start)
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class PrWaitCase(unittest.TestCase):
    SHA = 'a' * 40
    OLD_SHA = 'b' * 40
    NEW_SHA = 'c' * 40
    PR = 42

    def setUp(self):
        self.pr_wait = load_pr_wait()
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='foreman-pr-wait-'))
        self.repo = os.path.join(self.tmp, 'repo')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'commit', '-q', '--allow-empty', '-m', 'init')
        git(self.repo, 'remote', 'add', 'origin', 'https://github.com/acme/repo.git')
        self.home = os.path.join(self.tmp, 'home')
        self.fakebin = os.path.join(self.tmp, 'bin')
        os.makedirs(self.fakebin)
        gh_path = os.path.join(self.fakebin, 'gh')
        with open(gh_path, 'w', encoding='utf-8') as f:
            f.write(FAKE_GH)
        os.chmod(gh_path, os.stat(gh_path).st_mode | stat.S_IEXEC)
        self.gh_state_path = os.path.join(self.tmp, 'gh_state.json')
        self.old_env = dict(os.environ)
        os.environ['PATH'] = self.fakebin + os.pathsep + os.environ.get('PATH', '')
        os.environ['FOREMAN_HOME'] = self.home
        os.environ['FAKE_GH_STATE'] = self.gh_state_path
        os.environ.pop('FOREMAN_CONFIG', None)
        self.clock = FakeClock()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, body):
        cfg_dir = os.path.join(self.repo, '.claude')
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, 'foreman.config.md'), 'w', encoding='utf-8') as f:
            f.write(f'---\n{body}\n---\n')

    def set_gh(self, routes, global_seq=None):
        data = {'routes': routes, 'calls': []}
        if global_seq is not None:
            data['global_seq'] = global_seq
        with open(self.gh_state_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def gh_calls(self):
        with open(self.gh_state_path, encoding='utf-8') as f:
            return json.load(f).get('calls', [])

    def base_routes(self, sha=None, pr_state='OPEN', mergeable='MERGEABLE',
                    merge_state='CLEAN', check_suites=None, check_runs=None, statuses=None,
                    reviews=None, issue_comments=None, inline_comments=None,
                    protection=None):
        sha = sha or self.SHA
        suites = check_suites if check_suites is not None else []
        routes = {
            'pr_view': {
                'state': pr_state,
                'headRefOid': sha,
                'baseRefName': 'main',
                'mergeable': mergeable,
                'mergeStateStatus': merge_state,
            },
            f'repos/{{owner}}/{{repo}}/commits/{sha}/check-suites?per_page=100&page=1': {
                'total_count': len(suites),
                'check_suites': suites,
            },
            f'repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100&page=1': {
                'total_count': len(check_runs or []),
                'check_runs': check_runs if check_runs is not None else [
                    {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success',
                     'html_url': 'https://example.com/runs/1'},
                ],
            },
            f'repos/{{owner}}/{{repo}}/commits/{sha}/status?per_page=100&page=1': {
                'state': 'success',
                'statuses': statuses if statuses is not None else [],
            },
            f'repos/{{owner}}/{{repo}}/pulls/{self.PR}/reviews?per_page=100&page=1':
                reviews if reviews is not None else [],
            f'repos/{{owner}}/{{repo}}/issues/{self.PR}/comments?per_page=100&page=1':
                issue_comments if issue_comments is not None else [],
            f'repos/{{owner}}/{{repo}}/pulls/{self.PR}/comments?per_page=100&page=1':
                inline_comments if inline_comments is not None else [],
        }
        if protection is None:
            routes['repos/{owner}/{repo}/branches/main/protection/required_status_checks'] = {
                '__exit__': 1, '__stderr__': 'gh: Branch not protected (HTTP 404)\n',
            }
        else:
            routes['repos/{owner}/{repo}/branches/main/protection/required_status_checks'] = protection
        return routes

    def run_wait(self, argv=None, cwd=None):
        if argv is None:
            argv = [str(self.PR), self.SHA]
        buf = io.StringIO()
        code = self.pr_wait.main(
            argv,
            cwd=cwd or self.repo,
            now=self.clock.now,
            sleep=self.clock.sleep,
            out=buf,
        )
        text = buf.getvalue()
        lines = [l for l in text.splitlines() if l.strip()]
        self.assertTrue(lines, f'expected stdout lines, got empty output (code={code})')
        payload = json.loads(lines[-1])
        for key in ('verdict', 'pr', 'sha', 'checks', 'bots', 'waited_minutes', 'detail'):
            self.assertIn(key, payload)
        return code, payload, lines[:-1]

    def state_file(self, pr=None, sha=None):
        sd = state.state_dir(self.repo)
        return os.path.join(sd, 'pr-wait', f'{pr or self.PR}-{sha or self.SHA}.json')


class ExitCodesTest(PrWaitCase):
    def test_exit_0_ready_and_rereads_head(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        routes = self.base_routes(reviews=[
            {'user': {'login': 'claude[bot]'}, 'commit_id': self.SHA, 'state': 'COMMENTED',
             'body': 'Looks solid.', 'html_url': 'https://example.com/rev/1'},
        ])
        self.set_gh(routes)
        code, data, human = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(data['pr'], self.PR)
        self.assertEqual(data['sha'], self.SHA)
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/rev/1')
        # Head was re-read before declaring ready
        pr_views = [c for c in self.gh_calls() if c[:2] == ['pr', 'view']]
        self.assertGreaterEqual(len(pr_views), 2)

    def test_exit_2_usage_bad_args_and_no_repo(self):
        for bad in ([], ['42'], ['abc', self.SHA], ['0', self.SHA], ['42', 'not-a-sha'],
                    ['42', 'abc'], ['42', self.SHA, '--bogus'], ['42', self.SHA, '--interval', '0'],
                    ['42', self.SHA, '--interval', 'abc'], ['42', self.SHA, '--max-minutes', '-1'],
                    ['42', self.SHA, 'extra']):
            code, data, _ = self.run_wait(bad)
            self.assertEqual(code, 2, bad)
            self.assertEqual(data['verdict'], 'usage', bad)
        # Outside any git repo
        outside = tempfile.mkdtemp(prefix='foreman-norepo-')
        try:
            code, data, _ = self.run_wait([str(self.PR), self.SHA], cwd=outside)
            self.assertEqual(code, 2)
            self.assertEqual(data['verdict'], 'usage')
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_exit_3_ci_failed_immediately_for_all_fail_conclusions(self):
        self.write_config('required_ci: [test, lint]\nreview_bots: [claude]\n')
        for conclusion in ('failure', 'timed_out', 'cancelled', 'action_required', 'startup_failure', 'stale'):
            routes = self.base_routes(check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': conclusion,
                 'html_url': 'https://example.com/runs/1'},
                {'id': 2, 'name': 'lint', 'status': 'in_progress', 'conclusion': None},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait()
            self.assertEqual(code, 3, conclusion)
            self.assertEqual(data['verdict'], 'ci-failed', conclusion)
            self.assertIn('test', data['checks']['failed'])
            self.assertEqual(self.clock.sleeps, [], conclusion)

    def test_exit_3_commit_status_failure_and_error(self):
        self.write_config('required_ci: [ci/ext]\n')
        for st in ('failure', 'error'):
            routes = self.base_routes(check_runs=[], statuses=[
                {'id': 10, 'context': 'ci/ext', 'state': st, 'target_url': 'https://example.com/s/1'},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait()
            self.assertEqual(code, 3, st)
            self.assertEqual(data['verdict'], 'ci-failed', st)
            self.assertIn('ci/ext', data['checks']['failed'])

    def test_exit_4_head_moved_after_lag_grace(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes(sha=self.OLD_SHA)
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '20'])
        self.assertEqual(code, 4)
        self.assertEqual(data['verdict'], 'head-moved')
        self.assertGreaterEqual(sum(self.clock.sleeps), 60)

    def test_exit_4_head_moved_on_preready_reread(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes()
        routes['pr_view'] = {'__seq__': [
            {'state': 'OPEN', 'headRefOid': self.SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
            {'state': 'OPEN', 'headRefOid': self.NEW_SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
        ]}
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 4)
        self.assertEqual(data['verdict'], 'head-moved')
        self.assertEqual(self.clock.sleeps, [])

    def test_exit_5_waiting_once_and_max_minutes(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')
        self.assertEqual(self.clock.sleeps, [])

        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '60', '--max-minutes', '3'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')
        self.assertEqual(sum(self.clock.sleeps), 180)

    def test_exit_6_conflict(self):
        self.write_config('required_ci: [test]\n')
        for mergeable, ms in (('CONFLICTING', 'DIRTY'), ('MERGEABLE', 'DIRTY')):
            self.set_gh(self.base_routes(mergeable=mergeable, merge_state=ms))
            code, data, _ = self.run_wait()
            self.assertEqual(code, 6)
            self.assertEqual(data['verdict'], 'conflict')

    def test_exit_7_closed_and_merged(self):
        self.write_config('required_ci: [test]\n')
        for st in ('CLOSED', 'MERGED'):
            self.set_gh(self.base_routes(pr_state=st))
            code, data, _ = self.run_wait()
            self.assertEqual(code, 7, st)
            self.assertEqual(data['verdict'], 'closed', st)

    def test_exit_8_ceiling_running_and_queued(self):
        self.write_config('required_ci: [test]\n')
        # Running check hits 90 min ceiling
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
        ]))
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600'])
        self.assertEqual(code, 8)
        self.assertEqual(data['verdict'], 'ceiling')
        self.assertEqual(data['waited_minutes'], 90.0)

        # Queued check does NOT hit ceiling at 120 min, DOES hit ceiling at 180 min
        sha2 = 'd' * 40
        self.clock = FakeClock()
        self.set_gh(self.base_routes(sha=sha2, check_runs=[
            {'id': 1, 'name': 'test', 'status': 'queued', 'conclusion': None},
        ]))
        code, data, _ = self.run_wait([str(self.PR), sha2, '--interval', '600', '--max-minutes', '120'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')

        self.set_gh(self.base_routes(sha=sha2, check_runs=[
            {'id': 1, 'name': 'test', 'status': 'queued', 'conclusion': None},
        ]))
        code, data, _ = self.run_wait([str(self.PR), sha2, '--interval', '600'])
        self.assertEqual(code, 8)
        self.assertEqual(data['verdict'], 'ceiling')
        self.assertEqual(data['waited_minutes'], 180.0)

    def test_exit_9_query_failed_after_5_consecutive_failures(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes()
        routes['pr_view'] = {'__exit__': 1, '__stderr__': 'network error\n'}
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '10'])
        self.assertEqual(code, 9)
        self.assertEqual(data['verdict'], 'query-failed')
        self.assertEqual(len(self.clock.sleeps), 4)

    def test_unparseable_json_counts_as_failed_read_not_empty(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes()
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=1'] = {
            '__raw__': 'not json at all', '__exit__': 0,
        }
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '10'])
        self.assertEqual(code, 9)
        self.assertEqual(data['verdict'], 'query-failed')


class ChecksBehaviorTest(PrWaitCase):
    def test_superseded_failed_run_then_passing_one(self):
        self.write_config('required_ci: [test]\n')
        # Newer passing run appears BEFORE older failed run (GitHub often returns newest first)
        routes = self.base_routes(check_runs=[
            {'id': 200, 'name': 'test', 'status': 'completed', 'conclusion': 'success',
             'started_at': iso(self.clock.t + 60), 'completed_at': iso(self.clock.t + 120)},
            {'id': 100, 'name': 'test', 'status': 'completed', 'conclusion': 'failure',
             'started_at': iso(self.clock.t), 'completed_at': iso(self.clock.t + 30)},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertIn('test', data['checks']['passed'])
        self.assertEqual(data['checks']['failed'], [])

    def test_empty_checks_are_pending_never_green(self):
        # No required_ci, no branch protection -> falls back to all; empty must NEVER be green
        routes = self.base_routes(check_runs=[], statuses=[])
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')

        # Required check not reported yet -> also pending, never green
        self.write_config('required_ci: [test, lint]\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 5)
        self.assertIn('lint', data['checks']['missing'])

    def test_page_2_check_runs(self):
        self.write_config('required_ci: [check-101]\n')
        page1 = [{'id': i, 'name': f'check-{i}', 'status': 'completed', 'conclusion': 'success'}
                 for i in range(1, 101)]
        page2 = [{'id': 101, 'name': 'check-101', 'status': 'completed', 'conclusion': 'success'}]
        routes = self.base_routes(check_runs=page1)
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=1'] = {
            'total_count': 101, 'check_runs': page1,
        }
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=2'] = {
            'total_count': 101, 'check_runs': page2,
        }
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertIn('check-101', data['checks']['passed'])
        self.assertTrue(any('page=2' in ' '.join(c) for c in self.gh_calls()))

    def test_non_required_failure_is_listed_only(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'optional-e2e', 'status': 'completed', 'conclusion': 'failure',
             'html_url': 'https://example.com/runs/2'},
        ])
        self.set_gh(routes)
        code, data, human = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(data['checks']['failed'], [])
        self.assertEqual(data['checks']['non_required_failed'], ['optional-e2e'])
        self.assertTrue(any('optional-e2e' in l for l in human))

    def test_skipped_and_neutral_required_pass_and_are_listed(self):
        self.write_config('required_ci: [test, lint, info]\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'lint', 'status': 'completed', 'conclusion': 'skipped'},
            {'id': 3, 'name': 'info', 'status': 'completed', 'conclusion': 'neutral'},
        ])
        self.set_gh(routes)
        code, data, human = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(data['checks']['skipped'], ['lint'])
        self.assertEqual(data['checks']['neutral'], ['info'])
        self.assertTrue(any('skipped' in l and 'lint' in l for l in human))
        self.assertTrue(any('neutral' in l and 'info' in l for l in human))

    def test_branch_protection_used_when_required_ci_unset(self):
        # No required_ci in config; branch protection requires only `test`, so `extra` failing does not block
        routes = self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': 'extra', 'status': 'completed', 'conclusion': 'failure'},
            ],
            protection={'checks': [{'context': 'test'}], 'contexts': ['test']},
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['checks']['source'], 'branch_protection')
        self.assertEqual(data['checks']['non_required_failed'], ['extra'])

    def test_branch_protection_rate_limit_403_and_429_are_failed_reads(self):
        cases = (
            'gh: API rate limit exceeded for user (HTTP 403)\n',
            'gh: You have exceeded a secondary rate limit (HTTP 403)\n',
            'gh: You have triggered an abuse detection mechanism (HTTP 403)\n',
            'gh: API rate limit exceeded (HTTP 429)\n',
            'gh: Too Many Requests (HTTP 429)\n',
        )
        for idx, stderr in enumerate(cases):
            self.clock = FakeClock()
            sha = f'{idx + 1}' * 40
            routes = self.base_routes(
                sha=sha,
                protection={'__exit__': 1, '__stderr__': stderr},
            )
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), sha, '--interval', '10'])
            self.assertEqual(code, 9, stderr)
            self.assertEqual(data['verdict'], 'query-failed', stderr)

    def test_branch_protection_unreadable_403_and_other_404_fall_back_with_warning(self):
        cases = (
            'gh: Must have admin rights to Repository. (HTTP 403)\n',
            'gh: Resource not accessible by integration (HTTP 403)\n',
            'gh: Not Found (HTTP 404)\n',
            'gh: Required status checks not enabled (HTTP 404)\n',
        )
        for idx, stderr in enumerate(cases):
            self.clock = FakeClock()
            sha = f'{idx + 5}' * 40
            routes = self.base_routes(
                sha=sha,
                protection={'__exit__': 1, '__stderr__': stderr},
            )
            self.set_gh(routes)
            code, data, human = self.run_wait([str(self.PR), sha, '--interval', '60'])
            self.assertEqual(code, 0, stderr)
            self.assertEqual(data['verdict'], 'ready', stderr)
            self.assertEqual(data['checks']['source'], 'all', stderr)
            self.assertEqual(data['checks'].get('protection'), 'unreadable', stderr)
            joined = '\n'.join(human).lower()
            self.assertIn('could not be read', joined, stderr)
            self.assertIn('reported', joined, stderr)

    def test_branch_protection_not_protected_404_is_not_unreadable(self):
        routes = self.base_routes(
            protection={'__exit__': 1, '__stderr__': 'gh: Branch not protected (HTTP 404)\n'},
        )
        self.set_gh(routes)
        code, data, human = self.run_wait([str(self.PR), self.SHA, '--interval', '60'])
        self.assertEqual(code, 0)
        self.assertEqual(data['checks']['source'], 'all')
        self.assertNotIn('protection', data['checks'])
        self.assertNotIn('could not be read', '\n'.join(human).lower())


class BotsBehaviorTest(PrWaitCase):
    def test_no_review_bots_says_not_configured(self):
        self.write_config('required_ci: [test]\n')
        self.set_gh(self.base_routes())
        code, data, human = self.run_wait()
        self.assertEqual(code, 0)
        self.assertFalse(data['bots']['configured'])
        self.assertTrue(any('bots: not configured' in l for l in human))

    def test_bot_by_review_with_matching_commit_and_case_suffix(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude, Gemini-Code-Assist[bot]]\n')
        routes = self.base_routes(reviews=[
            {'user': {'login': 'Claude[bot]'}, 'commit_id': self.SHA, 'state': 'COMMENTED',
             'body': 'All good.', 'html_url': 'https://example.com/r/1'},
            {'user': {'login': 'gemini-code-assist'}, 'commit_id': self.SHA, 'state': 'APPROVED',
             'body': '', 'html_url': 'https://example.com/r/2'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/r/1')
        self.assertEqual(data['bots']['items']['Gemini-Code-Assist[bot]']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['Gemini-Code-Assist[bot]']['url'], 'https://example.com/r/2')

    def test_bot_by_top_level_and_inline_comment_created_or_updated_after_first_seen(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude, codex]\n')
        t0 = self.clock.t
        routes = self.base_routes(
            issue_comments=[
                # Created before first_seen, updated AFTER first_seen (sticky comment edit)
                {'user': {'login': 'claude[bot]'}, 'body': 'Updated review for latest commit.',
                 'created_at': iso(t0 - 300), 'updated_at': iso(t0 + 10),
                 'html_url': 'https://example.com/ic/1'},
            ],
            inline_comments=[
                {'user': {'login': 'codex'}, 'body': 'Consider simplifying this loop.',
                 'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
                 'html_url': 'https://example.com/rc/2'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/ic/1')
        self.assertEqual(data['bots']['items']['codex']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['codex']['url'], 'https://example.com/rc/2')

    def test_stale_comment_and_old_sha_review_do_not_count(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        routes = self.base_routes(
            reviews=[
                {'user': {'login': 'claude[bot]'}, 'commit_id': self.OLD_SHA, 'state': 'COMMENTED',
                 'body': 'Old review.', 'html_url': 'https://example.com/r/old'},
            ],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Stale comment.',
                 'created_at': iso(t0 - 120), 'updated_at': iso(t0 - 60),
                 'html_url': 'https://example.com/ic/old'},
            ],
            inline_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Stale inline.',
                 'created_at': iso(t0 - 10), 'updated_at': iso(t0 - 10),
                 'html_url': 'https://example.com/rc/old'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 5)
        self.assertEqual(data['bots']['items']['claude']['status'], 'pending')

    def test_short_quota_rate_limit_usage_limit_and_trial_notices_do_not_count(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        for body in (
            'Daily quota reached. Please try again tomorrow.',
            'Rate limit exceeded; skipping review.',
            'You have hit your usage limit for this plan.',
            'Your free trial has expired. Upgrade to continue.',
        ):
            routes = self.base_routes(issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': body,
                 'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
                 'html_url': 'https://example.com/ic/notice'},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
            self.assertEqual(code, 5, body)
            self.assertEqual(data['bots']['items']['claude']['status'], 'notice', body)
            self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/ic/notice', body)

    def test_long_review_mentioning_rate_limit_still_counts(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        long_review = ('Detailed code review of the API middleware: ' + 'x ' * 350
                       + 'The rate limit middleware correctly uses a sliding window.')
        routes = self.base_routes(issue_comments=[
            {'user': {'login': 'claude[bot]'}, 'body': long_review,
             'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
             'html_url': 'https://example.com/ic/real'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')

    def test_bot_missing_hits_90_min_ceiling(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        self.set_gh(self.base_routes())
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600'])
        self.assertEqual(code, 8)
        self.assertEqual(data['verdict'], 'ceiling')
        self.assertEqual(data['waited_minutes'], 90.0)

    def test_notice_followed_by_real_review_counts_as_reviewed(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        routes = self.base_routes(issue_comments=[
            {'user': {'login': 'claude[bot]'}, 'body': 'Rate limit exceeded, retrying shortly.',
             'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
             'html_url': 'https://example.com/ic/notice'},
            {'user': {'login': 'claude[bot]'}, 'body': 'Reviewed the diff: everything looks good.',
             'created_at': iso(t0 + 30), 'updated_at': iso(t0 + 30),
             'html_url': 'https://example.com/ic/real'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/ic/real')

    def test_short_sha_matches_full_head_and_review_commit(self):
        short = self.SHA[:10]
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        routes = self.base_routes(sha=short, reviews=[
            {'user': {'login': 'claude[bot]'}, 'commit_id': self.SHA, 'state': 'COMMENTED',
             'body': 'Clean.', 'html_url': 'https://example.com/rev/short'},
        ])
        routes['pr_view']['headRefOid'] = self.SHA
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), short])
        self.assertEqual(code, 0)
        self.assertEqual(data['sha'], short)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')


class PersistenceAndRecoveryTest(PrWaitCase):
    def test_ceilings_survive_restart_and_prune_old_entries(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        # Plant a stale 15-day-old state file and a fresh 1-day-old one
        pw_dir = os.path.join(state.state_dir(self.repo), 'pr-wait')
        old_file = os.path.join(pw_dir, f'99-{"e" * 40}.json')
        recent_file = os.path.join(pw_dir, f'98-{"f" * 40}.json')
        state.write_json(old_file, {'pr': 99, 'sha': 'e' * 40, 'first_seen': self.clock.t - 15 * 86400})
        state.write_json(recent_file, {'pr': 98, 'sha': 'f' * 40, 'first_seen': self.clock.t - 86400})

        # First run: waits 50 min, hits --max-minutes 50 -> exit 5
        self.set_gh(self.base_routes())
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600', '--max-minutes', '50'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['waited_minutes'], 50.0)
        self.assertTrue(os.path.exists(self.state_file()))
        self.assertFalse(os.path.exists(old_file))
        self.assertTrue(os.path.exists(recent_file))

        # Second run (restart): only 40 more min needed to reach 90 min ceiling -> exit 8
        self.clock.sleeps.clear()
        self.set_gh(self.base_routes())
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600', '--max-minutes', '60'])
        self.assertEqual(code2, 8)
        self.assertEqual(data2['verdict'], 'ceiling')
        self.assertEqual(data2['waited_minutes'], 90.0)
        self.assertEqual(sum(self.clock.sleeps), 40 * 60)

    def test_lagging_head_recovers_within_60s(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes()
        routes['pr_view'] = {'__seq__': [
            {'state': 'OPEN', 'headRefOid': self.OLD_SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
            {'state': 'OPEN', 'headRefOid': self.OLD_SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
            {'state': 'OPEN', 'headRefOid': self.SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
            {'state': 'OPEN', 'headRefOid': self.SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
        ]}
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '20'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(sum(self.clock.sleeps), 40)

    def test_transient_failures_recover_and_reset_streak(self):
        self.write_config('required_ci: [test]\n')
        routes = self.base_routes()
        fail = {'__exit__': 1, '__stderr__': 'temporary 502\n'}
        routes['pr_view'] = {'__seq__': [
            fail, fail, fail, fail,
            {'state': 'OPEN', 'headRefOid': self.SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
            {'state': 'OPEN', 'headRefOid': self.SHA, 'baseRefName': 'main',
             'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'},
        ]}
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '10'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(len(self.clock.sleeps), 4)

    def test_cli_subprocess_smoke(self):
        self.write_config('required_ci: [test]\n')
        self.set_gh(self.base_routes())
        p = subprocess.run(
            [sys.executable, PR_WAIT_PATH, str(self.PR), self.SHA, '--once'],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        self.assertGreaterEqual(len(lines), 2)
        payload = json.loads(lines[-1])
        self.assertEqual(payload['verdict'], 'ready')

    def test_worktree_reads_main_checkout_config(self):
        self.write_config('required_ci: [main-check]\n')
        wt = os.path.join(self.tmp, 'wt')
        git(self.repo, 'worktree', 'add', '-q', wt, '-b', 'wt1')
        os.makedirs(os.path.join(wt, '.claude'), exist_ok=True)
        with open(os.path.join(wt, '.claude', 'foreman.config.md'), 'w', encoding='utf-8') as f:
            f.write('---\nrequired_ci: [planted-check]\n---\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'main-check', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait(cwd=wt)
        self.assertEqual(code, 0)
        self.assertEqual(data['checks']['required'], ['main-check'])

    def test_queued_then_running_gets_90_min_from_start_of_run(self):
        self.write_config('required_ci: [test]\n')
        # Queued for 120 min -> exits 5 on --max-minutes 120
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'queued', 'conclusion': None},
        ]))
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600', '--max-minutes', '120'])
        self.assertEqual(code1, 5)
        # Starts running at t=120m: at t=180m (60m running) still waiting; at t=210m (90m running) hits ceiling
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
        ]))
        code2, _, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600', '--max-minutes', '60'])
        self.assertEqual(code2, 5)
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
        ]))
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600'])
        self.assertEqual(code3, 8)
        self.assertEqual(data3['waited_minutes'], 210.0)

    def test_rerun_at_89m_polled_at_90m_is_waiting(self):
        self.write_config('required_ci: [test]\n')
        t0 = self.clock.t
        run1 = {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                'started_at': iso(t0)}
        run1_done = {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled',
                     'started_at': iso(t0), 'completed_at': iso(t0 + 88 * 60)}
        run2 = {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                'started_at': iso(t0 + 89 * 60)}
        routes = self.base_routes(check_suites=[{'id': 1, 'created_at': iso(t0)}])
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=1'] = {
            '__seq__': [
                {'total_count': 1, 'check_runs': [run1]},
                {'total_count': 2, 'check_runs': [run1_done, run2]},
            ],
        }
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '5400', '--max-minutes', '90'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')
        self.assertEqual(data['waited_minutes'], 90.0)

    def test_rerun_at_89m_polled_at_90m_across_restart_is_waiting(self):
        self.write_config('required_ci: [test]\n')
        t0 = self.clock.t
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['verdict'], 'waiting')

        self.clock.t = t0 + 90 * 60
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 88 * 60)},
                {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 89 * 60)},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['verdict'], 'waiting')
        self.assertEqual(data2['waited_minutes'], 90.0)

    def test_rerun_that_runs_90_minutes_hits_ceiling(self):
        self.write_config('required_ci: [test]\n')
        t0 = self.clock.t
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
        ))
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)

        rerun_routes = self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 88 * 60)},
                {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 89 * 60)},
            ],
        )
        # At t=90m (1m into rerun) through t=178m (89m into rerun): still waiting
        self.clock.t = t0 + 90 * 60
        self.set_gh(rerun_routes)
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '5280', '--max-minutes', '88'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['verdict'], 'waiting')
        self.assertEqual(data2['waited_minutes'], 178.0)

        # At t=179m (90m after rerun's started_at of 89m): hits ceiling
        self.clock.t = t0 + 179 * 60
        self.set_gh(rerun_routes)
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 8)
        self.assertEqual(data3['verdict'], 'ceiling')
        self.assertEqual(data3['waited_minutes'], 179.0)

    def test_rerun_without_started_at_resets_timer_to_now(self):
        self.write_config('required_ci: [test]\n')
        t0 = self.clock.t
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
            ],
        ))
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)

        rerun_routes = self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled'},
                {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
            ],
        )
        # First seen at t=90m without started_at -> timer starts at 90m
        self.clock.t = t0 + 90 * 60
        self.set_gh(rerun_routes)
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['verdict'], 'waiting')

        # At t=179m (89m since first seen): still waiting
        self.clock.t = t0 + 179 * 60
        self.set_gh(rerun_routes)
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['verdict'], 'waiting')

        # At t=180m (90m since first seen): hits ceiling
        self.clock.t = t0 + 180 * 60
        self.set_gh(rerun_routes)
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 8)
        self.assertEqual(data4['verdict'], 'ceiling')
        self.assertEqual(data4['waited_minutes'], 180.0)

    def test_old_shape_state_file_loads(self):
        self.write_config('required_ci: [test]\n')
        t0 = self.clock.t
        # Old shape: running_since maps check name directly to a float timestamp
        state.write_json(self.state_file(), {
            'pr': self.PR,
            'sha': self.SHA,
            'first_seen': t0,
            'anchor': t0,
            'head_seen': True,
            'running_since': {'test': t0},
            'seen_queued': [],
            'all_green_poll': None,
        })
        # Same run at minute 90 still hits the ceiling
        self.clock.t = t0 + 90 * 60
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
            ],
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 8)
        self.assertEqual(data1['verdict'], 'ceiling')

        # Old shape loaded at minute 50 with run 1, then rerun at minute 89 polled at minute 90 -> waiting
        sha2 = 'd' * 40
        state.write_json(self.state_file(sha=sha2), {
            'pr': self.PR,
            'sha': sha2,
            'first_seen': t0,
            'anchor': t0,
            'head_seen': True,
            'running_since': {'test': t0},
            'seen_queued': [],
            'all_green_poll': None,
        })
        self.clock.t = t0 + 50 * 60
        self.set_gh(self.base_routes(
            sha=sha2,
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'in_progress', 'conclusion': None},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), sha2, '--once'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['verdict'], 'waiting')

        self.clock.t = t0 + 90 * 60
        self.set_gh(self.base_routes(
            sha=sha2,
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled'},
                {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 89 * 60)},
            ],
        ))
        code3, data3, _ = self.run_wait([str(self.PR), sha2, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['verdict'], 'waiting')

        # Old shape loaded directly at minute 90 when rerun started at minute 89 -> waiting
        sha3 = 'e' * 40
        state.write_json(self.state_file(sha=sha3), {
            'pr': self.PR,
            'sha': sha3,
            'first_seen': t0,
            'anchor': t0,
            'head_seen': True,
            'running_since': {'test': t0},
            'seen_queued': [],
            'all_green_poll': None,
        })
        self.clock.t = t0 + 90 * 60
        self.set_gh(self.base_routes(
            sha=sha3,
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'cancelled'},
                {'id': 2, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 89 * 60)},
            ],
        ))
        code4, data4, _ = self.run_wait([str(self.PR), sha3, '--once'])
        self.assertEqual(code4, 5)
        self.assertEqual(data4['verdict'], 'waiting')


class AnchorTimeTest(PrWaitCase):
    def test_started_an_hour_after_bot_commented_is_ready(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        push_ts = t0 - 3600
        routes = self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(push_ts)}],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Reviewed the diff, looks good.',
                 'created_at': iso(push_ts + 120), 'updated_at': iso(push_ts + 120),
                 'html_url': 'https://example.com/ic/late'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/ic/late')
        self.assertEqual(data['waited_minutes'], 60.0)
        rec = state.read_json(self.state_file())
        self.assertEqual(rec.get('anchor'), push_ts)

    def test_comment_on_previous_head_before_anchor_still_pending(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        push_ts = t0 - 3600
        routes = self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(push_ts)}],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Review of previous head.',
                 'created_at': iso(push_ts - 300), 'updated_at': iso(push_ts - 300),
                 'html_url': 'https://example.com/ic/prev-head'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 5)
        self.assertEqual(data['verdict'], 'waiting')
        self.assertEqual(data['bots']['items']['claude']['status'], 'pending')
        self.assertEqual(data['waited_minutes'], 60.0)

    def test_anchor_check_suites_paginated_uses_earliest(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        page1 = [{'id': i, 'created_at': iso(t0 - 1800)} for i in range(1, 101)]
        page2 = [{'id': 101, 'created_at': iso(t0 - 3600)}]
        routes = self.base_routes(
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Review posted 40m ago.',
                 'created_at': iso(t0 - 2400), 'updated_at': iso(t0 - 2400),
                 'html_url': 'https://example.com/ic/p2'},
            ],
        )
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-suites?per_page=100&page=1'] = {
            'total_count': 101, 'check_suites': page1,
        }
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-suites?per_page=100&page=2'] = {
            'total_count': 101, 'check_suites': page2,
        }
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 0)
        self.assertEqual(data['waited_minutes'], 60.0)
        self.assertTrue(any('check-suites' in ' '.join(c) and 'page=2' in ' '.join(c)
                            for c in self.gh_calls()))

    def test_anchor_falls_back_to_check_runs_and_statuses_when_no_suites(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        routes = self.base_routes(
            check_suites=[],
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success',
                 'started_at': iso(t0 - 2400), 'created_at': iso(t0 - 2500)},
            ],
            statuses=[
                {'id': 10, 'context': 'ext', 'state': 'success', 'created_at': iso(t0 - 3000)},
            ],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Reviewed after status.',
                 'created_at': iso(t0 - 2700), 'updated_at': iso(t0 - 2700),
                 'html_url': 'https://example.com/ic/fb'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 0)
        self.assertEqual(data['waited_minutes'], 50.0)
        rec = state.read_json(self.state_file())
        self.assertEqual(rec.get('anchor'), t0 - 3000)

    def test_anchor_drives_90m_and_3h_ceilings_and_persists_across_restarts(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        # 70 min after push -> only 20 min left until 90-min bot ceiling
        self.set_gh(self.base_routes(check_suites=[{'id': 1, 'created_at': iso(t0 - 70 * 60)}]))
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '600'])
        self.assertEqual(code, 8)
        self.assertEqual(data['verdict'], 'ceiling')
        self.assertEqual(data['waited_minutes'], 90.0)
        self.assertEqual(sum(self.clock.sleeps), 20 * 60)

        # Restart with persisted anchor does not need check-suites again
        self.clock.sleeps.clear()
        routes = self.base_routes()
        routes.pop(f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-suites?per_page=100&page=1', None)
        self.set_gh(routes)
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 8)
        self.assertEqual(data2['waited_minutes'], 90.0)

        # 3-hour queued ceiling also anchored on check suite created_at
        sha2 = 'd' * 40
        self.clock = FakeClock()
        t1 = self.clock.t
        self.write_config('required_ci: [test]\n')
        self.set_gh(self.base_routes(
            sha=sha2,
            check_suites=[{'id': 1, 'created_at': iso(t1 - 160 * 60)}],
            check_runs=[{'id': 1, 'name': 'test', 'status': 'queued', 'conclusion': None}],
        ))
        code3, data3, _ = self.run_wait([str(self.PR), sha2, '--interval', '600'])
        self.assertEqual(code3, 8)
        self.assertEqual(data3['verdict'], 'ceiling')
        self.assertEqual(data3['waited_minutes'], 180.0)
        self.assertEqual(sum(self.clock.sleeps), 20 * 60)


class BotCheckRunTest(PrWaitCase):
    def test_bot_check_run_queued_or_running_is_pending_despite_comments(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        for status in ('queued', 'in_progress'):
            routes = self.base_routes(
                check_runs=[
                    {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                    {'id': 2, 'name': 'claude-review', 'status': status, 'conclusion': None,
                     'html_url': 'https://example.com/runs/2'},
                ],
                reviews=[
                    {'user': {'login': 'claude[bot]'}, 'commit_id': self.SHA, 'state': 'COMMENTED',
                     'body': 'Working on it...', 'html_url': 'https://example.com/rev/wip'},
                ],
                issue_comments=[
                    {'user': {'login': 'claude[bot]'}, 'body': 'Claude is reviewing this PR...',
                     'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
                     'html_url': 'https://example.com/ic/wip'},
                ],
            )
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
            self.assertEqual(code, 5, status)
            self.assertEqual(data['bots']['items']['claude']['status'], 'pending', status)

    def test_bot_check_run_success_without_and_with_comment(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        # Success with no comment
        routes = self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
                 'html_url': 'https://example.com/runs/9'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        item = data['bots']['items']['claude']
        self.assertEqual(item['status'], 'reviewed')
        self.assertEqual(item['kind'], 'check')
        self.assertEqual(item['url'], 'https://example.com/runs/9')
        self.assertIsNone(item.get('comment_url'))

        # Success with a comment on this SHA -> lists comment_url too
        routes = self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
                 'html_url': 'https://example.com/runs/9'},
            ],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'LGTM, minor nit in foo.py.',
                 'created_at': iso(t0 + 10), 'updated_at': iso(t0 + 10),
                 'html_url': 'https://example.com/ic/5'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        item = data['bots']['items']['claude']
        self.assertEqual(item['status'], 'reviewed')
        self.assertEqual(item['kind'], 'check')
        self.assertEqual(item['url'], 'https://example.com/runs/9')
        self.assertEqual(item.get('comment_url'), 'https://example.com/ic/5')

    def test_bot_check_run_exact_and_non_alnum_separators_only(self):
        self.write_config('required_ci: [test]\nreview_bots: [Claude[bot]]\n')
        for name in ('claude', 'Claude', 'claude-review', 'Claude Review', 'claude/review', 'claude_review'):
            routes = self.base_routes(check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': name, 'status': 'completed', 'conclusion': 'success',
                 'html_url': 'https://example.com/runs/2'},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
            self.assertEqual(code, 0, name)
            self.assertEqual(data['bots']['items']['Claude[bot]']['kind'], 'check', name)

        # Alphanumeric continuation must NOT match -> falls back to comment/review rule (pending)
        for name in ('claudette', 'claude2', 'claudeReview'):
            routes = self.base_routes(check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': name, 'status': 'completed', 'conclusion': 'success',
                 'html_url': 'https://example.com/runs/2'},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
            self.assertEqual(code, 5, name)
            self.assertEqual(data['bots']['items']['Claude[bot]']['status'], 'pending', name)

    def test_bot_check_run_other_conclusions_failed_and_wait_until_ceiling(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        for conclusion in ('failure', 'cancelled', 'timed_out'):
            routes = self.base_routes(check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 2, 'name': 'claude-review', 'status': 'completed', 'conclusion': conclusion,
                 'html_url': 'https://example.com/runs/2'},
            ])
            self.set_gh(routes)
            code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
            self.assertEqual(code, 5, conclusion)
            self.assertEqual(data['verdict'], 'waiting', conclusion)
            self.assertEqual(data['bots']['items']['claude']['status'], 'failed', conclusion)
            self.assertIn('claude', data['detail'], conclusion)

        # Without --once, waits until 90-min ceiling and names the failed bot in detail
        self.clock = FakeClock()
        sha2 = 'e' * 40
        routes = self.base_routes(sha=sha2, check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'failure',
             'html_url': 'https://example.com/runs/2'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), sha2, '--interval', '600'])
        self.assertEqual(code, 8)
        self.assertEqual(data['verdict'], 'ceiling')
        self.assertEqual(data['bots']['items']['claude']['status'], 'failed')
        self.assertIn('claude', data['detail'])
        self.assertEqual(data['waited_minutes'], 90.0)

    def test_bot_check_run_real_case_skipped_claude_beside_claude_review_success(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        # Real repo shape: several `claude` runs with `skipped` (mention-triggered workflow)
        # beside `claude-review` with `success`.
        routes = self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
                {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped',
                 'html_url': 'https://example.com/runs/10'},
                {'id': 11, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped',
                 'html_url': 'https://example.com/runs/11'},
                {'id': 12, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped',
                 'html_url': 'https://example.com/runs/12'},
                {'id': 20, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
                 'html_url': 'https://example.com/runs/20'},
            ],
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Looks good overall.',
                 'created_at': iso(t0 + 10), 'updated_at': iso(t0 + 10),
                 'html_url': 'https://example.com/ic/20'},
            ],
        )
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        item = data['bots']['items']['claude']
        self.assertEqual(item['status'], 'reviewed')
        self.assertEqual(item['kind'], 'check')
        self.assertEqual(item['url'], 'https://example.com/runs/20')
        self.assertEqual(item.get('comment_url'), 'https://example.com/ic/20')

    def test_bot_check_run_only_skipped_or_neutral_falls_back_to_review_comment(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        t0 = self.clock.t
        skipped_neutral_runs = [
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped',
             'html_url': 'https://example.com/runs/10'},
            {'id': 11, 'name': 'claude-info', 'status': 'completed', 'conclusion': 'neutral',
             'html_url': 'https://example.com/runs/11'},
        ]
        # No review or comment yet -> pending (not failed, not reviewed)
        self.set_gh(self.base_routes(check_runs=skipped_neutral_runs))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['bots']['items']['claude']['status'], 'pending')
        self.assertIsNone(data1['bots']['items']['claude']['kind'])

        # With a comment after anchor -> reviewed via comment rule
        self.set_gh(self.base_routes(
            check_runs=skipped_neutral_runs,
            issue_comments=[
                {'user': {'login': 'claude[bot]'}, 'body': 'Reviewed by comment.',
                 'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5),
                 'html_url': 'https://example.com/ic/fallback'},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 0)
        self.assertEqual(data2['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data2['bots']['items']['claude']['kind'], 'comment')
        self.assertEqual(data2['bots']['items']['claude']['url'], 'https://example.com/ic/fallback')

    def test_bot_check_run_precedence_and_latest_per_name(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        # Any remaining queued/running -> pending even if another succeeded
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped'},
            {'id': 20, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
             'html_url': 'https://example.com/runs/20'},
            {'id': 21, 'name': 'claude-security', 'status': 'in_progress', 'conclusion': None,
             'html_url': 'https://example.com/runs/21'},
        ]))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['bots']['items']['claude']['status'], 'pending')

        # None queued/running, one succeeded and another failed -> reviewed
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped'},
            {'id': 20, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
             'html_url': 'https://example.com/runs/20'},
            {'id': 21, 'name': 'claude-security', 'status': 'completed', 'conclusion': 'failure',
             'html_url': 'https://example.com/runs/21'},
        ]))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 0)
        self.assertEqual(data2['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data2['bots']['items']['claude']['url'], 'https://example.com/runs/20')

        # Latest run per name: older failure superseded by skipped (ignored), no other run -> pending via comment rule
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'failure'},
            {'id': 11, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped'},
        ]))
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['bots']['items']['claude']['status'], 'pending')

        # Latest run per name: older skipped superseded by failure -> failed
        self.set_gh(self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 10, 'name': 'claude', 'status': 'completed', 'conclusion': 'skipped'},
            {'id': 11, 'name': 'claude', 'status': 'completed', 'conclusion': 'failure',
             'html_url': 'https://example.com/runs/11'},
        ]))
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 5)
        self.assertEqual(data4['bots']['items']['claude']['status'], 'failed')
        self.assertEqual(data4['bots']['items']['claude']['url'], 'https://example.com/runs/11')

    def test_bot_check_run_rerun_success_supersedes_failure(self):
        self.write_config('required_ci: [test]\nreview_bots: [claude]\n')
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'failure',
             'html_url': 'https://example.com/runs/2'},
            {'id': 3, 'name': 'claude-review', 'status': 'completed', 'conclusion': 'success',
             'html_url': 'https://example.com/runs/3'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait()
        self.assertEqual(code, 0)
        self.assertEqual(data['bots']['items']['claude']['status'], 'reviewed')
        self.assertEqual(data['bots']['items']['claude']['url'], 'https://example.com/runs/3')


class AllModeStabilityTest(PrWaitCase):
    def test_all_mode_once_needs_two_matching_polls_30s_apart(self):
        # Neither required_ci nor branch protection -> all mode
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(routes)
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['verdict'], 'waiting')
        self.assertEqual(data1['checks']['source'], 'all')

        # 20s later: still too soon (< 30s)
        self.clock.t += 20
        self.set_gh(routes)
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['verdict'], 'waiting')

        # 30s after poll 1: now ready!
        self.clock.t += 10
        self.set_gh(routes)
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 0)
        self.assertEqual(data3['verdict'], 'ready')

    def test_all_mode_new_check_name_resets_30s_window(self):
        r1 = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(r1)
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)

        # 35s later a second workflow has registered and passed -> different set, must wait another 30s
        self.clock.t += 35
        r2 = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'lint', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(r2)
        code2, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)

        # 20s after r2 -> still waiting
        self.clock.t += 20
        self.set_gh(r2)
        code3, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)

        # 30s after r2 -> ready
        self.clock.t += 10
        self.set_gh(r2)
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 0)
        self.assertEqual(data4['verdict'], 'ready')

    def test_all_mode_non_consecutive_pending_poll_resets_streak(self):
        r_green = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        r_pending = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
            {'id': 2, 'name': 'lint', 'status': 'in_progress', 'conclusion': None},
        ])
        self.set_gh(r_green)
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)

        # Intervening poll has a pending check -> breaks streak
        self.clock.t += 20
        self.set_gh(r_pending)
        code2, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)

        # 35s after poll 1, even if check set matches poll 1 again, must NOT count as consecutive
        self.clock.t += 15
        self.set_gh(r_green)
        code3, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)

        # 30s after poll 3 -> ready
        self.clock.t += 30
        self.set_gh(r_green)
        code4, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 0)

    def test_all_mode_continuous_loop_waits_at_least_30s(self):
        routes = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '60'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertGreaterEqual(sum(self.clock.sleeps), 30)

    def test_all_mode_failed_read_clears_stored_green_poll_across_once_runs(self):
        r_green = self.base_routes(check_runs=[
            {'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'},
        ])
        r_fail = self.base_routes(check_runs=[])
        r_fail[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=1'] = {
            '__exit__': 1, '__stderr__': 'temporary 502\n',
        }
        # Poll 1: green, stores all_green_poll
        self.set_gh(r_green)
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertIsNotNone(state.read_json(self.state_file()).get('all_green_poll'))

        # Poll 2: failed read clears stored green poll
        self.clock.t += 20
        self.set_gh(r_fail)
        code2, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)
        self.assertIsNone(state.read_json(self.state_file()).get('all_green_poll'))

        # Poll 3 (35s after poll 1): must NOT be ready yet because poll 2 failed
        self.clock.t += 15
        self.set_gh(r_green)
        code3, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)

        # Poll 4 (30s after poll 3): two consecutive green polls -> ready
        self.clock.t += 30
        self.set_gh(r_green)
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 0)
        self.assertEqual(data4['verdict'], 'ready')

    def test_all_mode_failed_read_clears_stored_green_poll_in_loop(self):
        green_runs = {
            'total_count': 1,
            'check_runs': [{'id': 1, 'name': 'test', 'status': 'completed', 'conclusion': 'success'}],
        }
        fail_runs = {'__exit__': 1, '__stderr__': 'temporary 502\n'}
        routes = self.base_routes()
        routes[f'repos/{{owner}}/{{repo}}/commits/{self.SHA}/check-runs?per_page=100&page=1'] = {
            '__seq__': [green_runs, fail_runs, green_runs, green_runs],
        }
        self.set_gh(routes)
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '40'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        # Poll 1 sleeps 30s -> poll 2 fails and clears green poll, sleeps 40s -> poll 3 stores green, sleeps 30s -> poll 4 ready
        self.assertEqual(self.clock.sleeps, [30.0, 40.0, 30.0])

    def test_required_ci_and_branch_protection_skip_30s_stability(self):
        # required_ci: immediate ready on --once
        self.write_config('required_ci: [test]\n')
        self.set_gh(self.base_routes())
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')

        # branch_protection: immediate ready on --once
        os.remove(os.path.join(self.repo, '.claude', 'foreman.config.md'))
        sha2 = 'f' * 40
        self.set_gh(self.base_routes(
            sha=sha2,
            protection={'checks': [{'context': 'test'}], 'contexts': ['test']},
        ))
        code2, data2, _ = self.run_wait([str(self.PR), sha2, '--once'])
        self.assertEqual(code2, 0)
        self.assertEqual(data2['checks']['source'], 'branch_protection')


class DualApiSameNameTest(PrWaitCase):
    def test_required_ci_fail_and_newer_pass_both_orders(self):
        self.write_config('required_ci: [ci]\n')
        t0 = self.clock.t

        # Failed check run followed by newer successful commit status -> ci-failed
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'completed', 'conclusion': 'failure',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 10, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 20), 'updated_at': iso(t0 + 30)},
            ],
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 3)
        self.assertEqual(data1['verdict'], 'ci-failed')
        self.assertEqual(data1['checks']['required'], ['ci'])
        self.assertEqual(data1['checks']['failed'], ['ci'])
        self.assertEqual(data1['checks']['passed'], [])

        # Failed commit status followed by newer successful check run -> ci-failed
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 2, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'started_at': iso(t0 + 20), 'completed_at': iso(t0 + 30)},
            ],
            statuses=[
                {'id': 11, 'context': 'ci', 'state': 'failure',
                 'created_at': iso(t0), 'updated_at': iso(t0 + 10)},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 3)
        self.assertEqual(data2['verdict'], 'ci-failed')
        self.assertEqual(data2['checks']['required'], ['ci'])
        self.assertEqual(data2['checks']['failed'], ['ci'])
        self.assertEqual(data2['checks']['passed'], [])

    def test_required_ci_pending_or_queued_plus_passed_and_both_running(self):
        self.write_config('required_ci: [ci]\n')
        t0 = self.clock.t

        # Running check run + newer successful commit status -> waiting (pending)
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[
                {'id': 10, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 10), 'updated_at': iso(t0 + 20)},
            ],
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)
        self.assertEqual(data1['checks']['pending'], ['ci'])
        self.assertEqual(data1['checks']['passed'], [])
        self.assertEqual(data1['checks']['queued'], [])

        # Pending commit status + newer successful check run -> waiting (pending)
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 2, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'started_at': iso(t0 + 10), 'completed_at': iso(t0 + 20)},
            ],
            statuses=[
                {'id': 11, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0), 'updated_at': iso(t0 + 5)},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)
        self.assertEqual(data2['checks']['pending'], ['ci'])
        self.assertEqual(data2['checks']['passed'], [])
        self.assertEqual(data2['checks']['queued'], [])

        # Queued check run + newer successful commit status -> waiting (queued)
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 3, 'name': 'ci', 'status': 'queued', 'conclusion': None,
                 'created_at': iso(t0)},
            ],
            statuses=[
                {'id': 12, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 10), 'updated_at': iso(t0 + 20)},
            ],
        ))
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['checks']['queued'], ['ci'])
        self.assertEqual(data3['checks']['pending'], [])
        self.assertEqual(data3['checks']['passed'], [])

        # Both running -> pending without duplicates
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 4, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[
                {'id': 13, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5)},
            ],
        ))
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 5)
        self.assertEqual(data4['checks']['pending'], ['ci'])
        self.assertEqual(data4['checks']['queued'], [])

        # Queued check run + pending commit status -> pending only, no duplicates
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 5, 'name': 'ci', 'status': 'queued', 'conclusion': None,
                 'created_at': iso(t0)},
            ],
            statuses=[
                {'id': 14, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 5), 'updated_at': iso(t0 + 5)},
            ],
        ))
        code5, data5, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code5, 5)
        self.assertEqual(data5['checks']['pending'], ['ci'])
        self.assertEqual(data5['checks']['queued'], [])

    def test_required_ci_both_passed_including_superseded_and_skipped_neutral(self):
        self.write_config('required_ci: [ci, skip-check, neut-check]\n')
        t0 = self.clock.t
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'completed', 'conclusion': 'failure',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 10)},
                {'id': 2, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'started_at': iso(t0 + 20), 'completed_at': iso(t0 + 30)},
                {'id': 3, 'name': 'skip-check', 'status': 'completed', 'conclusion': 'skipped',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 10)},
                {'id': 4, 'name': 'neut-check', 'status': 'completed', 'conclusion': 'neutral',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 10, 'context': 'ci', 'state': 'failure',
                 'created_at': iso(t0), 'updated_at': iso(t0 + 5)},
                {'id': 11, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 15), 'updated_at': iso(t0 + 25)},
                {'id': 12, 'context': 'skip-check', 'state': 'success',
                 'created_at': iso(t0 + 15), 'updated_at': iso(t0 + 25)},
                {'id': 13, 'context': 'neut-check', 'state': 'success',
                 'created_at': iso(t0 + 15), 'updated_at': iso(t0 + 25)},
            ],
        ))
        code, data, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code, 0)
        self.assertEqual(data['verdict'], 'ready')
        self.assertEqual(data['checks']['required'], ['ci', 'skip-check', 'neut-check'])
        self.assertEqual(data['checks']['passed'], ['ci', 'skip-check', 'neut-check'])
        self.assertEqual(data['checks']['skipped'], ['skip-check'])
        self.assertEqual(data['checks']['neutral'], ['neut-check'])
        self.assertEqual(data['checks']['failed'], [])

    def test_branch_protection_dual_api_orders_pending_and_both_passed(self):
        t0 = self.clock.t
        prot = {'checks': [{'context': 'ci'}], 'contexts': ['ci']}

        # Failed check run + newer passing status
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'completed', 'conclusion': 'failure',
                 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 10, 'context': 'ci', 'state': 'success', 'updated_at': iso(t0 + 20)},
            ],
            protection=prot,
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 3)
        self.assertEqual(data1['checks']['source'], 'branch_protection')
        self.assertEqual(data1['checks']['failed'], ['ci'])

        # Failed status + newer passing check run
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 2, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'completed_at': iso(t0 + 20)},
            ],
            statuses=[
                {'id': 11, 'context': 'ci', 'state': 'error', 'updated_at': iso(t0 + 10)},
            ],
            protection=prot,
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 3)
        self.assertEqual(data2['checks']['source'], 'branch_protection')
        self.assertEqual(data2['checks']['failed'], ['ci'])

        # Pending status + newer passing check run
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 3, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'completed_at': iso(t0 + 20)},
            ],
            statuses=[
                {'id': 12, 'context': 'ci', 'state': 'pending', 'updated_at': iso(t0 + 10)},
            ],
            protection=prot,
        ))
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['checks']['pending'], ['ci'])

        # Both passed -> ready without duplicates; non-required dual-api failure listed once
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 4, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'completed_at': iso(t0 + 10)},
                {'id': 5, 'name': 'extra', 'status': 'completed', 'conclusion': 'failure',
                 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 13, 'context': 'ci', 'state': 'success', 'updated_at': iso(t0 + 20)},
                {'id': 14, 'context': 'extra', 'state': 'success', 'updated_at': iso(t0 + 20)},
            ],
            protection=prot,
        ))
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 0)
        self.assertEqual(data4['checks']['source'], 'branch_protection')
        self.assertEqual(data4['checks']['required'], ['ci'])
        self.assertEqual(data4['checks']['passed'], ['ci'])
        self.assertEqual(data4['checks']['non_required_failed'], ['extra'])

    def test_all_mode_dual_api_orders_pending_and_both_passed(self):
        t0 = self.clock.t

        # Failed check run + newer passing status -> ci-failed
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'completed', 'conclusion': 'failure',
                 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 10, 'context': 'ci', 'state': 'success', 'updated_at': iso(t0 + 20)},
            ],
        ))
        code1, data1, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 3)
        self.assertEqual(data1['checks']['source'], 'all')
        self.assertEqual(data1['checks']['required'], ['ci'])
        self.assertEqual(data1['checks']['failed'], ['ci'])

        # Failed status + newer passing check run -> ci-failed
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 2, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'completed_at': iso(t0 + 20)},
            ],
            statuses=[
                {'id': 11, 'context': 'ci', 'state': 'failure', 'updated_at': iso(t0 + 10)},
            ],
        ))
        code2, data2, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 3)
        self.assertEqual(data2['checks']['source'], 'all')
        self.assertEqual(data2['checks']['required'], ['ci'])
        self.assertEqual(data2['checks']['failed'], ['ci'])

        # One pending + one passed -> waiting
        self.set_gh(self.base_routes(
            check_runs=[
                {'id': 3, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 12, 'context': 'ci', 'state': 'success', 'updated_at': iso(t0 + 20)},
            ],
        ))
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['checks']['source'], 'all')
        self.assertEqual(data3['checks']['required'], ['ci'])
        self.assertEqual(data3['checks']['pending'], ['ci'])

        # Both passed -> settles after 30s with no duplicates
        both_green = self.base_routes(
            check_runs=[
                {'id': 4, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'completed_at': iso(t0 + 10)},
            ],
            statuses=[
                {'id': 13, 'context': 'ci', 'state': 'success', 'updated_at': iso(t0 + 20)},
            ],
        )
        self.set_gh(both_green)
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--interval', '60'])
        self.assertEqual(code4, 0)
        self.assertEqual(data4['checks']['source'], 'all')
        self.assertEqual(data4['checks']['required'], ['ci'])
        self.assertEqual(data4['checks']['passed'], ['ci'])

    def test_dual_api_ceiling_timers_kept_apart(self):
        self.write_config('required_ci: [ci]\n')
        t0 = self.clock.t

        # Case 1: Check run starts at t0 (id=1), commit status starts at t0+60m (same numeric id=1).
        # Check run passes at t0+80m; commit status is still pending at t0+90m -> must stay waiting until t0+150m.
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[],
        ))
        code1, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code1, 5)

        self.clock.t = t0 + 60 * 60
        self.set_gh(self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 60 * 60), 'updated_at': iso(t0 + 60 * 60)},
            ],
        ))
        code2, _, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code2, 5)

        # At t0+90m: check run has passed, status has only been pending 30m -> waiting!
        self.clock.t = t0 + 90 * 60
        status_only_pending = self.base_routes(
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'completed', 'conclusion': 'success',
                 'started_at': iso(t0), 'completed_at': iso(t0 + 80 * 60)},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 60 * 60), 'updated_at': iso(t0 + 60 * 60)},
            ],
        )
        self.set_gh(status_only_pending)
        code3, data3, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code3, 5)
        self.assertEqual(data3['verdict'], 'waiting')

        # At t0+150m (90m after status started): hits ceiling!
        self.clock.t = t0 + 150 * 60
        self.set_gh(status_only_pending)
        code4, data4, _ = self.run_wait([str(self.PR), self.SHA, '--once'])
        self.assertEqual(code4, 8)
        self.assertEqual(data4['verdict'], 'ceiling')
        self.assertEqual(data4['waited_minutes'], 150.0)

        # Case 2: Both running simultaneously (check run from t0, newer status from t0+60m).
        # At t0+90m check run hits 90m ceiling even though status is newer!
        sha2 = '1' * 40
        self.clock = FakeClock(t0)
        both_running = self.base_routes(
            sha=sha2,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 60 * 60), 'updated_at': iso(t0 + 60 * 60)},
            ],
        )
        self.clock.t = t0 + 90 * 60
        self.set_gh(both_running)
        code5, data5, _ = self.run_wait([str(self.PR), sha2, '--once'])
        self.assertEqual(code5, 8)
        self.assertEqual(data5['verdict'], 'ceiling')
        self.assertEqual(data5['checks']['pending'], ['ci'])

        # Case 3: Reverse — status started at t0 (id=1), check run starts at t0+60m (id=1).
        # Status passes at t0+80m -> check run gets full 90m until t0+150m.
        sha3 = '2' * 40
        self.clock = FakeClock(t0)
        self.set_gh(self.base_routes(
            sha=sha3,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0), 'updated_at': iso(t0)},
            ],
        ))
        self.assertEqual(self.run_wait([str(self.PR), sha3, '--once'])[0], 5)

        self.clock.t = t0 + 90 * 60
        run_only_pending = self.base_routes(
            sha=sha3,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0 + 60 * 60)},
            ],
            statuses=[
                {'id': 2, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 80 * 60), 'updated_at': iso(t0 + 80 * 60)},
            ],
        )
        self.set_gh(run_only_pending)
        code6, data6, _ = self.run_wait([str(self.PR), sha3, '--once'])
        self.assertEqual(code6, 5)
        self.assertEqual(data6['verdict'], 'waiting')

        self.clock.t = t0 + 150 * 60
        self.set_gh(run_only_pending)
        code7, data7, _ = self.run_wait([str(self.PR), sha3, '--once'])
        self.assertEqual(code7, 8)
        self.assertEqual(data7['verdict'], 'ceiling')

        # Case 4: Check run queued since t0 while status is pending (started t0+120m).
        # At t0+180m: status only 60m old, but queued check run hits 3h queued ceiling.
        sha4 = '3' * 40
        self.clock = FakeClock(t0 + 180 * 60)
        self.set_gh(self.base_routes(
            sha=sha4,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'queued', 'conclusion': None,
                 'created_at': iso(t0)},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0 + 120 * 60), 'updated_at': iso(t0 + 120 * 60)},
            ],
        ))
        code8, data8, _ = self.run_wait([str(self.PR), sha4, '--once'])
        self.assertEqual(code8, 8)
        self.assertEqual(data8['verdict'], 'ceiling')
        self.assertIn('queued', data8['detail'])

        # Case 5: Check run queued while status is pending (no started_at when run starts later).
        # Status passes at t0+30m, check run starts running without started_at at t0+120m -> gets 90m until t0+210m.
        sha5 = '4' * 40
        self.clock = FakeClock(t0)
        self.set_gh(self.base_routes(
            sha=sha5,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'queued', 'conclusion': None},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0), 'updated_at': iso(t0)},
            ],
        ))
        self.assertEqual(self.run_wait([str(self.PR), sha5, '--once'])[0], 5)

        self.clock.t = t0 + 120 * 60
        run_started_no_ts = self.base_routes(
            sha=sha5,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None},
            ],
            statuses=[
                {'id': 2, 'context': 'ci', 'state': 'success',
                 'created_at': iso(t0 + 30 * 60), 'updated_at': iso(t0 + 30 * 60)},
            ],
        )
        self.set_gh(run_started_no_ts)
        self.assertEqual(self.run_wait([str(self.PR), sha5, '--once'])[0], 5)

        self.clock.t = t0 + 209 * 60
        self.set_gh(run_started_no_ts)
        self.assertEqual(self.run_wait([str(self.PR), sha5, '--once'])[0], 5)

        self.clock.t = t0 + 210 * 60
        self.set_gh(run_started_no_ts)
        code9, data9, _ = self.run_wait([str(self.PR), sha5, '--once'])
        self.assertEqual(code9, 8)
        self.assertEqual(data9['verdict'], 'ceiling')
        self.assertEqual(data9['waited_minutes'], 210.0)

        # Case 6: Both check run and commit status exceed 90m -> 'ci' reported once in detail.
        sha6 = '5' * 40
        self.clock = FakeClock(t0 + 90 * 60)
        self.set_gh(self.base_routes(
            sha=sha6,
            check_suites=[{'id': 1, 'created_at': iso(t0)}],
            check_runs=[
                {'id': 1, 'name': 'ci', 'status': 'in_progress', 'conclusion': None,
                 'started_at': iso(t0)},
            ],
            statuses=[
                {'id': 1, 'context': 'ci', 'state': 'pending',
                 'created_at': iso(t0), 'updated_at': iso(t0)},
            ],
        ))
        code10, data10, _ = self.run_wait([str(self.PR), sha6, '--once'])
        self.assertEqual(code10, 8)
        self.assertEqual(data10['detail'], 'running check(s) exceeded 90 min: ci')


if __name__ == '__main__':
    unittest.main()
