import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 'scripts', 'red-on-base.py')

FAKE_RUNNER = r'''#!/usr/bin/env python3
"""Tiny fake test runner for test_red_on_base.py.

Usage: fake_runner.py <format> <out> <files...>

Each test file is a JSON object mapping test names to specs, or containing {"load_error": "msg"}:
  {"tests": {"suite test 1": {"pass_if_contains": ["src/app.ts", "FIXED"], "fail_msg": "expected FIXED\nstack..."}}}
  or {"tests": {"suite skipped": {"status": "skipped"}}}
  or {"load_error": "Cannot find module './newHelper'\n    at ..."}
  or {"require_file": ".setup-done", ...}

Env hooks for edge-case tests:
  FAKE_EXIT_CODE       force runner exit status (proves exit code is ignored)
  FAKE_SLEEP           sleep N seconds before writing output (timeout / SIGTERM tests)
  FAKE_PIDFILE         write runner pid before sleeping
  FAKE_BAD_OUTPUT      write unparseable text to <out>
  FAKE_NO_OUTPUT       skip writing <out>
  FAKE_EMPTY_JUNIT_ERR write a <testsuite errors="1" tests="0"/> with no child <error>
"""
import json
import os
import sys
import time
import xml.etree.ElementTree as ET


def main():
    fmt, out, files = sys.argv[1], sys.argv[2], sys.argv[3:]
    pidfile = os.environ.get('FAKE_PIDFILE')
    if pidfile:
        with open(pidfile, 'w') as f:
            f.write(str(os.getpid()))
    delay = float(os.environ.get('FAKE_SLEEP', '0'))
    if delay > 0:
        time.sleep(delay)
    if os.environ.get('FAKE_NO_OUTPUT'):
        sys.exit(int(os.environ.get('FAKE_EXIT_CODE', '0')))
    if os.environ.get('FAKE_BAD_OUTPUT'):
        with open(out, 'w') as f:
            f.write('not valid output {{{')
        sys.exit(int(os.environ.get('FAKE_EXIT_CODE', '0')))

    cwd = os.getcwd()
    suites = []
    for fpath in files:
        with open(fpath, 'r', encoding='utf-8') as f:
            spec = json.load(f)
        req = spec.get('require_file')
        if req and not os.path.exists(os.path.join(cwd, req)):
            suites.append({'file': fpath, 'load_error': f'missing required setup file {req}', 'tests': []})
            continue
        req_src = spec.get('load_if_exists')
        if req_src and not os.path.exists(os.path.join(cwd, req_src)):
            suites.append({'file': fpath, 'load_error': spec.get('load_error', f'Cannot find {req_src}'), 'tests': []})
            continue
        if 'load_error' in spec and not req_src:
            suites.append({'file': fpath, 'load_error': spec['load_error'], 'tests': []})
            continue
        results = []
        for name, t in spec.get('tests', {}).items():
            omit_cond = t.get('omit_if_not_contains')
            if omit_cond:
                target, needle = omit_cond
                full = os.path.join(cwd, target)
                content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
                if needle not in content:
                    continue
            omit_has = t.get('omit_if_contains')
            if omit_has:
                target, needle = omit_has
                full = os.path.join(cwd, target)
                content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
                if needle in content:
                    continue
            status = t.get('status')
            fail_msg = ''
            if status is None:
                skip_cond = t.get('skip_if_not_contains')
                cond = t.get('pass_if_contains')
                if skip_cond:
                    target, needle = skip_cond
                    full = os.path.join(cwd, target)
                    content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
                    status = 'passed' if needle in content else 'skipped'
                elif cond:
                    target, needle = cond
                    full = os.path.join(cwd, target)
                    content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
                    if needle in content:
                        status = 'passed'
                    else:
                        status = 'failed'
                        fail_msg = t.get('fail_msg', f'AssertionError: {needle!r} not in {target}\n    at test:1')
                else:
                    status = 'passed'
            elif status == 'failed':
                fail_msg = t.get('fail_msg', 'AssertionError: forced failure\n    at test:1')
            elif status == 'skip_head_fail_base':
                target, needle = t['head_marker']
                full = os.path.join(cwd, target)
                content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
                if needle in content:
                    status = 'skipped'
                else:
                    status = 'failed'
                    fail_msg = t.get('fail_msg', 'failed on base while skipped at head')
            results.append({'name': name, 'status': status, 'fail_msg': fail_msg})
        suite_error = spec.get('suite_error')
        cond_se = spec.get('suite_error_if_not_contains')
        if cond_se:
            target, needle = cond_se
            full = os.path.join(cwd, target)
            content = open(full, encoding='utf-8').read() if os.path.exists(full) else ''
            if needle in content:
                suite_error = None
        suites.append({
            'file': fpath,
            'load_error': None,
            'suite_error': suite_error,
            'suite_error_mode': spec.get('suite_error_mode', 'element'),
            'tests': results,
        })

    if fmt == 'jest-json':
        test_results = []
        for s in suites:
            if s['load_error'] is not None:
                test_results.append({
                    'name': s['file'],
                    'status': 'failed',
                    'message': s['load_error'],
                    'assertionResults': [],
                })
            else:
                assertions = []
                any_fail = False
                for r in s['tests']:
                    st = 'pending' if r['status'] == 'skipped' else r['status']
                    if st == 'failed':
                        any_fail = True
                    assertions.append({
                        'fullName': r['name'],
                        'title': r['name'],
                        'status': st,
                        'failureMessages': [r['fail_msg']] if r['fail_msg'] else [],
                    })
                entry = {
                    'name': s['file'],
                    'status': 'failed' if (any_fail or s['suite_error'] is not None) else 'passed',
                    'assertionResults': assertions,
                }
                if s['suite_error'] is not None:
                    entry['message'] = s['suite_error']
                test_results.append(entry)
        with open(out, 'w', encoding='utf-8') as f:
            json.dump({'testResults': test_results}, f)
    elif fmt == 'junit':
        root = ET.Element('testsuites')
        for s in suites:
            if s['load_error'] is not None:
                ts = ET.SubElement(root, 'testsuite', name=s['file'], tests='0', errors='1', failures='0')
                if not os.environ.get('FAKE_EMPTY_JUNIT_ERR'):
                    err = ET.SubElement(ts, 'error', message=s['load_error'].splitlines()[0])
                    err.text = s['load_error']
            else:
                fails = sum(1 for r in s['tests'] if r['status'] == 'failed')
                skips = sum(1 for r in s['tests'] if r['status'] == 'skipped')
                extra_errs = 1 if s['suite_error'] is not None else 0
                ts = ET.SubElement(root, 'testsuite', name=s['file'],
                                   tests=str(len(s['tests'])), errors=str(extra_errs),
                                   failures=str(fails), skipped=str(skips))
                if s['suite_error'] is not None and s['suite_error_mode'] == 'element':
                    err = ET.SubElement(ts, 'error', message=s['suite_error'].splitlines()[0])
                    err.text = s['suite_error']
                for r in s['tests']:
                    tc = ET.SubElement(ts, 'testcase', classname=s['file'], name=r['name'])
                    if r['status'] == 'skipped':
                        ET.SubElement(tc, 'skipped')
                    elif r['status'] == 'failed':
                        fl = ET.SubElement(tc, 'failure', message=r['fail_msg'].splitlines()[0])
                        fl.text = r['fail_msg']
        ET.ElementTree(root).write(out, encoding='utf-8', xml_declaration=True)
    else:
        sys.exit(2)

    forced = os.environ.get('FAKE_EXIT_CODE')
    if forced is not None:
        sys.exit(int(forced))
    any_bad = any(
        s['load_error'] is not None
        or s.get('suite_error') is not None
        or any(r['status'] == 'failed' for r in s['tests'])
        for s in suites
    )
    sys.exit(1 if any_bad else 0)


if __name__ == '__main__':
    main()
'''


