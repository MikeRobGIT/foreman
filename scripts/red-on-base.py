#!/usr/bin/env python3
"""Prove a bug fix's regression test passes at HEAD and fails on the merge base with <base>.

Usage: red-on-base.py <base>

Reads `regression_test` ({run, format, paths, overlay, timeout}), `worktree_setup` and `worktree_env_files`
from the MAIN checkout's foreman config. Runs `run` at HEAD in this checkout, then in a detached
scratch worktree at merge-base(<base>, HEAD) with HEAD's changed test and support files overlaid.

Exit codes:
  0  reproduced (at least one test passes at HEAD and fails at base)
  1  no-test | fails-on-head | passes-on-base
  2  usage error, outside a git repo, bad <base>, or dirty tracked files
  3  inconclusive (not configured, setup failed, no readable result, timeout, base load/suite failure only, or unmatched base failure only)
130  interrupted (SIGINT)
143  terminated (SIGTERM)
"""
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cfg  # noqa: E402

ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
DEFAULT_TIMEOUT_MIN = 15.0
SUPPORT_DIRS = frozenset({'__snapshots__', '__fixtures__', '__mocks__', 'fixtures', 'testdata'})
GIT_ENV_VARS = (
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_COMMON_DIR',
    'GIT_NAMESPACE',
)


def clean_env(base_env=None):
    env = dict(os.environ if base_env is None else base_env)
    for k in GIT_ENV_VARS:
        env.pop(k, None)
    return env


def run_git(cwd, *args, timeout=10):
    try:
        p = subprocess.run(
            ['git', *args], cwd=cwd, env=clean_env(),
            capture_output=True, text=True, errors='surrogateescape', timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def git_toplevel(path):
    out = run_git(path, 'rev-parse', '--show-toplevel')
    return out.strip() if out else None


def git_main_checkout(path):
    for line in (run_git(path, 'worktree', 'list', '--porcelain') or '').splitlines():
        if line.startswith('worktree '):
            return line[len('worktree '):]
    return None


class _Terminated(BaseException):
    def __init__(self, signum):
        self.signum = signum


def glob_re(pattern):
    """Gitignore-style glob as a regex (same semantics as hooks.py)."""
    p = pattern.strip()
    anchored = '/' in p.rstrip('/')
    p = p.lstrip('/')
    if p.endswith('/'):
        p += '**'
    out, i = '', 0
    while i < len(p):
        if p.startswith('**/', i):
            out, i = out + '(?:.*/)?', i + 3
        elif p.startswith('**', i):
            out, i = out + '.*', i + 2
        elif p[i] == '*':
            out, i = out + '[^/]*', i + 1
        elif p[i] == '?':
            out, i = out + '[^/]', i + 1
        else:
            out, i = out + re.escape(p[i]), i + 1
    return re.compile(('' if anchored else '(?:.*/)?') + out + r'(?:/.*)?\Z')


def glob_match(path, pattern):
    return bool(glob_re(pattern).match(path))


def parse_string_list(raw, allow_comma=False):
    if raw is None:
        return [], None
    if isinstance(raw, str):
        items = raw.split(',') if allow_comma else [raw]
        return [p.strip() for p in items if p.strip()], None
    if isinstance(raw, list):
        if any(not isinstance(x, str) for x in raw):
            return None, 'expected string or list of strings'
        return [p.strip() for p in raw if p.strip()], None
    return None, f'expected string or list of strings, got {type(raw).__name__}'


def parse_paths(raw):
    items, err = parse_string_list(raw, allow_comma=True)
    return [] if err else items


def matches_paths(rel_path, patterns):
    matched = False
    for p in patterns:
        if p.startswith('!'):
            if glob_match(rel_path, p[1:]):
                matched = False
        elif glob_match(rel_path, p):
            matched = True
    return matched


def env_file_exempt(rel_path, env_files):
    norm = os.path.normpath(rel_path)
    for raw in env_files:
        p = raw.strip()
        if not p:
            continue
        if any(c in p for c in '*?'):
            if glob_match(rel_path, p):
                return True
        elif norm == os.path.normpath(p.lstrip('/')):
            return True
    return False


def dirty_tracked_files(top, env_files):
    p = subprocess.run(
        ['git', 'status', '--porcelain', '-z', '--untracked-files=no'],
        cwd=top, env=clean_env(), capture_output=True,
    )
    if p.returncode != 0:
        return None
    tokens = p.stdout.decode('utf-8', 'surrogateescape').split('\0')
    dirty, i = [], 0
    while i < len(tokens):
        entry = tokens[i]
        if not entry:
            i += 1
            continue
        xy, path = entry[:2], entry[3:]
        if not env_file_exempt(path, env_files):
            dirty.append(path)
        i += 1
        if (xy[0] in ('R', 'C') or xy[1] in ('R', 'C')) and i < len(tokens):
            old = tokens[i]
            if old and not env_file_exempt(old, env_files):
                dirty.append(old)
            i += 1
    return dirty


def is_support_dir_path(rel_path):
    parts = rel_path.replace('\\', '/').split('/')[:-1]
    return any(part in SUPPORT_DIRS for part in parts)


def diff_changes(top, mb, head):
    p = subprocess.run(
        ['git', 'diff', '--name-status', '-z', '--diff-filter=AMRTD', '-M', mb, head],
        cwd=top, env=clean_env(), capture_output=True,
    )
    if p.returncode != 0:
        return None
    tokens = p.stdout.decode('utf-8', 'surrogateescape').split('\0')
    amrt, removed, i = [], [], 0
    while i < len(tokens):
        status = tokens[i]
        if not status:
            i += 1
            continue
        i += 1
        if status.startswith('R'):
            if i + 1 >= len(tokens):
                break
            removed.append(tokens[i])
            amrt.append(tokens[i + 1])
            i += 2
        elif status.startswith('C'):
            if i + 1 >= len(tokens):
                break
            amrt.append(tokens[i + 1])
            i += 2
        elif status.startswith('D'):
            if i >= len(tokens):
                break
            removed.append(tokens[i])
            i += 1
        else:
            if i >= len(tokens):
                break
            amrt.append(tokens[i])
            i += 1
    return sorted(set(amrt)), sorted(set(removed))


def sub_command(template, single_vals, list_vals=None):
    """Substitute `{key}` placeholders in a single pass with shell-safe quoting."""
    list_vals = list_vals or {}
    out, i, q = [], 0, None
    n = len(template)
    while i < n:
        c = template[i]
        if q is None and c in '"\'':
            # Absorb matching quotes wrapping a whole placeholder, e.g. "{out}" or '{worktree}'.
            end = template.find('}', i + 2)
            if template[i + 1:i + 2] == '{' and end != -1 and template[end + 1:end + 2] == c:
                key = template[i + 2:end]
                if key in single_vals:
                    out.append(shlex.quote(single_vals[key]))
                    i = end + 2
                    continue
                if key in list_vals:
                    out.append(' '.join(shlex.quote(x) for x in list_vals[key]))
                    i = end + 2
                    continue
            q = c
            out.append(c)
            i += 1
        elif q is not None and c == q:
            q = None
            out.append(c)
            i += 1
        elif q == '"' and c == '\\' and i + 1 < n:
            out.append(template[i:i + 2])
            i += 2
        elif c == '{':
            end = template.find('}', i + 1)
            key = template[i + 1:end] if end != -1 else ''
            if end != -1 and key in single_vals:
                val = single_vals[key]
                if q == '"':
                    out.append(re.sub(r'([\\"$`])', r'\\\1', val))
                elif q == "'":
                    out.append(val.replace("'", "'\\''"))
                else:
                    out.append(shlex.quote(val))
                i = end + 1
                continue
            if end != -1 and key in list_vals and q is None:
                out.append(' '.join(shlex.quote(x) for x in list_vals[key]))
                i = end + 1
                continue
            out.append(c)
            i += 1
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def first_line(text):
    if not text:
        return ''
    clean = ANSI_RE.sub('', str(text))
    for line in clean.splitlines():
        s = line.strip()
        if s:
            return s
    return ''


def to_rel(raw_path, checkout_root):
    if not raw_path:
        return ''
    p = raw_path.strip().replace('\\', '/')
    root_real = os.path.realpath(checkout_root)
    if os.path.isabs(p):
        real = os.path.realpath(p)
        if real == root_real or real.startswith(root_real + os.sep):
            return os.path.relpath(real, root_real).replace(os.sep, '/')
        for prefix in (checkout_root.rstrip('/'), root_real.rstrip('/')):
            if p.startswith(prefix + '/'):
                return p[len(prefix) + 1:]
        return p
    while p.startswith('./'):
        p = p[2:]
    return p


def record_test(tests, key, status, failure=''):
    prev = tests.get(key)
    if prev is None:
        tests[key] = {'status': status, 'failure': failure}
        return
    ps = prev['status']
    if status == 'failed':
        if ps != 'failed' or (not prev['failure'] and failure):
            tests[key] = {'status': 'failed', 'failure': failure}
    elif ps == 'failed':
        return
    elif ps != status:
        tests[key] = {'status': 'mixed', 'failure': ''}


def parse_jest_json(path, checkout_root):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('testResults'), list):
        return None
    tests, unloadable = {}, set()
    for suite in data['testResults']:
        if not isinstance(suite, dict):
            return None
        rel = to_rel(suite.get('name') or '', checkout_root)
        assertions = suite.get('assertionResults')
        if assertions is None:
            assertions = []
        if not isinstance(assertions, list):
            return None
        suite_has_failed = False
        for a in assertions:
            if not isinstance(a, dict):
                continue
            full_name = (a.get('fullName') or '').strip()
            if not full_name:
                parts = [str(x).strip() for x in (a.get('ancestorTitles') or []) if str(x).strip()]
                title = (a.get('title') or '').strip()
                if title:
                    parts.append(title)
                full_name = ' '.join(parts)
            st = a.get('status')
            if st == 'passed':
                mapped = 'passed'
            elif st == 'failed':
                mapped = 'failed'
                suite_has_failed = True
            else:
                mapped = 'skipped'
            fail_msg = ''
            if mapped == 'failed':
                for m in (a.get('failureMessages') or []):
                    fl = first_line(m)
                    if fl:
                        fail_msg = fl
                        break
            record_test(tests, (rel, full_name), mapped, fail_msg)
        if suite.get('status') == 'failed' and not suite_has_failed:
            unloadable.add(rel)
    return {'tests': tests, 'unloadable': sorted(unloadable)}