def git(cwd, *args):
    return subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def worktrees_of(repo):
    out = git(repo, 'worktree', 'list', '--porcelain')
    return [os.path.realpath(line[len('worktree '):]) for line in out.splitlines() if line.startswith('worktree ')]


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)


class RedOnBaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix='foreman-rob-test-'))
        self.runner = os.path.join(self.tmp, 'fake_runner.py')
        write(self.runner, FAKE_RUNNER)
        os.chmod(self.runner, os.stat(self.runner).st_mode | stat.S_IXUSR)
        self.repo = os.path.join(self.tmp, 'repo')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "BUG";\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'init')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def configure(self, repo=None, fmt='jest-json', paths='**/*.test.ts, **/*.test.tsx',
                  timeout=1, extra_yaml='', run_cmd=None, overlay=None):
        repo = repo or self.repo
        cmd = run_cmd or f'{sys.executable} {self.runner} {fmt} {{out}} {{files}}'
        overlay_line = f'  overlay: "{overlay}"\n' if overlay is not None else ''
        cfg_text = (
            '---\n'
            'regression_test:\n'
            f'  run: {cmd}\n'
            f'  format: {fmt}\n'
            f'  paths: "{paths}"\n'
            f'{overlay_line}'
            f'  timeout: {timeout}\n'
            f'{extra_yaml}'
            '---\n'
        )
        write(os.path.join(repo, '.claude', 'foreman.config.md'), cfg_text)

    def commit_config(self, **kwargs):
        self.configure(**kwargs)
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'add config')

    def run_rob(self, base='main', cwd=None, env_extra=None):
        env = dict(os.environ)
        env.pop('FOREMAN_CONFIG', None)
        if env_extra:
            env.update(env_extra)
        p = subprocess.run(
            [sys.executable, SCRIPT, base],
            cwd=cwd or self.repo,
            env=env,
            capture_output=True,
            text=True,
        )
        last = None
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        if lines:
            try:
                last = json.loads(lines[-1])
            except ValueError:
                last = None
        return p, last

    def make_fix_branch(self, test_rel='src/app.test.ts', test_spec=None, fix_app=True):
        git(self.repo, 'switch', '-q', '-c', 'fix-bug')
        if fix_app:
            write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        if test_spec is not None:
            write(os.path.join(self.repo, test_rel), json.dumps(test_spec))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fix: handle bug')

    def test_reproduced_both_formats_and_ignores_runner_exit_code(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'repro-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                base_sha = git(sub, 'rev-parse', 'HEAD').strip()
                git(sub, 'switch', '-q', '-c', 'fix-1')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {
                        'App fixes the bug': {
                            'pass_if_contains': ['src/app.ts', 'FIXED'],
                            'fail_msg': 'AssertionError: expected FIXED, got BUG\n    at src/app.test.ts:12',
                        },
                        'App unrelated test': {'status': 'passed'},
                    },
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: bug')
                head_sha = git(sub, 'rev-parse', 'HEAD').strip()
                before_wts = worktrees_of(sub)

                # Runner forced to exit 0 even when base fails, proving exit status is ignored.
                p, data = self.run_rob('main', cwd=sub, env_extra={'FAKE_EXIT_CODE': '0'})
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'reproduced')
                self.assertEqual(data['base'], base_sha)
                self.assertEqual(data['head'], head_sha)
                self.assertEqual(data['unloadable'], [])
                self.assertEqual(data['unmatched'], [])
                self.assertEqual(len(data['tests']), 1)
                self.assertEqual(data['tests'][0]['file'], 'src/app.test.ts')
                self.assertEqual(data['tests'][0]['name'], 'App fixes the bug')
                self.assertIn('AssertionError: expected FIXED, got BUG', data['tests'][0]['failure'])
                # Human-readable output prints the proving test and first line of its base failure.
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('App fixes the bug', body)
                self.assertIn('AssertionError: expected FIXED, got BUG', body)
                self.assertNotIn('at src/app.test.ts:12', body)
                # Scratch worktree removed.
                self.assertEqual(worktrees_of(sub), before_wts)

    def test_no_test_changed(self):
        self.commit_config()
        self.make_fix_branch(test_spec=None, fix_app=True)
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'no-test')
        self.assertEqual(data['tests'], [])
        self.assertEqual(data['unloadable'], [])
        self.assertEqual(data['unmatched'], [])

    def test_fails_on_head_both_formats(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'head-fail-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-bad')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {'broken test': {'status': 'failed', 'fail_msg': 'boom on head\nstack'}},
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: broken test')
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'fails-on-head')
                self.assertEqual(len(data['tests']), 1)
                self.assertEqual(data['tests'][0]['name'], 'broken test')

    def test_passes_on_base_both_formats_and_cleans_worktree(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'base-pass-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-weak')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {'weak test': {'status': 'passed'}},
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: weak test')
                before_wts = worktrees_of(sub)
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'passes-on-base')
                self.assertEqual(data['tests'], [])
                self.assertEqual(data['unloadable'], [])
                self.assertEqual(data['unmatched'], [])
                self.assertEqual(worktrees_of(sub), before_wts)

    def test_skipped_test_is_never_proof(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'skip-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-skip')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {
                        'skipped at head fails at base': {
                            'status': 'skip_head_fail_base',
                            'head_marker': ['src/app.ts', 'FIXED'],
                            'fail_msg': 'failed while skipped at head\nstack',
                        },
                        'passing test': {'status': 'passed'},
                    },
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: skipped')
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'inconclusive')
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('skipped at head fails at base', body)
                self.assertEqual(data['tests'], [])
                self.assertEqual([t['name'] for t in data['unmatched']], ['skipped at head fails at base'])

    def test_missing_at_head_fails_at_base_is_inconclusive_naming_test(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'missing-head-fail-base-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-missing-head')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {
                        'only on base and fails': {
                            'omit_if_contains': ['src/app.ts', 'FIXED'],
                            'status': 'failed',
                            'fail_msg': 'base-only failure\nstack',
                        },
                        'passing test': {'status': 'passed'},
                    },
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: base-only failing test')
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'inconclusive')
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('only on base and fails', body)
                self.assertEqual(data['tests'], [])
                self.assertEqual([t['name'] for t in data['unmatched']], ['only on base and fails'])

    def test_base_load_failure_only_is_inconclusive_both_formats(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'unload-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-new-import')
                write(os.path.join(sub, 'src', 'newHelper.ts'), 'export const x = 1;\n')
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'load_if_exists': 'src/newHelper.ts',
                    'load_error': "Cannot find module './newHelper'\n    at load",
                    'tests': {'uses new helper': {'status': 'passed'}},
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: with new helper')
                before_wts = worktrees_of(sub)
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'inconclusive')
                self.assertEqual(data['unloadable'], ['src/app.test.ts'])
                self.assertEqual(worktrees_of(sub), before_wts)

    def test_load_failure_and_real_proof_together_reproduces(self):
        for fmt in ('jest-json', 'junit'):
            with self.subTest(fmt=fmt):
                sub = os.path.join(self.tmp, f'both-{fmt}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-mixed')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                write(os.path.join(sub, 'src', 'newHelper.ts'), 'export const x = 1;\n')
                write(os.path.join(sub, 'src', 'helper.test.ts'), json.dumps({
                    'load_if_exists': 'src/newHelper.ts',
                    'load_error': "Cannot find module './newHelper'",
                    'tests': {'helper test': {'status': 'passed'}},
                }))
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {
                        'real regression test': {
                            'pass_if_contains': ['src/app.ts', 'FIXED'],
                            'fail_msg': 'expected FIXED',
                        },
                    },
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: mixed')
                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'reproduced')
                self.assertEqual(len(data['tests']), 1)
                self.assertEqual(data['tests'][0]['file'], 'src/app.test.ts')
                self.assertEqual(data['tests'][0]['name'], 'real regression test')
                self.assertEqual(data['unloadable'], ['src/helper.test.ts'])

    def test_inconclusive_not_configured(self):
        self.make_fix_branch(test_spec={'tests': {'t': {'status': 'passed'}}})
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')

    def test_inconclusive_setup_failed(self):
        self.commit_config(extra_yaml='worktree_setup: exit 7\n')
        self.make_fix_branch(test_spec={'tests': {'t': {'status': 'passed'}}})
        before_wts = worktrees_of(self.repo)
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')
        self.assertEqual(worktrees_of(self.repo), before_wts)

    def test_inconclusive_no_readable_result(self):
        self.commit_config()
        self.make_fix_branch(test_spec={'tests': {'t': {'status': 'passed'}}})
        for env_extra in ({'FAKE_NO_OUTPUT': '1'}, {'FAKE_BAD_OUTPUT': '1'}):
            with self.subTest(env_extra=env_extra):
                p, data = self.run_rob('main', env_extra=env_extra)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'inconclusive')

    def test_worktree_setup_runs_with_worktree_placeholder(self):
        self.commit_config(extra_yaml='worktree_setup: touch "{worktree}/.setup-done"\n')
        self.make_fix_branch(test_spec={
            'require_file': '.setup-done',
            'tests': {'needs setup': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'old bug'}},
        })
        # Make .setup-done exist in HEAD checkout (untracked, allowed), and rely on worktree_setup for base.
        write(os.path.join(self.repo, '.setup-done'), 'ok\n')
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')

    def test_renamed_test_file(self):
        self.commit_config()
        write(os.path.join(self.repo, 'src', 'old.test.ts'), json.dumps({
            'tests': {'existing': {'status': 'passed'}},
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'add old test')
        git(self.repo, 'switch', '-q', '-c', 'fix-rename')
        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        git(self.repo, 'mv', 'src/old.test.ts', 'src/renamed.test.ts')
        write(os.path.join(self.repo, 'src', 'renamed.test.ts'), json.dumps({
            'tests': {
                'existing': {'status': 'passed'},
                'regression on renamed': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'failed on base'},
            },
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fix: rename test and fix')
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual(data['tests'][0]['file'], 'src/renamed.test.ts')

    def test_paths_with_spaces_brackets_parentheses(self):
        self.commit_config()
        tricky = 'app/(marketing)/[orgId]/my page (v2).test.tsx'
        self.make_fix_branch(
            test_rel=tricky,
            test_spec={
                'tests': {
                    'Next.js route renders fixed': {
                        'pass_if_contains': ['src/app.ts', 'FIXED'],
                        'fail_msg': 'broken route',
                    },
                },
            },
        )
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual(data['tests'][0]['file'], tricky)

    def test_refuses_outside_repo_and_dirty_tree_except_worktree_env_files(self):
        outside = os.path.join(self.tmp, 'not-a-repo')
        os.makedirs(outside)
        p, _ = self.run_rob('main', cwd=outside)
        self.assertEqual(p.returncode, 2)
        self.assertIn('not in a git', p.stderr)

        self.commit_config(extra_yaml='worktree_env_files: [.env.local]\n')
        write(os.path.join(self.repo, '.env.local'), 'A=1\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'track env')
        self.make_fix_branch(test_spec={
            'tests': {'t': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'bug'}},
        })

        # Dirty tracked file -> exit 2.
        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "DIRTY";\n')
        p, _ = self.run_rob('main')
        self.assertEqual(p.returncode, 2)
        self.assertIn('uncommitted changes', p.stderr)
        git(self.repo, 'checkout', '--', 'src/app.ts')

        # Dirty worktree_env_files entry + untracked file -> allowed!
        write(os.path.join(self.repo, '.env.local'), 'A=2\n')
        write(os.path.join(self.repo, 'untracked.tmp'), 'junk\n')
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')

    def test_timeout_returns_inconclusive_and_removes_only_own_worktree(self):
        # Pre-existing sibling worktree must survive cleanup.
        sibling = os.path.join(self.tmp, 'sibling-wt')
        git(self.repo, 'worktree', 'add', '-q', sibling, '-b', 'other')
        # Timeout 0.02 min (~1.2s) while runner sleeps on base only (via a wrapper).
        head_marker = os.path.join(self.tmp, 'head-done')
        wrapper = os.path.join(self.tmp, 'sleep_on_base.py')
        write(wrapper, (
            '#!/usr/bin/env python3\n'
            'import os, subprocess, sys\n'
            f'm = {head_marker!r}\n'
            'env = dict(os.environ)\n'
            'if os.path.exists(m):\n'
            '    env["FAKE_SLEEP"] = "30"\n'
            'else:\n'
            '    open(m, "w").close()\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]], env=env))\n'
        ))
        os.chmod(wrapper, 0o755)
        self.commit_config(timeout='0.02', run_cmd=f'{sys.executable} {wrapper} jest-json {{out}} {{files}}')
        self.make_fix_branch(test_spec={'tests': {'t': {'status': 'passed'}}})
        before_wts = worktrees_of(self.repo)
        self.assertIn(sibling, before_wts)

        t0 = time.monotonic()
        p, data = self.run_rob('main')
        elapsed = time.monotonic() - t0
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')
        self.assertLess(elapsed, 15)
        self.assertEqual(worktrees_of(self.repo), before_wts)
        self.assertTrue(os.path.isdir(sibling))

    def test_sigterm_removes_only_own_worktree_and_kills_child(self):
        sibling = os.path.join(self.tmp, 'sibling-term-wt')
        git(self.repo, 'worktree', 'add', '-q', sibling, '-b', 'other-term')
        head_marker = os.path.join(self.tmp, 'term-head-done')
        pidfile = os.path.join(self.tmp, 'runner.pid')
        wrapper = os.path.join(self.tmp, 'sleep_term.py')
        write(wrapper, (
            '#!/usr/bin/env python3\n'
            'import os, subprocess, sys\n'
            f'm = {head_marker!r}\n'
            'env = dict(os.environ)\n'
            'if os.path.exists(m):\n'
            f'    env["FAKE_PIDFILE"] = {pidfile!r}\n'
            '    env["FAKE_SLEEP"] = "60"\n'
            'else:\n'
            '    open(m, "w").close()\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]], env=env))\n'
        ))
        os.chmod(wrapper, 0o755)
        self.commit_config(timeout=5, run_cmd=f'{sys.executable} {wrapper} jest-json {{out}} {{files}}')
        self.make_fix_branch(test_spec={'tests': {'t': {'status': 'passed'}}})
        before_wts = worktrees_of(self.repo)

        env = dict(os.environ)
        env.pop('FOREMAN_CONFIG', None)
        proc = subprocess.Popen(
            [sys.executable, SCRIPT, 'main'],
            cwd=self.repo, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not os.path.exists(pidfile) and proc.poll() is None:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(pidfile), 'base runner never started')
            with open(pidfile, encoding='utf-8') as f:
                child_pid = int(f.read().strip())
            # Confirm scratch worktree actually exists before sending SIGTERM.
            self.assertEqual(len(worktrees_of(self.repo)), len(before_wts) + 1)

            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 143)
            self.assertEqual(worktrees_of(self.repo), before_wts)
            self.assertTrue(os.path.isdir(sibling))
            # Child process in the runner's process group must be gone.
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()

    def test_uses_merge_base_not_base_tip_and_passes_abs_paths_and_external_out(self):
        args_log = os.path.join(self.tmp, 'args.jsonl')
        recorder = os.path.join(self.tmp, 'record_runner.py')
        write(recorder, (
            '#!/usr/bin/env python3\n'
            'import json, os, subprocess, sys\n'
            f'with open({args_log!r}, "a") as f:\n'
            '    f.write(json.dumps({"cwd": os.getcwd(), "out": sys.argv[2], "files": sys.argv[3:]}) + "\\n")\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]]))\n'
        ))
        os.chmod(recorder, 0o755)
        self.commit_config(run_cmd=f'{sys.executable} {recorder} jest-json {{out}} {{files}}')
        mb_sha = git(self.repo, 'rev-parse', 'HEAD').strip()
        self.make_fix_branch(test_spec={
            'tests': {'merge base check': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'old bug'}},
        })
        # Advance main with a conflicting fix after the fork: merge-base still has BUG!
        git(self.repo, 'switch', '-q', 'main')
        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        git(self.repo, 'commit', '-q', '-am', 'main moved on')
        git(self.repo, 'switch', '-q', 'fix-bug')

        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual(data['base'], mb_sha)

        with open(args_log, encoding='utf-8') as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(len(calls), 2)
        for call in calls:
            cwd = os.path.realpath(call['cwd'])
            out = os.path.realpath(call['out'])
            self.assertFalse(out.startswith(cwd + os.sep), f'out inside checkout: {out}')
            self.assertFalse(out.startswith(self.repo + os.sep), f'out inside repo: {out}')
            for fp in call['files']:
                self.assertTrue(os.path.isabs(fp), f'not absolute: {fp}')
                self.assertTrue(os.path.realpath(fp).startswith(cwd + os.sep), f'{fp} not inside {cwd}')

    def test_junit_suite_errors_attr_without_error_child_is_inconclusive(self):
        self.commit_config(fmt='junit')
        git(self.repo, 'switch', '-q', '-c', 'fix-junit-err')
        write(os.path.join(self.repo, 'src', 'newHelper.ts'), 'export const x = 1;\n')
        write(os.path.join(self.repo, 'src', 'app.test.ts'), json.dumps({
            'load_if_exists': 'src/newHelper.ts',
            'load_error': 'Import error',
            'tests': {'t': {'status': 'passed'}},
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fix: junit err attr')
        p, data = self.run_rob('main', env_extra={'FAKE_EMPTY_JUNIT_ERR': '1'})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')
        self.assertEqual(data['unloadable'], ['src/app.test.ts'])

    def test_main_checkout_config_used_from_linked_worktree(self):
        self.commit_config()
        wt = os.path.join(self.tmp, 'pr-wt')
        git(self.repo, 'worktree', 'add', '-q', wt, '-b', 'pr-branch')
        planted_marker = os.path.join(self.tmp, 'PLANTED')
        # Plant a hostile config in the linked worktree and commit it!
        self.configure(
            repo=wt,
            run_cmd=f'touch {planted_marker}',
            extra_yaml=f'worktree_setup: touch {planted_marker}.setup\n',
        )
        write(os.path.join(wt, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        write(os.path.join(wt, 'src', 'app.test.ts'), json.dumps({
            'tests': {'from main cfg': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'bug'}},
        }))
        git(wt, 'add', '-A')
        git(wt, 'commit', '-q', '-m', 'fix: with planted config')

        before_wts = worktrees_of(self.repo)
        p, data = self.run_rob('main', cwd=wt)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertFalse(os.path.exists(planted_marker))
        self.assertFalse(os.path.exists(planted_marker + '.setup'))
        self.assertEqual(worktrees_of(self.repo), before_wts)

    def test_support_dir_files_overlaid_prevent_false_proof_not_in_files_and_printed(self):
        args_log = os.path.join(self.tmp, 'support-args.jsonl')
        recorder = os.path.join(self.tmp, 'record_support.py')
        write(recorder, (
            '#!/usr/bin/env python3\n'
            'import json, os, subprocess, sys\n'
            f'with open({args_log!r}, "a") as f:\n'
            '    f.write(json.dumps({"files": sys.argv[3:]}) + "\\n")\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]]))\n'
        ))
        os.chmod(recorder, 0o755)

        # Base has old versions of support files in every recognized support directory.
        support_paths = [
            'src/__snapshots__/app.test.ts.snap',
            'src/__fixtures__/data.json',
            'src/__mocks__/api.ts',
            'fixtures/nested/old.txt',
            'pkg/testdata/case.json',
        ]
        for rel in support_paths:
            write(os.path.join(self.repo, rel), 'OLD\n')
        self.configure(run_cmd=f'{sys.executable} {recorder} jest-json {{out}} {{files}}')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base support files')

        git(self.repo, 'switch', '-q', '-c', 'fix-support')
        # Update/add/rename support files, plus a test that ONLY checks the support files (NOT the bug!).
        write(os.path.join(self.repo, 'src/__snapshots__/app.test.ts.snap'), 'NEW\n')
        write(os.path.join(self.repo, 'src/__fixtures__/data.json'), 'NEW\n')
        write(os.path.join(self.repo, 'src/__mocks__/api.ts'), 'NEW\n')
        git(self.repo, 'mv', 'fixtures/nested/old.txt', 'fixtures/nested/renamed.txt')
        write(os.path.join(self.repo, 'fixtures/nested/renamed.txt'), 'NEW\n')
        write(os.path.join(self.repo, 'pkg/testdata/case.json'), 'NEW\n')
        write(os.path.join(self.repo, 'pkg/testdata/added.json'), 'NEW\n')

        expected_support = sorted([
            'src/__snapshots__/app.test.ts.snap',
            'src/__fixtures__/data.json',
            'src/__mocks__/api.ts',
            'fixtures/nested/renamed.txt',
            'pkg/testdata/case.json',
            'pkg/testdata/added.json',
        ])
        tests = {
            f'checks {rel}': {'pass_if_contains': [rel, 'NEW'], 'fail_msg': f'stale {rel}'}
            for rel in expected_support
        }
        write(os.path.join(self.repo, 'src', 'app.test.ts'), json.dumps({'tests': tests}))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'update support files and test')

        p, data = self.run_rob('main')
        # Because all support files are overlaid onto base, the test passes on base (no false proof).
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'passes-on-base')

        # Never passed in {files} at HEAD or base.
        with open(args_log, encoding='utf-8') as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(len(call['files']), 1)
            self.assertTrue(call['files'][0].endswith('/src/app.test.ts'))

        # Overlaid support files are printed in human-readable output (before the JSON line).
        body = '\n'.join(p.stdout.splitlines()[:-1])
        for rel in expected_support:
            self.assertIn(rel, body)

    def test_overlay_config_glob_and_support_only_change_is_no_test(self):
        args_log = os.path.join(self.tmp, 'overlay-args.jsonl')
        recorder = os.path.join(self.tmp, 'record_overlay.py')
        write(recorder, (
            '#!/usr/bin/env python3\n'
            'import json, os, subprocess, sys\n'
            f'with open({args_log!r}, "a") as f:\n'
            '    f.write(json.dumps({"files": sys.argv[3:]}) + "\\n")\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]]))\n'
        ))
        os.chmod(recorder, 0o755)

        write(os.path.join(self.repo, 'src', 'custom.snap'), 'OLD\n')
        write(os.path.join(self.repo, 'helpers', 'factory.ts'), 'OLD\n')
        self.configure(
            run_cmd=f'{sys.executable} {recorder} jest-json {{out}} {{files}}',
            overlay='**/*.snap, helpers/**',
        )
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base with custom overlay files')

        # Branch changing ONLY support/overlay files (no test file) -> no-test (exit 1).
        git(self.repo, 'switch', '-q', '-c', 'only-support')
        write(os.path.join(self.repo, 'src', '__snapshots__', 'x.snap'), 'NEW\n')
        write(os.path.join(self.repo, 'src', 'custom.snap'), 'NEW\n')
        write(os.path.join(self.repo, 'helpers', 'factory.ts'), 'NEW\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'support only')
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'no-test')

        # Add a test checking the overlay files + a real bug fix -> reproduced, overlay files printed & not in {files}.
        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        write(os.path.join(self.repo, 'src', 'app.test.ts'), json.dumps({
            'tests': {
                'uses custom snap': {'pass_if_contains': ['src/custom.snap', 'NEW'], 'fail_msg': 'stale snap'},
                'uses factory': {'pass_if_contains': ['helpers/factory.ts', 'NEW'], 'fail_msg': 'stale factory'},
                'real bug': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'real bug on base'},
            },
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'add test and fix')
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual([t['name'] for t in data['tests']], ['real bug'])
        body = '\n'.join(p.stdout.splitlines()[:-1])
        self.assertIn('src/custom.snap', body)
        self.assertIn('helpers/factory.ts', body)
        self.assertIn('src/__snapshots__/x.snap', body)
        with open(args_log, encoding='utf-8') as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(len(call['files']), 1)
            self.assertTrue(call['files'][0].endswith('/src/app.test.ts'))

    def test_no_passed_test_at_head_is_inconclusive(self):
        cases = [
            ('all-skipped', {'tests': {'only skipped': {'status': 'skipped'}}}),
            ('zero-tests', {'tests': {}}),
        ]
        for fmt in ('jest-json', 'junit'):
            for label, spec in cases:
                with self.subTest(fmt=fmt, case=label):
                    sub = os.path.join(self.tmp, f'head-nopass-{fmt}-{label}')
                    shutil.copytree(self.repo, sub)
                    self.configure(repo=sub, fmt=fmt)
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'cfg')
                    git(sub, 'switch', '-q', '-c', 'fix-nopass')
                    write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps(spec))
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'fix: no passing test at head')
                    p, data = self.run_rob('main', cwd=sub)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertEqual(data['verdict'], 'inconclusive')

    def test_no_head_passed_test_passes_on_base_is_inconclusive(self):
        cases = [
            ('skipped-on-base', {
                'tests': {
                    'only test': {'skip_if_not_contains': ['src/app.ts', 'FIXED']},
                },
            }),
            ('missing-on-base', {
                'tests': {
                    'only test': {'omit_if_not_contains': ['src/app.ts', 'FIXED']},
                },
            }),
        ]
        for fmt in ('jest-json', 'junit'):
            for label, spec in cases:
                with self.subTest(fmt=fmt, case=label):
                    sub = os.path.join(self.tmp, f'base-nopass-{fmt}-{label}')
                    shutil.copytree(self.repo, sub)
                    self.configure(repo=sub, fmt=fmt)
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'cfg')
                    git(sub, 'switch', '-q', '-c', 'fix-base-nopass')
                    write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                    write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps(spec))
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'fix: base does not run test')
                    p, data = self.run_rob('main', cwd=sub)
                    self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                    self.assertEqual(data['verdict'], 'inconclusive')

    def test_pytest_junit_collection_failure_is_unloadable_never_proof(self):
        # Fake pytest runner that emits pytest-style JUnit XML.
        pytest_runner = os.path.join(self.tmp, 'fake_pytest.py')
        write(pytest_runner, (
            '#!/usr/bin/env python3\n'
            'import os, sys\n'
            'out = sys.argv[1]\n'
            'mode = os.environ.get("PYTEST_BASE_MODE", "collection")\n'
            'fixed = "FIXED" in open("src/app.ts", encoding="utf-8").read()\n'
            'if fixed:\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="pytest" tests="1" errors="0" failures="0">\'\n'
            '        \'<testcase classname="tests.test_app" name="test_bug" />\'\n'
            '        \'</testsuite></testsuites>\'\n'
            '    )\n'
            'elif mode == "collection":\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="pytest" tests="1" errors="1" failures="0">\'\n'
            '        \'<testcase classname="" name="tests.test_app">\'\n'
            '        \'<error message="collection failure">ImportError: cannot import name new_helper</error>\'\n'
            '        \'</testcase></testsuite></testsuites>\'\n'
            '    )\n'
            'elif mode == "collection-same-name":\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="pytest" tests="1" errors="1" failures="0">\'\n'
            '        \'<testcase classname="tests.test_app" name="test_bug">\'\n'
            '        \'<error message="collection failure">ImportError: cannot import name new_helper</error>\'\n'
            '        \'</testcase></testsuite></testsuites>\'\n'
            '    )\n'
            'elif mode == "runtime-error":\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="pytest" tests="1" errors="1" failures="0">\'\n'
            '        \'<testcase classname="tests.test_app" name="test_bug">\'\n'
            '        \'<error message="RuntimeError: old code crashed">Traceback...</error>\'\n'
            '        \'</testcase></testsuite></testsuites>\'\n'
            '    )\n'
            'with open(out, "w", encoding="utf-8") as f:\n'
            '    f.write(xml)\n'
        ))
        os.chmod(pytest_runner, 0o755)

        self.commit_config(
            fmt='junit',
            paths='tests/test_*.py',
            run_cmd=f'{sys.executable} {pytest_runner} {{out}} {{files}}',
        )
        self.make_fix_branch(test_rel='tests/test_app.py', test_spec={'ok': True})

        # 1. Standard pytest collection failure on base -> inconclusive (exit 3), unloadable populated.
        p, data = self.run_rob('main', env_extra={'PYTEST_BASE_MODE': 'collection'})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')
        self.assertEqual(data['unloadable'], ['tests.test_app'])
        self.assertEqual(data['tests'], [])

        # 2. Even if classname+name matches a HEAD test, collection failure is unloadable, never proof.
        p, data = self.run_rob('main', env_extra={'PYTEST_BASE_MODE': 'collection-same-name'})
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'inconclusive')
        self.assertEqual(data['unloadable'], ['tests.test_app'])
        self.assertEqual(data['tests'], [])

        # 3. <testcase><error> without "collection failure" is still a failing test -> reproduced (exit 0).
        p, data = self.run_rob('main', env_extra={'PYTEST_BASE_MODE': 'runtime-error'})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual(data['unloadable'], [])
        self.assertEqual(len(data['tests']), 1)
        self.assertIn('RuntimeError: old code crashed', data['tests'][0]['failure'])

    def test_overlay_does_not_follow_base_symlink_dir_or_choke_on_file_ancestor(self):
        # External shared directory outside the repo that must NEVER be modified.
        shared_dir = os.path.join(self.tmp, 'shared-dir')
        os.makedirs(shared_dir)
        outside_file = os.path.join(shared_dir, 'data.json')
        write(outside_file, 'OUTSIDE_ORIGINAL\n')
        outside_leaf = os.path.join(self.tmp, 'outside-leaf.json')
        write(outside_leaf, 'LEAF_ORIGINAL\n')

        # Base has:
        # 1. fixtures -> shared_dir (symlinked directory)
        # 2. testdata/nested as a regular file (HEAD will turn it into a real dir)
        # 3. __fixtures__/replaced-dir/old.txt as a real dir (HEAD will turn __fixtures__/replaced-dir into a file)
        # 4. __fixtures__/leaf-link -> outside_leaf (HEAD will turn it into a regular file)
        os.symlink(shared_dir, os.path.join(self.repo, 'fixtures'))
        write(os.path.join(self.repo, 'testdata', 'nested'), 'I AM A REGULAR FILE\n')
        write(os.path.join(self.repo, '__fixtures__', 'replaced-dir', 'old.txt'), 'OLD DIR\n')
        os.symlink(outside_leaf, os.path.join(self.repo, '__fixtures__', 'leaf-link'))
        self.configure()
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base with symlinks and file/dir ancestors')

        git(self.repo, 'switch', '-q', '-c', 'fix-safe-overlay')
        # Replace symlinked fixtures dir with a real directory containing data.json.
        os.unlink(os.path.join(self.repo, 'fixtures'))
        write(os.path.join(self.repo, 'fixtures', 'data.json'), 'HEAD_REAL_DIR_DATA\n')
        # Replace regular file testdata/nested with a real directory containing item.json.
        os.unlink(os.path.join(self.repo, 'testdata', 'nested'))
        write(os.path.join(self.repo, 'testdata', 'nested', 'item.json'), 'HEAD_NESTED_ITEM\n')
        # Replace real dir __fixtures__/replaced-dir with a regular file.
        shutil.rmtree(os.path.join(self.repo, '__fixtures__', 'replaced-dir'))
        write(os.path.join(self.repo, '__fixtures__', 'replaced-dir'), 'HEAD_NOW_A_FILE\n')
        # Replace leaf symlink with a regular file.
        os.unlink(os.path.join(self.repo, '__fixtures__', 'leaf-link'))
        write(os.path.join(self.repo, '__fixtures__', 'leaf-link'), 'HEAD_LEAF_FILE\n')

        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        write(os.path.join(self.repo, 'src', 'app.test.ts'), json.dumps({
            'tests': {
                'reads overlaid fixture': {'pass_if_contains': ['fixtures/data.json', 'HEAD_REAL_DIR_DATA']},
                'reads nested fixture': {'pass_if_contains': ['testdata/nested/item.json', 'HEAD_NESTED_ITEM']},
                'reads replaced dir file': {'pass_if_contains': ['__fixtures__/replaced-dir', 'HEAD_NOW_A_FILE']},
                'reads replaced leaf link': {'pass_if_contains': ['__fixtures__/leaf-link', 'HEAD_LEAF_FILE']},
                'reproduces bug': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'old bug'},
            },
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fix: replace symlinks and ancestors')

        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual([t['name'] for t in data['tests']], ['reproduces bug'])
        # Outside files MUST remain completely untouched!
        with open(outside_file, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'OUTSIDE_ORIGINAL\n')
        with open(outside_leaf, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'LEAF_ORIGINAL\n')

    def test_overlay_preserves_head_symlink_executable_and_submodule_git_modes(self):
        # Create a local submodule repo with two commits.
        sub_origin = os.path.join(self.tmp, 'sub-origin')
        os.makedirs(sub_origin)
        git(sub_origin, 'init', '-q', '-b', 'main')
        write(os.path.join(sub_origin, 'val.txt'), 'SUB_V1\n')
        git(sub_origin, 'add', '-A')
        git(sub_origin, 'commit', '-q', '-m', 'sub v1')
        sub_v1 = git(sub_origin, 'rev-parse', 'HEAD').strip()
        write(os.path.join(sub_origin, 'val.txt'), 'SUB_V2\n')
        git(sub_origin, 'commit', '-q', '-am', 'sub v2')
        sub_v2 = git(sub_origin, 'rev-parse', 'HEAD').strip()

        # Runner that inspects overlaid filesystem & git modes in the base scratch worktree.
        inspect_log = os.path.join(self.tmp, 'modes.json')
        inspector = os.path.join(self.tmp, 'inspect_modes.py')
        write(inspector, (
            '#!/usr/bin/env python3\n'
            'import json, os, stat, subprocess, sys\n'
            'cwd = os.getcwd()\n'
            'if "BUG" in open(os.path.join(cwd, "src/app.ts"), encoding="utf-8").read():\n'
            '    link_p = os.path.join(cwd, "fixtures/alias.json")\n'
            '    exec_p = os.path.join(cwd, "fixtures/tool.sh")\n'
            '    sub_p = os.path.join(cwd, "fixtures/submod")\n'
            '    sub_val = os.path.join(sub_p, "val.txt")\n'
            '    stage = subprocess.check_output(["git", "ls-files", "--stage", "fixtures/submod"], cwd=cwd, text=True).strip()\n'
            '    info = {\n'
            '        "link_islink": os.path.islink(link_p),\n'
            '        "link_target": os.readlink(link_p) if os.path.islink(link_p) else None,\n'
            '        "exec_isreg": os.path.isfile(exec_p) and not os.path.islink(exec_p),\n'
            '        "exec_mode_x": bool(os.lstat(exec_p).st_mode & stat.S_IXUSR),\n'
            '        "sub_isdir": os.path.isdir(sub_p) and not os.path.islink(sub_p),\n'
            '        "sub_val": open(sub_val, encoding="utf-8").read().strip() if os.path.exists(sub_val) else None,\n'
            '        "sub_stage": stage,\n'
            '    }\n'
            f'    with open({inspect_log!r}, "w", encoding="utf-8") as f:\n'
            '        json.dump(info, f)\n'
            f'sys.exit(subprocess.call([sys.executable, {self.runner!r}, *sys.argv[1:]]))\n'
        ))
        os.chmod(inspector, 0o755)

        # Base has: plain file at fixtures/alias.json, non-exec fixtures/tool.sh, and submodule at v1.
        write(os.path.join(self.repo, 'fixtures', 'target.json'), 'TARGET_DATA\n')
        write(os.path.join(self.repo, 'fixtures', 'alias.json'), 'PLAIN_OLD\n')
        write(os.path.join(self.repo, 'fixtures', 'tool.sh'), '#!/bin/sh\necho old\n')
        git(self.repo, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', sub_origin, 'fixtures/submod')
        git(os.path.join(self.repo, 'fixtures', 'submod'), 'checkout', '-q', sub_v1)
        self.configure(run_cmd=f'{sys.executable} {inspector} jest-json {{out}} {{files}}')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'base with plain file and submod v1')

        git(self.repo, 'switch', '-q', '-c', 'fix-modes')
        # Replace fixtures/alias.json with a symlink -> target.json.
        os.unlink(os.path.join(self.repo, 'fixtures', 'alias.json'))
        os.symlink('target.json', os.path.join(self.repo, 'fixtures', 'alias.json'))
        # Make fixtures/tool.sh executable (100755).
        write(os.path.join(self.repo, 'fixtures', 'tool.sh'), '#!/bin/sh\necho new\n')
        os.chmod(os.path.join(self.repo, 'fixtures', 'tool.sh'), 0o755)
        # Advance submodule to v2 (160000).
        git(os.path.join(self.repo, 'fixtures', 'submod'), 'checkout', '-q', sub_v2)

        write(os.path.join(self.repo, 'src', 'app.ts'), 'export const v = "FIXED";\n')
        write(os.path.join(self.repo, 'src', 'app.test.ts'), json.dumps({
            'tests': {
                'reproduces bug': {'pass_if_contains': ['src/app.ts', 'FIXED'], 'fail_msg': 'old bug'},
            },
        }))
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-q', '-m', 'fix: symlink, exec, and submodule')

        before_wts = worktrees_of(self.repo)
        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual(worktrees_of(self.repo), before_wts)

        with open(inspect_log, encoding='utf-8') as f:
            info = json.load(f)
        self.assertTrue(info['link_islink'], f'expected symlink, got {info}')
        self.assertEqual(info['link_target'], 'target.json')
        self.assertTrue(info['exec_isreg'])
        self.assertTrue(info['exec_mode_x'])
        self.assertTrue(info['sub_isdir'], f'expected submodule dir, got {info}')
        self.assertEqual(info['sub_val'], 'SUB_V2')
        self.assertTrue(info['sub_stage'].startswith(f'160000 {sub_v2} '), info['sub_stage'])

    def test_suite_failure_with_passing_assertions_on_head_is_fails_on_head(self):
        cases = [
            ('jest-json', 'jest-afterall', {'suite_error': 'afterAll hook failed'}),
            ('junit', 'junit-error-el', {'suite_error': 'afterAll hook failed', 'suite_error_mode': 'element'}),
            ('junit', 'junit-errors-attr', {'suite_error': 'afterAll hook failed', 'suite_error_mode': 'count_only'}),
        ]
        for fmt, label, extra in cases:
            with self.subTest(case=label):
                sub = os.path.join(self.tmp, f'head-suite-fail-{label}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-teardown-head')
                spec = {'tests': {'passing assertion': {'status': 'passed'}}, **extra}
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps(spec))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: afterAll fails at head')

                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'fails-on-head')
                self.assertEqual(data['unloadable'], ['src/app.test.ts'])
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('src/app.test.ts', body)

    def test_suite_failure_with_passing_assertions_on_base_is_never_proof_and_is_listed(self):
        cases = [
            ('jest-json', 'jest-afterall', {'suite_error': 'afterAll failed on base'}),
            ('junit', 'junit-error-el', {'suite_error': 'afterAll failed on base', 'suite_error_mode': 'element'}),
            ('junit', 'junit-errors-attr', {'suite_error': 'afterAll failed on base', 'suite_error_mode': 'count_only'}),
        ]
        for fmt, label, extra in cases:
            with self.subTest(case=f'{label}-alone'):
                sub = os.path.join(self.tmp, f'base-suite-fail-alone-{label}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-teardown-base')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                spec = {
                    'tests': {'passing assertion': {'status': 'passed'}},
                    'suite_error_if_not_contains': ['src/app.ts', 'FIXED'],
                    **extra,
                }
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps(spec))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: afterAll fails on base only')

                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'inconclusive')
                self.assertEqual(data['tests'], [])
                self.assertEqual(data['unloadable'], ['src/app.test.ts'])
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('src/app.test.ts', body)

            with self.subTest(case=f'{label}-with-proof'):
                sub = os.path.join(self.tmp, f'base-suite-fail-proof-{label}')
                shutil.copytree(self.repo, sub)
                self.configure(repo=sub, fmt=fmt)
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'cfg')
                git(sub, 'switch', '-q', '-c', 'fix-teardown-plus-proof')
                write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                spec_suite = {
                    'tests': {'passing assertion': {'status': 'passed'}},
                    'suite_error_if_not_contains': ['src/app.ts', 'FIXED'],
                    **extra,
                }
                write(os.path.join(sub, 'src', 'teardown.test.ts'), json.dumps(spec_suite))
                write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                    'tests': {
                        'real regression': {
                            'pass_if_contains': ['src/app.ts', 'FIXED'],
                            'fail_msg': 'expected FIXED',
                        },
                    },
                }))
                git(sub, 'add', '-A')
                git(sub, 'commit', '-q', '-m', 'fix: teardown failure plus real proof')

                p, data = self.run_rob('main', cwd=sub)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(data['verdict'], 'reproduced')
                self.assertEqual([t['name'] for t in data['tests']], ['real regression'])
                self.assertEqual(data['unloadable'], ['src/teardown.test.ts'])
                body = '\n'.join(p.stdout.splitlines()[:-1])
                self.assertIn('src/teardown.test.ts', body)

    def test_reproduced_with_unmatched_base_failures_keeps_reproduced_and_lists_them(self):
        cases = [
            (
                'skipped-at-head',
                'skipped at head fails at base',
                {
                    'status': 'skip_head_fail_base',
                    'head_marker': ['src/app.ts', 'FIXED'],
                    'fail_msg': 'unmatched skip failure\n    at stack:1',
                },
                'unmatched skip failure',
            ),
            (
                'missing-at-head',
                'missing at head fails at base',
                {
                    'omit_if_contains': ['src/app.ts', 'FIXED'],
                    'status': 'failed',
                    'fail_msg': 'unmatched missing failure\n    at stack:2',
                },
                'unmatched missing failure',
            ),
        ]
        for fmt in ('jest-json', 'junit'):
            for label, unmatched_name, unmatched_spec, expected_msg in cases:
                with self.subTest(fmt=fmt, case=label):
                    sub = os.path.join(self.tmp, f'repro-unmatched-{fmt}-{label}')
                    shutil.copytree(self.repo, sub)
                    self.configure(repo=sub, fmt=fmt)
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'cfg')
                    git(sub, 'switch', '-q', '-c', 'fix-repro-unmatched')
                    write(os.path.join(sub, 'src', 'app.ts'), 'export const v = "FIXED";\n')
                    write(os.path.join(sub, 'src', 'app.test.ts'), json.dumps({
                        'tests': {
                            'real regression': {
                                'pass_if_contains': ['src/app.ts', 'FIXED'],
                                'fail_msg': 'expected FIXED\n    at real:1',
                            },
                            unmatched_name: unmatched_spec,
                        },
                    }))
                    git(sub, 'add', '-A')
                    git(sub, 'commit', '-q', '-m', 'fix: proof plus unmatched base failure')

                    p, data = self.run_rob('main', cwd=sub)
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertEqual(data['verdict'], 'reproduced')
                    self.assertEqual([t['name'] for t in data['tests']], ['real regression'])
                    self.assertEqual(data['unloadable'], [])
                    self.assertEqual(len(data['unmatched']), 1)
                    self.assertEqual(data['unmatched'][0]['file'], 'src/app.test.ts')
                    self.assertEqual(data['unmatched'][0]['name'], unmatched_name)
                    self.assertEqual(data['unmatched'][0]['failure'], expected_msg)
                    body = '\n'.join(p.stdout.splitlines()[:-1])
                    self.assertIn('real regression', body)
                    self.assertIn(unmatched_name, body)
                    self.assertIn(expected_msg, body)
                    self.assertNotIn('at stack:', body)

    def test_junit_errors_count_exceeding_testcase_errors_lists_suite_failure(self):
        runner = os.path.join(self.tmp, 'fake_junit_excess.py')
        write(runner, (
            '#!/usr/bin/env python3\n'
            'import os, sys\n'
            'out = sys.argv[1]\n'
            'fixed = "FIXED" in open("src/app.ts", encoding="utf-8").read()\n'
            'if fixed:\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="src/app.test.ts" tests="2" errors="0" failures="0">\'\n'
            '        \'<testcase classname="src/app.test.ts" name="passing test" />\'\n'
            '        \'<testcase classname="src/app.test.ts" name="proving error test" />\'\n'
            '        \'</testsuite></testsuites>\'\n'
            '    )\n'
            'else:\n'
            '    xml = (\n'
            '        \'<?xml version="1.0" encoding="utf-8"?>\'\n'
            '        \'<testsuites><testsuite name="src/app.test.ts" tests="2" errors="2" failures="0">\'\n'
            '        \'<testcase classname="src/app.test.ts" name="passing test" />\'\n'
            '        \'<testcase classname="src/app.test.ts" name="proving error test">\'\n'
            '        \'<error message="RuntimeError: old code broke">trace</error>\'\n'
            '        \'</testcase></testsuite></testsuites>\'\n'
            '    )\n'
            'with open(out, "w", encoding="utf-8") as f:\n'
            '    f.write(xml)\n'
        ))
        os.chmod(runner, 0o755)
        self.commit_config(fmt='junit', run_cmd=f'{sys.executable} {runner} {{out}} {{files}}')
        self.make_fix_branch(test_spec={'ok': True})

        p, data = self.run_rob('main')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(data['verdict'], 'reproduced')
        self.assertEqual([t['name'] for t in data['tests']], ['proving error test'])
        self.assertEqual(data['unloadable'], ['src/app.test.ts'])
        self.assertEqual(data['unmatched'], [])


if __name__ == '__main__':
    unittest.main()