def parse_junit(path, checkout_root):
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError):
        return None
    root = tree.getroot()
    strip_tag = lambda t: t.rsplit('}', 1)[-1]
    root_tag = strip_tag(root.tag)
    if root_tag not in ('testsuites', 'testsuite'):
        return None
    tests, unloadable = {}, set()

    def walk_suite(ts, parent_file=''):
        suite_raw = ts.get('file') or ts.get('name') or parent_file
        suite_rel = to_rel(suite_raw, checkout_root) if suite_raw else parent_file
        child_suites = [c for c in ts if strip_tag(c.tag) == 'testsuite']
        child_cases = [c for c in ts if strip_tag(c.tag) == 'testcase']
        direct_errors = [c for c in ts if strip_tag(c.tag) == 'error']
        try:
            err_count = int(ts.get('errors') or 0)
        except ValueError:
            err_count = 0
        child_accounted = 0
        for cs in child_suites:
            child_accounted += walk_suite(cs, suite_rel)
        tc_errors = 0
        for tc in child_cases:
            err_els = [c for c in tc if strip_tag(c.tag) == 'error']
            tc_errors += len(err_els)
            if any('collection failure' in (e.get('message') or '').lower() for e in err_els):
                unload_raw = tc.get('file') or ts.get('file') or tc.get('classname') or tc.get('name') or suite_rel
                unloadable.add(to_rel(unload_raw, checkout_root))
                continue
            raw_file = tc.get('file') or ts.get('file') or ts.get('name') or tc.get('classname') or suite_rel
            rel = to_rel(raw_file, checkout_root)
            tc_name = (tc.get('name') or '').strip()
            tc_cls = (tc.get('classname') or '').strip()
            if tc_cls and to_rel(tc_cls, checkout_root) != rel and not tc_name.startswith(tc_cls):
                full_name = f'{tc_cls} {tc_name}'.strip()
            else:
                full_name = tc_name
            fail_el = next((c for c in tc if strip_tag(c.tag) in ('failure', 'error')), None)
            skip_el = next((c for c in tc if strip_tag(c.tag) == 'skipped'), None)
            if fail_el is not None:
                msg = first_line(fail_el.get('message')) or first_line(fail_el.text)
                record_test(tests, (rel, full_name), 'failed', msg)
            elif skip_el is not None or (tc.get('status') or '').lower() == 'skipped':
                record_test(tests, (rel, full_name), 'skipped')
            else:
                record_test(tests, (rel, full_name), 'passed')
        accounted_errors = child_accounted + tc_errors
        if direct_errors or err_count > accounted_errors:
            unloadable.add(suite_rel)
        return max(err_count, accounted_errors + len(direct_errors))

    if root_tag == 'testsuite':
        walk_suite(root)
    else:
        total_child = 0
        for child in root:
            if strip_tag(child.tag) == 'testsuite':
                total_child += walk_suite(child)
        root_direct_errors = [c for c in root if strip_tag(c.tag) == 'error']
        try:
            root_err_count = int(root.get('errors') or 0)
        except ValueError:
            root_err_count = 0
        if root_direct_errors or root_err_count > total_child:
            root_raw = root.get('file') or root.get('name') or 'testsuites'
            unloadable.add(to_rel(root_raw, checkout_root))
    return {'tests': tests, 'unloadable': sorted(unloadable)}


def parse_results(fmt, path, checkout_root):
    if fmt == 'jest-json':
        return parse_jest_json(path, checkout_root)
    if fmt == 'junit':
        return parse_junit(path, checkout_root)
    return None


def kill_group(proc):
    pid = proc.pid
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _make_tree_writable(root):
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        try:
            st = os.lstat(dirpath)
            if stat.S_ISDIR(st.st_mode):
                os.chmod(dirpath, st.st_mode | 0o700)
        except OSError:
            pass
        for d in dirnames:
            p = os.path.join(dirpath, d)
            try:
                st = os.lstat(p)
                if stat.S_ISDIR(st.st_mode):
                    os.chmod(p, st.st_mode | 0o700)
            except OSError:
                pass


def _rmtree_force(path):
    def onerror(func, p, _exc_info):
        for target in (os.path.dirname(p), p):
            try:
                os.chmod(target, 0o700)
            except OSError:
                pass
        try:
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=onerror)


class Context:
    def __init__(self, top):
        self.top = top
        self.tmpdir = None
        self.scratch_wt = None
        self.active_proc = None
        self._cleaned = False

    def run_cmd(self, argv, cwd, timeout_s):
        proc = subprocess.Popen(
            argv, cwd=cwd, env=clean_env(), start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.active_proc = proc
        try:
            out, err = proc.communicate(timeout=timeout_s)
            return proc.returncode, out, err, False
        except subprocess.TimeoutExpired:
            kill_group(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = b'', b''
            return -1, out, err, True
        except BaseException:
            kill_group(proc)
            raise
        finally:
            self.active_proc = None

    def cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True
        if self.active_proc is not None:
            kill_group(self.active_proc)
            self.active_proc = None
        if self.scratch_wt:
            p = subprocess.run(
                ['git', 'worktree', 'remove', '--force', '--force', self.scratch_wt],
                cwd=self.top, env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if p.returncode != 0 and os.path.exists(self.scratch_wt):
                _make_tree_writable(self.scratch_wt)
                subprocess.run(
                    ['git', 'worktree', 'remove', '--force', '--force', self.scratch_wt],
                    cwd=self.top, env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            if os.path.exists(self.scratch_wt):
                _rmtree_force(self.scratch_wt)
            self.scratch_wt = None
        if self.tmpdir and os.path.exists(self.tmpdir):
            _rmtree_force(self.tmpdir)
            self.tmpdir = None


def emit(verdict, mb, head, tests, unloadable, header_lines, exit_code, unmatched=None):
    for line in header_lines:
        print(line)
    print(json.dumps({
        'verdict': verdict,
        'base': mb,
        'head': head,
        'tests': tests,
        'unloadable': unloadable,
        'unmatched': list(unmatched or []),
    }))
    return exit_code


def _remove_path(path):
    """Remove path without following symlinks (unlinks symlinks/files, rmtrees real dirs)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _prepare_parent_dirs(scratch_wt, parts):
    """Walk ancestors below scratch_wt, replacing symlinks or non-dirs with real dirs."""
    cur = scratch_wt
    for comp in parts[:-1]:
        cur = os.path.join(cur, comp)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            os.mkdir(cur)
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        os.unlink(cur)
        os.mkdir(cur)
    return os.path.join(cur, parts[-1])


def _head_tree_entry(top, rel):
    p = subprocess.run(
        ['git', 'ls-tree', '-z', 'HEAD', '--', rel],
        cwd=top, env=clean_env(), capture_output=True,
    )
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f'failed to inspect HEAD:{rel}')
    entry = p.stdout.split(b'\0')[0]
    meta, sep, _ = entry.partition(b'\t')
    if not sep:
        raise RuntimeError(f'unexpected ls-tree output for HEAD:{rel}')
    fields = meta.decode('ascii').split(' ')
    if len(fields) != 3:
        raise RuntimeError(f'unexpected ls-tree metadata for HEAD:{rel}')
    return fields[0], fields[1], fields[2]


def _overlay_submodule(top, scratch_wt, rel, dst, oid, parts):
    src_sub = os.path.join(top, rel)
    env = clean_env()
    has_local_commit = (
        os.path.isdir(src_sub)
        and not os.path.islink(src_sub)
        and os.path.exists(os.path.join(src_sub, '.git'))
        and subprocess.run(
            ['git', 'cat-file', '-e', f'{oid}^{{commit}}'],
            cwd=src_sub, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0
    )
    if has_local_commit:
        p = subprocess.run(
            ['git', 'clone', '-q', '--local', '--no-checkout', src_sub, dst],
            env=env, capture_output=True,
        )
        if p.returncode != 0:
            raise RuntimeError(f'failed to clone submodule {rel}')
        p = subprocess.run(
            ['git', 'checkout', '-q', '--detach', oid],
            cwd=dst, env=env, capture_output=True,
        )
        if p.returncode != 0:
            raise RuntimeError(f'failed to checkout submodule {rel} at {oid}')
    else:
        os.mkdir(dst)

    index_conflicts = ['/'.join(parts[:i]) for i in range(1, len(parts))] + [rel]
    subprocess.run(
        ['git', 'rm', '-rf', '--cached', '--ignore-unmatch', '--', *index_conflicts],
        cwd=scratch_wt, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    p = subprocess.run(
        ['git', 'update-index', '--add', '--cacheinfo', f'160000,{oid},{rel}'],
        cwd=scratch_wt, env=env, capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f'failed to record gitlink {rel}')


def remove_support_files(scratch_wt, rel_paths):
    for rel in rel_paths:
        parts = rel.split('/')
        if not parts or any(c in ('', '.', '..') for c in parts):
            raise RuntimeError(f'unsafe relative path: {rel!r}')
        cur = scratch_wt
        ancestors = []
        aborted = False
        for comp in parts[:-1]:
            cur = os.path.join(cur, comp)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                aborted = True
                break
            if not stat.S_ISDIR(st.st_mode):
                aborted = True
                break
            ancestors.append(cur)
        if aborted:
            continue
        _remove_path(os.path.join(cur, parts[-1]))
        for d in reversed(ancestors):
            try:
                os.rmdir(d)
            except OSError:
                break


def overlay_files(top, scratch_wt, rel_paths):
    for rel in rel_paths:
        parts = rel.split('/')
        if not parts or any(c in ('', '.', '..') for c in parts):
            raise RuntimeError(f'unsafe relative path: {rel!r}')
        mode, obj_type, oid = _head_tree_entry(top, rel)
        dst = _prepare_parent_dirs(scratch_wt, parts)
        _remove_path(dst)
        if mode == '160000' or obj_type == 'commit':
            _overlay_submodule(top, scratch_wt, rel, dst, oid, parts)
            continue
        if mode == '120000':
            p = subprocess.run(['git', 'cat-file', 'blob', oid], cwd=top, env=clean_env(), capture_output=True)
            if p.returncode != 0:
                raise RuntimeError(f'failed to read HEAD:{rel}')
            os.symlink(p.stdout, os.fsencode(dst))
        else:
            p = subprocess.run(
                ['git', 'cat-file', '--filters', f'HEAD:{rel}'],
                cwd=top, env=clean_env(), capture_output=True,
            )
            if p.returncode != 0:
                err = first_line(p.stderr.decode('utf-8', 'replace'))
                raise RuntimeError(f'failed to filter HEAD:{rel}' + (f': {err}' if err else ''))
            file_mode = 0o755 if mode == '100755' else 0o644
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, file_mode)
            try:
                f = os.fdopen(fd, 'wb')
            except BaseException:
                os.close(fd)
                raise
            with f:
                f.write(p.stdout)
            if mode == '100755':
                os.chmod(dst, os.stat(dst).st_mode | 0o111)


def run_check(base_ref):
    top = git_toplevel(os.getcwd())
    if not top:
        print('red-on-base: not in a git repository', file=sys.stderr)
        return 2
    top = os.path.realpath(top)
    main = os.path.realpath(git_main_checkout(top) or top)
    try:
        config = cfg.load(main)
    except (OSError, ValueError) as e:
        head_s = (run_git(top, 'rev-parse', 'HEAD') or '').strip()
        mb_s = (run_git(top, 'merge-base', base_ref, 'HEAD') or '').strip()
        reason = first_line(str(e)) or type(e).__name__
        return emit('inconclusive', mb_s, head_s, [], [],
                    [f'INCONCLUSIVE: failed to load foreman config: {reason}'], 3)
    if not isinstance(config, dict):
        head_s = (run_git(top, 'rev-parse', 'HEAD') or '').strip()
        mb_s = (run_git(top, 'merge-base', base_ref, 'HEAD') or '').strip()
        return emit('inconclusive', mb_s, head_s, [], [],
                    ['INCONCLUSIVE: invalid foreman config'], 3)

    env_files, env_files_err = parse_string_list(config.get('worktree_env_files'), allow_comma=False)
    if env_files_err:
        head_s = (run_git(top, 'rev-parse', 'HEAD') or '').strip()
        mb_s = (run_git(top, 'merge-base', base_ref, 'HEAD') or '').strip()
        return emit('inconclusive', mb_s, head_s, [], [],
                    [f'INCONCLUSIVE: invalid worktree_env_files config ({env_files_err})'], 3)
    dirty = dirty_tracked_files(top, env_files)
    if dirty is None:
        print('red-on-base: failed to inspect git status', file=sys.stderr)
        return 2
    if dirty:
        print('red-on-base: uncommitted changes to tracked files: ' + ', '.join(dirty[:10]), file=sys.stderr)
        return 2

    head = (run_git(top, 'rev-parse', 'HEAD') or '').strip()
    mb = (run_git(top, 'merge-base', base_ref, 'HEAD') or '').strip()
    if not head or not mb:
        print(f'red-on-base: cannot resolve merge-base of {base_ref!r} and HEAD', file=sys.stderr)
        return 2

    rt = config.get('regression_test')
    if not isinstance(rt, dict):
        return emit('inconclusive', mb, head, [], [],
                    ['INCONCLUSIVE: regression_test is not configured'], 3)
    raw_run = rt.get('run')
    if raw_run is not None and not isinstance(raw_run, str):
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid regression_test.run (expected string, got {type(raw_run).__name__})'], 3)
    raw_fmt = rt.get('format')
    if raw_fmt is not None and not isinstance(raw_fmt, str):
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid regression_test.format (expected string, got {type(raw_fmt).__name__})'], 3)
    run_tpl = (raw_run or '').strip()
    fmt = (raw_fmt or '').strip()
    patterns, paths_err = parse_string_list(rt.get('paths'), allow_comma=True)
    if paths_err:
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid regression_test.paths ({paths_err})'], 3)
    overlay_patterns, overlay_err = parse_string_list(rt.get('overlay'), allow_comma=True)
    if overlay_err:
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid regression_test.overlay ({overlay_err})'], 3)
    if not run_tpl or fmt not in ('jest-json', 'junit') or not patterns:
        return emit('inconclusive', mb, head, [], [],
                    ['INCONCLUSIVE: regression_test config is incomplete (needs run, format jest-json|junit, paths)'], 3)
    raw_timeout = rt.get('timeout')
    if raw_timeout in (None, ''):
        raw_timeout = DEFAULT_TIMEOUT_MIN
    try:
        if isinstance(raw_timeout, bool):
            raise TypeError('bool')
        timeout_min = float(raw_timeout)
        if not math.isfinite(timeout_min) or timeout_min <= 0:
            raise ValueError('non-positive or non-finite')
    except (TypeError, ValueError):
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid regression_test.timeout: {raw_timeout!r}'], 3)
    timeout_s = timeout_min * 60.0
    raw_wt_setup = config.get('worktree_setup')
    if raw_wt_setup is not None and not isinstance(raw_wt_setup, str):
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: invalid worktree_setup (expected string, got {type(raw_wt_setup).__name__})'], 3)
    wt_setup = (raw_wt_setup or '').strip()

    changes = diff_changes(top, mb, head)
    if changes is None:
        print('red-on-base: failed to compute changed files', file=sys.stderr)
        return 2
    changed, removed = changes
    amrt_set = set(changed)
    test_files = [p for p in changed if matches_paths(p, patterns)]
    if not test_files:
        return emit('no-test', mb, head, [], [],
                    [f'NO-TEST: no changed test file in {mb[:12]}..{head[:12]}'], 1)
    test_set = set(test_files)
    support_files = [
        p for p in changed
        if p not in test_set and (is_support_dir_path(p) or matches_paths(p, overlay_patterns))
    ]
    removed_support_files = [
        p for p in removed
        if p not in amrt_set and not matches_paths(p, patterns)
        and (is_support_dir_path(p) or matches_paths(p, overlay_patterns))
    ]

    ctx = Context(top)

    def on_signal(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise _Terminated(signum)

    old_term = signal.signal(signal.SIGTERM, on_signal)
    old_int = signal.signal(signal.SIGINT, on_signal)
    try:
        ctx.tmpdir = os.path.realpath(tempfile.mkdtemp(prefix='foreman-red-on-base-'))
        ext = 'json' if fmt == 'jest-json' else 'xml'
        head_out = os.path.join(ctx.tmpdir, f'head.{ext}')
        base_out = os.path.join(ctx.tmpdir, f'base.{ext}')

        head_abs = [os.path.join(top, rel) for rel in test_files]
        head_cmd = sub_command(run_tpl, {'out': head_out}, {'files': head_abs})
        _, _, _, timed_out = ctx.run_cmd(['bash', '-c', head_cmd], top, timeout_s)
        if timed_out:
            return emit('inconclusive', mb, head, [], [],
                        [f'INCONCLUSIVE: test run timed out at HEAD after {timeout_min:g}m'], 3)
        head_res = parse_results(fmt, head_out, top)
        if head_res is None:
            return emit('inconclusive', mb, head, [], [],
                        ['INCONCLUSIVE: no readable result from HEAD test run'], 3)

        head_failed = [
            {'file': k[0], 'name': k[1], 'failure': v['failure']}
            for k, v in sorted(head_res['tests'].items())
            if v['status'] == 'failed'
        ]
        if head_failed or head_res['unloadable']:
            lines = [f'FAILS-ON-HEAD: test failed at HEAD ({head[:12]})']
            for t in head_failed:
                lines.append(f"  {t['file']} :: {t['name']}")
                if t['failure']:
                    lines.append(f"    {t['failure']}")
            if head_res['unloadable']:
                lines.append('  unloadable / suite failure at HEAD: ' + ', '.join(head_res['unloadable']))
            return emit('fails-on-head', mb, head, head_failed, head_res['unloadable'], lines, 1)

        head_passed = [k for k, v in sorted(head_res['tests'].items()) if v['status'] == 'passed']
        if not head_passed:
            return emit('inconclusive', mb, head, [], [],
                        [f'INCONCLUSIVE: no test passed at HEAD ({head[:12]})'], 3)

        scratch_wt = os.path.join(ctx.tmpdir, 'wt')
        ctx.scratch_wt = scratch_wt
        rc, _, err, timed_out = ctx.run_cmd(
            ['git', 'worktree', 'add', '--detach', scratch_wt, mb], top, timeout_s,
        )
        if timed_out or rc != 0:
            msg = 'timed out' if timed_out else first_line(err.decode('utf-8', 'replace'))
            return emit('inconclusive', mb, head, [], [],
                        [f'INCONCLUSIVE: failed to create scratch worktree at {mb[:12]}: {msg}'], 3)

        if wt_setup:
            setup_cmd = sub_command(wt_setup, {'worktree': scratch_wt})
            setup_argv = ['bash', '-c', setup_cmd]
        else:
            setup_argv = [os.path.join(HERE, 'wt-setup.sh'), scratch_wt]
        rc, _, err, timed_out = ctx.run_cmd(setup_argv, scratch_wt, timeout_s)
        if timed_out:
            return emit('inconclusive', mb, head, [], [],
                        [f'INCONCLUSIVE: worktree_setup timed out after {timeout_min:g}m'], 3)
        if rc != 0:
            why = first_line(err.decode('utf-8', 'replace'))
            return emit('inconclusive', mb, head, [], [],
                        [f'INCONCLUSIVE: worktree_setup failed (exit {rc})' + (f': {why}' if why else '')], 3)

        remove_support_files(scratch_wt, removed_support_files)
        overlay_files(top, scratch_wt, test_files + support_files)

        def with_support(lines):
            out = list(lines)
            if support_files:
                out.append('  overlaid support files: ' + ', '.join(support_files))
            if removed_support_files:
                out.append('  removed support files: ' + ', '.join(removed_support_files))
            return out

        base_abs = [os.path.join(scratch_wt, rel) for rel in test_files]
        base_cmd = sub_command(run_tpl, {'out': base_out}, {'files': base_abs})
        _, _, _, timed_out = ctx.run_cmd(['bash', '-c', base_cmd], scratch_wt, timeout_s)
        if timed_out:
            return emit('inconclusive', mb, head, [], [],
                        with_support([f'INCONCLUSIVE: test run timed out at base after {timeout_min:g}m']), 3)
        base_res = parse_results(fmt, base_out, scratch_wt)
        if base_res is None:
            return emit('inconclusive', mb, head, [], [],
                        with_support(['INCONCLUSIVE: no readable result from base test run']), 3)

        head_passed_set = set(head_passed)
        proving = []
        base_passed = []
        for key in head_passed:
            bv = base_res['tests'].get(key)
            if bv and bv['status'] == 'failed':
                proving.append({'file': key[0], 'name': key[1], 'failure': bv['failure']})
            elif bv and bv['status'] == 'passed':
                base_passed.append(key)

        unmatched_base_failed = [
            {'file': k[0], 'name': k[1], 'failure': v['failure']}
            for k, v in sorted(base_res['tests'].items())
            if v['status'] == 'failed' and k not in head_passed_set
        ]

        unloadable = base_res['unloadable']
        if proving:
            lines = [f'REPRODUCED: {len(proving)} test(s) passed at HEAD and failed at base ({mb[:12]})']
            for t in proving:
                lines.append(f"  {t['file']} :: {t['name']}")
                if t['failure']:
                    lines.append(f"    {t['failure']}")
            if unmatched_base_failed:
                lines.append(
                    f'  unmatched base failure(s) (did not pass at HEAD): {len(unmatched_base_failed)}'
                )
                for t in unmatched_base_failed:
                    lines.append(f"    {t['file']} :: {t['name']}")
                    if t['failure']:
                        lines.append(f"      {t['failure']}")
            if unloadable:
                lines.append('  unloadable / suite failure on base: ' + ', '.join(unloadable))
            return emit(
                'reproduced', mb, head, proving, unloadable, with_support(lines), 0,
                unmatched=unmatched_base_failed,
            )

        if unloadable or unmatched_base_failed:
            lines = []
            if unmatched_base_failed:
                lines.append(
                    f'INCONCLUSIVE: {len(unmatched_base_failed)} test(s) failed at base ({mb[:12]}) '
                    'but did not pass at HEAD'
                )
                for t in unmatched_base_failed:
                    lines.append(f"  {t['file']} :: {t['name']}")
                    if t['failure']:
                        lines.append(f"    {t['failure']}")
            if unloadable:
                if lines:
                    lines.append('  unloadable / suite failure on base: ' + ', '.join(unloadable))
                else:
                    lines.append(f'INCONCLUSIVE: base had load or suite failure only: {", ".join(unloadable)}')
            return emit(
                'inconclusive', mb, head, [], unloadable, with_support(lines), 3,
                unmatched=unmatched_base_failed,
            )

        if not base_passed:
            lines = [f'INCONCLUSIVE: no test that passed at HEAD passed at base ({mb[:12]})']
            return emit('inconclusive', mb, head, [], [], with_support(lines), 3)

        return emit('passes-on-base', mb, head, [], [],
                    with_support([f'PASSES-ON-BASE: {len(base_passed)} test(s) passed at base ({mb[:12]})']), 1)
    except _Terminated as e:
        return 128 + e.signum
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        reason = first_line(str(e)) or type(e).__name__
        return emit('inconclusive', mb, head, [], [],
                    [f'INCONCLUSIVE: {reason}'], 3)
    finally:
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            ctx.cleanup()
        finally:
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)


def main(argv):
    if len(argv) != 2 or argv[1].startswith('-'):
        print('usage: red-on-base.py <base>', file=sys.stderr)
        return 2
    return run_check(argv[1])


if __name__ == '__main__':
    sys.exit(main(sys.argv))
