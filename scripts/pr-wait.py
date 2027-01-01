#!/usr/bin/env python3
"""Read-only wait for required CI checks and configured review bots on a PR head SHA.

Usage: pr-wait.py <pr> <sha> [--interval 60] [--max-minutes N] [--once]

Prints short human status lines followed by one final JSON line:
  {verdict, pr, sha, checks, bots, waited_minutes, detail}

Exit codes:
  0 ready         every required check passed, every review bot reviewed <sha>, no conflict, head still <sha>
  2 usage         bad arguments or not in a git repo
  3 ci-failed     latest run of a required check failed (reported at once)
  4 head-moved    PR head is not <sha> (allows 60 s right after push)
  5 waiting       --max-minutes or --once ended first; run again, ceilings persist
  6 conflict      GitHub reports the PR conflicting
  7 closed        PR merged or closed
  8 ceiling       bot or running/missing check after 90 min, or check still queued after 3 h
  9 query-failed  5 consecutive failed reads
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cfg  # noqa: E402
import state  # noqa: E402

PR_RE = re.compile(r'^[1-9]\d*$')
SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')

PASS_CONCLUSIONS = frozenset({'success', 'neutral', 'skipped'})
FAIL_CONCLUSIONS = frozenset({'failure', 'timed_out', 'cancelled', 'action_required', 'startup_failure', 'stale'})
QUEUED_STATUSES = frozenset({'queued', 'waiting', 'requested', 'pending'})

NOTICE_MAX_LEN = 600
NOTICE_RE = re.compile(r'\b(?:quota|rate[\s-]*limit(?:ed|s)?|usage[\s-]*limit(?:s)?|trial)\b', re.I)
RATE_LIMIT_RE = re.compile(r'\b429\b|rate[\s_-]*limit|secondary[\s_-]+rate|abuse', re.I)
BRANCH_NOT_PROTECTED_RE = re.compile(r'branch not protected', re.I)
UNREADABLE_PROTECTION_RE = re.compile(r'\b(?:403|404)\b|not found|admin rights|not accessible', re.I)

HEAD_LAG_SECONDS = 60
STABLE_ALL_SECONDS = 30
RUNNING_CEILING = 90 * 60
QUEUED_CEILING = 180 * 60
PRUNE_TTL = 14 * 86400
MAX_FAILURES = 5
MAX_PAGES = 50
GH_TIMEOUT = 30

PR_FIELDS = 'state,headRefOid,baseRefName,mergeable,mergeStateStatus'


class ReadError(Exception):
    """A gh read failed or returned unparseable or malformed JSON."""


def parse_args(argv):
    if len(argv) < 2:
        raise ValueError('usage: pr-wait.py <pr> <sha> [--interval 60] [--max-minutes N] [--once]')
    raw_pr, raw_sha = argv[0], argv[1]
    if not PR_RE.fullmatch(raw_pr):
        raise ValueError(f'invalid PR number: {raw_pr!r}')
    if not SHA_RE.fullmatch(raw_sha):
        raise ValueError(f'invalid SHA: {raw_sha!r}')
    pr = int(raw_pr)
    sha = raw_sha.lower()
    interval = 60.0
    max_minutes = None
    once = False
    i = 2
    while i < len(argv):
        a = argv[i]
        if a == '--once':
            once = True
            i += 1
        elif a in ('--interval', '--max-minutes') and i + 1 < len(argv):
            try:
                val = float(argv[i + 1])
            except ValueError:
                raise ValueError(f'invalid value for {a}: {argv[i + 1]!r}')
            if val <= 0:
                raise ValueError(f'{a} must be positive')
            if a == '--interval':
                interval = val
            else:
                max_minutes = val
            i += 2
        else:
            raise ValueError(f'unexpected argument: {a!r}')
    return pr, sha, interval, max_minutes, once


def same_sha(a, b):
    if not (isinstance(a, str) and isinstance(b, str) and len(a) >= 7 and len(b) >= 7):
        return False
    al, bl = a.lower(), b.lower()
    return al.startswith(bl) or bl.startswith(al)


def parse_ts(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def norm_bot(login):
    s = (login or '').strip().lower()
    return s[:-5] if s.endswith('[bot]') else s


def is_notice(body):
    text = (body or '').strip()
    return bool(text) and len(text) <= NOTICE_MAX_LEN and bool(NOTICE_RE.search(text))


def cfg_list(conf, key):
    v = conf.get(key)
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


# ---- state persistence ----------------------------------------------------------------------------

def state_path(sd, pr, sha):
    return os.path.join(sd, 'pr-wait', f'{pr}-{sha}.json')


def prune_state(sd, current_path, now_ts):
    d = os.path.join(sd, 'pr-wait')
    if not os.path.isdir(d):
        return
    cur = os.path.realpath(current_path)
    for name in os.listdir(d):
        p = os.path.join(d, name)
        if not name.endswith('.json') or not os.path.isfile(p) or os.path.realpath(p) == cur:
            continue
        rec = state.read_json(p)
        try:
            if isinstance(rec, dict) and isinstance(rec.get('first_seen'), (int, float)):
                age = now_ts - float(rec['first_seen'])
            else:
                age = now_ts - os.path.getmtime(p)
            if age >= PRUNE_TTL:
                os.remove(p)
        except OSError:
            pass


def _running_since_entry(val):
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return None, float(val)
    if (isinstance(val, dict)
            and isinstance(val.get('ts'), (int, float))
            and not isinstance(val.get('ts'), bool)):
        return val.get('id'), float(val['ts'])
    return None, None


def _norm_running_since(raw):
    if not isinstance(raw, dict):
        return {}
    norm = {}
    for k, v in raw.items():
        rid, ts = _running_since_entry(v)
        if ts is not None:
            norm[k] = {'id': rid, 'ts': ts}
    return norm


def load_or_create_state(sd, pr, sha, now_ts):
    p = state_path(sd, pr, sha)
    rec = state.read_json(p)
    if not (isinstance(rec, dict) and isinstance(rec.get('first_seen'), (int, float))):
        rec = {
            'pr': pr,
            'sha': sha,
            'first_seen': float(now_ts),
            'anchor': None,
            'head_seen': False,
            'running_since': {},
            'status_running_since': {},
            'seen_queued': [],
            'all_green_poll': None,
        }
        state.write_json(p, rec)
    else:
        rec.setdefault('head_seen', False)
        if not isinstance(rec.get('anchor'), (int, float)):
            rec['anchor'] = None
        rec['running_since'] = _norm_running_since(rec.get('running_since'))
        rec['status_running_since'] = _norm_running_since(rec.get('status_running_since'))
        if not isinstance(rec.get('seen_queued'), list):
            rec['seen_queued'] = []
        agp = rec.get('all_green_poll')
        if not (isinstance(agp, dict) and isinstance(agp.get('names'), list)
                and isinstance(agp.get('ts'), (int, float))):
            rec['all_green_poll'] = None
    prune_state(sd, p, now_ts)
    return p, rec


# ---- gh queries -----------------------------------------------------------------------------------

def gh_run(cwd, *args):
    try:
        p = subprocess.run(['gh', *args], cwd=cwd, capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ReadError(f'gh {args[0]} failed: {e}')
    return p


def gh_json(cwd, *args):
    p = gh_run(cwd, *args)
    if p.returncode != 0:
        err = (p.stderr or p.stdout or '').strip().splitlines()
        msg = err[-1] if err else f'exit {p.returncode}'
        raise ReadError(f'gh {" ".join(args[:2])} failed: {msg}')
    try:
        return json.loads(p.stdout)
    except ValueError as e:
        raise ReadError(f'gh {" ".join(args[:2])} returned invalid JSON: {e}')


def fetch_pr(cwd, pr):
    data = gh_json(cwd, 'pr', 'view', str(pr), '--json', PR_FIELDS)
    if not isinstance(data, dict) or not isinstance(data.get('headRefOid'), str) or not data.get('state'):
        raise ReadError('pr view returned unexpected shape')
    return data


def fetch_branch_protection(cwd, base_ref):
    """Return `(required_names, unreadable)`. Rate limits and other errors raise `ReadError`."""
    if not base_ref:
        return [], False
    endpoint = f'repos/{{owner}}/{{repo}}/branches/{quote(base_ref, safe="")}/protection/required_status_checks'
    p = gh_run(cwd, 'api', endpoint)
    if p.returncode != 0:
        combined = f'{p.stderr}\n{p.stdout}'
        msg = (p.stderr or p.stdout or '').strip().splitlines()
        err_msg = f'branch protection query failed: {msg[-1] if msg else p.returncode}'
        if RATE_LIMIT_RE.search(combined):
            raise ReadError(err_msg)
        if not re.search(r'\b403\b', combined) and BRANCH_NOT_PROTECTED_RE.search(combined):
            return [], False
        if UNREADABLE_PROTECTION_RE.search(combined):
            return [], True
        raise ReadError(err_msg)
    try:
        data = json.loads(p.stdout)
    except ValueError as e:
        raise ReadError(f'branch protection returned invalid JSON: {e}')
    if not isinstance(data, dict):
        raise ReadError('branch protection returned unexpected shape')
    names = []
    checks = data.get('checks')
    if isinstance(checks, list):
        for item in checks:
            if isinstance(item, dict) and isinstance(item.get('context'), str) and item['context']:
                names.append(item['context'])
    if not names and isinstance(data.get('contexts'), list):
        names = [c for c in data['contexts'] if isinstance(c, str) and c]
    return list(dict.fromkeys(names)), False


def fetch_check_suites(cwd, sha):
    suites = []
    for page in range(1, MAX_PAGES + 1):
        data = gh_json(cwd, 'api', f'repos/{{owner}}/{{repo}}/commits/{sha}/check-suites?per_page=100&page={page}')
        if not isinstance(data, dict) or not isinstance(data.get('check_suites'), list):
            raise ReadError('check-suites returned unexpected shape')
        items = data['check_suites']
        suites.extend(items)
        total = data.get('total_count')
        if not items:
            break
        if isinstance(total, int) and len(suites) >= total:
            break
        if len(items) < 100 and not (isinstance(total, int) and len(suites) < total):
            break
    return suites


def fetch_check_runs(cwd, sha):
    runs = []
    for page in range(1, MAX_PAGES + 1):
        data = gh_json(cwd, 'api', f'repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?per_page=100&page={page}')
        if not isinstance(data, dict) or not isinstance(data.get('check_runs'), list):
            raise ReadError('check-runs returned unexpected shape')
        items = data['check_runs']
        runs.extend(items)
        total = data.get('total_count')
        if not items:
            break
        if isinstance(total, int) and len(runs) >= total:
            break
        if len(items) < 100 and not (isinstance(total, int) and len(runs) < total):
            break
    return runs


def fetch_commit_statuses(cwd, sha):
    statuses = []
    for page in range(1, MAX_PAGES + 1):
        data = gh_json(cwd, 'api', f'repos/{{owner}}/{{repo}}/commits/{sha}/status?per_page=100&page={page}')
        if not isinstance(data, dict) or not isinstance(data.get('statuses'), list):
            raise ReadError('commit status returned unexpected shape')
        items = data['statuses']
        statuses.extend(items)
        total = data.get('total_count')
        if not items:
            break
        if isinstance(total, int) and len(statuses) >= total:
            break
        if len(items) < 100:
            break
    return statuses


def fetch_paginated_list(cwd, endpoint):
    out = []
    for page in range(1, MAX_PAGES + 1):
        data = gh_json(cwd, 'api', f'{endpoint}?per_page=100&page={page}')
        if not isinstance(data, list):
            raise ReadError(f'{endpoint} returned unexpected shape')
        out.extend(data)
        if len(data) < 100:
            break
    return out


# ---- checks & bots evaluation ---------------------------------------------------------------------

def _newer_run(a, b):
    """True when check run `b` is newer than `a`."""
    aid, bid = a.get('id'), b.get('id')
    if isinstance(aid, int) and isinstance(bid, int) and aid != bid:
        return bid > aid
    ta = parse_ts(a.get('completed_at') or a.get('started_at') or a.get('created_at')) or 0.0
    tb = parse_ts(b.get('completed_at') or b.get('started_at') or b.get('created_at')) or 0.0
    if tb != ta:
        return tb > ta
    return b.get('_idx', 0) > a.get('_idx', 0)


def _newer_status(a, b):
    ta = parse_ts(a.get('updated_at') or a.get('created_at')) or 0.0
    tb = parse_ts(b.get('updated_at') or b.get('created_at')) or 0.0
    if tb != ta:
        return tb > ta
    aid, bid = a.get('id') or 0, b.get('id') or 0
    if isinstance(aid, int) and isinstance(bid, int) and aid != bid:
        return bid > aid
    return b.get('_idx', 0) > a.get('_idx', 0)


def classify_run(r):
    status = str(r.get('status') or '').lower()
    conclusion = str(r.get('conclusion') or '').lower()
    started_at = parse_ts(r.get('started_at'))
    ts = parse_ts(r.get('completed_at') or r.get('started_at') or r.get('created_at')) or 0.0
    url = r.get('html_url')
    rid = r.get('id')
    if status == 'completed':
        if conclusion in PASS_CONCLUSIONS:
            return {'id': rid, 'state': 'pass', 'conclusion': conclusion, 'started_at': started_at, 'ts': ts, 'url': url}
        if conclusion in FAIL_CONCLUSIONS:
            return {'id': rid, 'state': 'fail', 'conclusion': conclusion, 'started_at': started_at, 'ts': ts, 'url': url}
        return {'id': rid, 'state': 'running', 'conclusion': conclusion or 'unknown', 'started_at': started_at, 'ts': ts, 'url': url}
    if status in QUEUED_STATUSES:
        return {'id': rid, 'state': 'queued', 'conclusion': status, 'started_at': started_at, 'ts': ts, 'url': url}
    return {'id': rid, 'state': 'running', 'conclusion': status or 'in_progress', 'started_at': started_at, 'ts': ts, 'url': url}


def classify_status(s):
    st = str(s.get('state') or '').lower()
    ts = parse_ts(s.get('updated_at') or s.get('created_at')) or 0.0
    url = s.get('target_url')
    sid = s.get('id')
    if st == 'success':
        return {'id': sid, 'state': 'pass', 'conclusion': 'success', 'started_at': parse_ts(s.get('created_at')), 'ts': ts, 'url': url}
    if st in ('failure', 'error'):
        return {'id': sid, 'state': 'fail', 'conclusion': st, 'started_at': parse_ts(s.get('created_at')), 'ts': ts, 'url': url}
    return {'id': sid, 'state': 'running', 'conclusion': st or 'pending', 'started_at': parse_ts(s.get('created_at')), 'ts': ts, 'url': url}


def resolve_anchor(check_suites, check_runs, statuses):
    """Earliest GitHub-received timestamp for `<sha>` from check suites, else runs/statuses, else None."""
    suite_ts = []
    for s in check_suites:
        if isinstance(s, dict):
            t = parse_ts(s.get('created_at'))
            if t is not None:
                suite_ts.append(t)
    if suite_ts:
        return min(suite_ts)
    fallback_ts = []
    for r in check_runs:
        if isinstance(r, dict):
            for k in ('created_at', 'started_at'):
                t = parse_ts(r.get(k))
                if t is not None:
                    fallback_ts.append(t)
    for s in statuses:
        if isinstance(s, dict):
            for k in ('created_at', 'started_at'):
                t = parse_ts(s.get(k))
                if t is not None:
                    fallback_ts.append(t)
    return min(fallback_ts) if fallback_ts else None


def latest_check_runs(check_runs):
    latest_runs = {}
    for idx, r in enumerate(check_runs):
        if not isinstance(r, dict) or not isinstance(r.get('name'), str) or not r['name']:
            continue
        item = dict(r, _idx=idx)
        name = r['name']
        if name not in latest_runs or _newer_run(latest_runs[name], item):
            latest_runs[name] = item
    return latest_runs


def bot_matches_check_name(target, check_name):
    if not target or not isinstance(check_name, str):
        return False
    name = check_name.strip().lower()
    if name == target:
        return True
    if name.startswith(target) and len(name) > len(target):
        return not name[len(target)].isalnum()
    return False


def evaluate_checks(check_runs, statuses, required_names, source, protection_unreadable=False):
    latest_runs = latest_check_runs(check_runs)

    latest_statuses = {}
    for idx, s in enumerate(statuses):
        if not isinstance(s, dict) or not isinstance(s.get('context'), str) or not s['context']:
            continue
        item = dict(s, _idx=idx)
        name = s['context']
        if name not in latest_statuses or _newer_status(latest_statuses[name], item):
            latest_statuses[name] = item

    runs_by_name = {name: classify_run(r) for name, r in latest_runs.items()}
    statuses_by_name = {name: classify_status(s) for name, s in latest_statuses.items()}
    reported_names = set(runs_by_name) | set(statuses_by_name)

    if required_names:
        req_list = list(dict.fromkeys(required_names))
        req_set = set(req_list)
    else:
        req_list = sorted(reported_names)
        req_set = set(req_list)

    passed, skipped, neutral, failed, pending, queued, missing, non_req_failed = [], [], [], [], [], [], [], []
    run_running, status_running, run_queued = {}, {}, []

    for name in req_list:
        r_info = runs_by_name.get(name)
        s_info = statuses_by_name.get(name)
        entries = [e for e in (r_info, s_info) if e is not None]
        if not entries:
            missing.append(name)
            continue
        states = {e['state'] for e in entries}
        if 'fail' in states:
            failed.append(name)
        elif 'running' in states or 'queued' in states:
            if 'running' in states:
                pending.append(name)
            else:
                queued.append(name)
            if r_info is not None:
                if r_info['state'] == 'running':
                    run_running[name] = {'id': r_info.get('id'), 'started_at': r_info['started_at']}
                elif r_info['state'] == 'queued':
                    run_queued.append(name)
            if s_info is not None and s_info['state'] == 'running':
                status_running[name] = {'id': s_info.get('id'), 'started_at': s_info['started_at']}
        else:
            passed.append(name)
            if r_info is not None:
                if r_info['conclusion'] == 'skipped':
                    skipped.append(name)
                elif r_info['conclusion'] == 'neutral':
                    neutral.append(name)

    for name in sorted(reported_names):
        if name in req_set:
            continue
        r_info = runs_by_name.get(name)
        s_info = statuses_by_name.get(name)
        if ((r_info is not None and r_info['state'] == 'fail')
                or (s_info is not None and s_info['state'] == 'fail')):
            non_req_failed.append(name)

    empty = (not required_names) and (not reported_names)
    all_green = (not empty) and (not failed) and (not pending) and (not queued) and (not missing)
    summary = {
        'source': source,
        'required': req_list,
        'passed': passed,
        'skipped': skipped,
        'neutral': neutral,
        'failed': failed,
        'pending': pending,
        'queued': queued,
        'missing': missing,
        'non_required_failed': non_req_failed,
    }
    if source == 'all' and protection_unreadable:
        summary['protection'] = 'unreadable'
    running_info = {
        'check_runs': run_running,
        'statuses': status_running,
        'queued_runs': run_queued,
    }
    return summary, all_green, empty, running_info


def _comment_ts(c):
    ts = [t for t in (parse_ts(c.get('created_at')), parse_ts(c.get('updated_at'))) if t is not None]
    return max(ts) if ts else None


def evaluate_bots(review_bots, sha, anchor, check_runs, reviews, issue_comments, inline_comments):
    if not review_bots:
        return {'configured': False, 'items': {}}, True, []
    latest_runs = latest_check_runs(check_runs)
    items = {}
    all_reviewed = True
    failed_details = []
    for bot in review_bots:
        target = norm_bot(bot)
        real_hits = []
        notice_hits = []

        for r in reviews:
            if not isinstance(r, dict):
                continue
            login = (r.get('user') or {}).get('login') if isinstance(r.get('user'), dict) else None
            if norm_bot(login) != target:
                continue
            if str(r.get('state') or '').upper() in ('PENDING', 'DISMISSED'):
                continue
            if not same_sha(r.get('commit_id'), sha):
                continue
            ts = parse_ts(r.get('submitted_at')) or 0.0
            entry = (ts, 'review', r.get('html_url'))
            if is_notice(r.get('body')):
                notice_hits.append(entry)
            else:
                real_hits.append(entry)

        for kind, coll in (('comment', issue_comments), ('inline', inline_comments)):
            for c in coll:
                if not isinstance(c, dict):
                    continue
                login = (c.get('user') or {}).get('login') if isinstance(c.get('user'), dict) else None
                if norm_bot(login) != target:
                    continue
                ts = _comment_ts(c)
                if ts is None or ts <= anchor:
                    continue
                entry = (ts, kind, c.get('html_url'))
                if is_notice(c.get('body')):
                    notice_hits.append(entry)
                else:
                    real_hits.append(entry)

        matching_runs = [latest_runs[name] for name in sorted(latest_runs)
                         if bot_matches_check_name(target, name)]
        remaining_runs = [
            r for r in matching_runs
            if not (str(r.get('status') or '').lower() == 'completed'
                    and str(r.get('conclusion') or '').lower() in ('skipped', 'neutral'))
        ]
        if remaining_runs:
            comment_url = None
            if real_hits:
                comment_url = max(real_hits, key=lambda x: x[0])[2]
            elif notice_hits:
                comment_url = max(notice_hits, key=lambda x: x[0])[2]

            pending_runs = [r for r in remaining_runs if str(r.get('status') or '').lower() != 'completed']
            if pending_runs:
                items[bot] = {'status': 'pending', 'kind': 'check', 'url': pending_runs[0].get('html_url')}
                all_reviewed = False
                continue

            succeeded_runs = [r for r in remaining_runs if str(r.get('conclusion') or '').lower() == 'success']
            if succeeded_runs:
                best_run = succeeded_runs[0]
                for r in succeeded_runs[1:]:
                    if _newer_run(best_run, r):
                        best_run = r
                item = {'status': 'reviewed', 'kind': 'check', 'url': best_run.get('html_url')}
                if comment_url:
                    item['comment_url'] = comment_url
                items[bot] = item
                continue

            fr = remaining_runs[0]
            conc = str(fr.get('conclusion') or 'unknown').lower()
            item = {'status': 'failed', 'kind': 'check', 'url': fr.get('html_url')}
            if comment_url:
                item['comment_url'] = comment_url
            items[bot] = item
            failed_details.append(f'{bot} ({fr.get("name")}: {conc})')
            all_reviewed = False
            continue

        if real_hits:
            _, kind, url = max(real_hits, key=lambda x: x[0])
            items[bot] = {'status': 'reviewed', 'kind': kind, 'url': url}
        elif notice_hits:
            _, kind, url = max(notice_hits, key=lambda x: x[0])
            items[bot] = {'status': 'notice', 'kind': kind, 'url': url}
            all_reviewed = False
        else:
            items[bot] = {'status': 'pending', 'kind': None, 'url': None}
            all_reviewed = False

    return {'configured': True, 'items': items}, all_reviewed, failed_details


def update_all_mode_stability(rec, req_source, checks_summary, checks_green, now_ts):
    """In `all` mode, need the same check-name set, all passed, on two consecutive polls >= 30 s apart."""
    if req_source != 'all':
        return True, 0.0, False
    prev = rec.get('all_green_poll')
    if not checks_green:
        if prev is not None:
            rec['all_green_poll'] = None
            return False, 0.0, True
        return False, 0.0, False
    names = sorted(checks_summary.get('required') or [])
    if (isinstance(prev, dict)
            and prev.get('names') == names
            and isinstance(prev.get('ts'), (int, float))):
        elapsed = now_ts - float(prev['ts'])
        if elapsed >= STABLE_ALL_SECONDS:
            return True, 0.0, False
        if elapsed >= 0:
            return False, STABLE_ALL_SECONDS - elapsed, False
    rec['all_green_poll'] = {'names': names, 'ts': float(now_ts)}
    return False, float(STABLE_ALL_SECONDS), True


# ---- ceiling tracking -----------------------------------------------------------------------------

def _update_running_timer(store, name, info, anchor, now_ts, seen_queued=()):
    run_id = info.get('id')
    st = info.get('started_at')
    valid_st = st if (st is not None and anchor <= st <= now_ts) else None
    prev_id, prev_ts = _running_since_entry(store.get(name))

    if prev_ts is None:
        if valid_st is not None:
            since = valid_st
        elif name in seen_queued:
            since = now_ts
        else:
            since = anchor
        store[name] = {'id': run_id, 'ts': float(since)}
        return True
    if prev_id is None:
        since = valid_st if (valid_st is not None and valid_st > prev_ts) else prev_ts
        if run_id is not None or since != prev_ts or not isinstance(store.get(name), dict):
            store[name] = {'id': run_id, 'ts': float(since)}
            return True
        return False
    if run_id != prev_id:
        since = valid_st if valid_st is not None else now_ts
        store[name] = {'id': run_id, 'ts': float(since)}
        return True
    return False


def check_ceilings(rec, anchor, checks_summary, checks_empty, running_info, bots_summary, failed_bot_details, merge_unknown, now_ts):
    running_since = rec['running_since']
    status_running_since = rec['status_running_since']
    seen_queued = set(rec['seen_queued'])
    dirty = False

    run_running = running_info.get('check_runs') or {}
    status_running = running_info.get('statuses') or {}
    run_queued = running_info.get('queued_runs') or []

    for name in run_queued:
        if name not in seen_queued:
            seen_queued.add(name)
            dirty = True

    for name, info in run_running.items():
        if _update_running_timer(running_since, name, info, anchor, now_ts, seen_queued):
            dirty = True

    for name, info in status_running.items():
        if _update_running_timer(status_running_since, name, info, anchor, now_ts):
            dirty = True

    if dirty:
        rec['seen_queued'] = sorted(seen_queued)

    reasons = []
    if bots_summary.get('configured') and (now_ts - anchor) >= RUNNING_CEILING:
        if failed_bot_details:
            reasons.append(f'bot check(s) failed after 90 min: {", ".join(failed_bot_details)}')
        missing_bots = [b for b, info in bots_summary['items'].items()
                        if info['status'] not in ('reviewed', 'failed')]
        if missing_bots:
            reasons.append(f'bot(s) missing after 90 min: {", ".join(missing_bots)}')

    if (checks_empty or checks_summary['missing']) and (now_ts - anchor) >= RUNNING_CEILING:
        if checks_summary['missing']:
            reasons.append(f'required check(s) missing after 90 min: {", ".join(checks_summary["missing"])}')
        else:
            reasons.append('no checks reported after 90 min')

    slow_running = []
    for n in checks_summary['pending']:
        exceeded = False
        if n in run_running:
            _, ts = _running_since_entry(running_since.get(n))
            if (now_ts - (ts if ts is not None else anchor)) >= RUNNING_CEILING:
                exceeded = True
        if not exceeded and n in status_running:
            _, ts = _running_since_entry(status_running_since.get(n))
            if (now_ts - (ts if ts is not None else anchor)) >= RUNNING_CEILING:
                exceeded = True
        if exceeded:
            slow_running.append(n)
    if slow_running:
        reasons.append(f'running check(s) exceeded 90 min: {", ".join(slow_running)}')

    if run_queued and (now_ts - anchor) >= QUEUED_CEILING:
        reasons.append(f'check(s) still queued after 3 h: {", ".join(run_queued)}')

    if merge_unknown and (now_ts - anchor) >= RUNNING_CEILING:
        reasons.append('mergeability still UNKNOWN after 90 min')

    return ('; '.join(reasons) if reasons else None), dirty


# ---- output formatting ----------------------------------------------------------------------------

def format_checks_line(checks):
    if not checks:
        return None
    parts = []
    if checks.get('failed'):
        parts.append(f'{len(checks["failed"])} failed ({", ".join(checks["failed"])})')
    if checks.get('passed'):
        notes = []
        if checks.get('skipped'):
            notes.append(f'skipped: {", ".join(checks["skipped"])}')
        if checks.get('neutral'):
            notes.append(f'neutral: {", ".join(checks["neutral"])}')
        suffix = f' ({"; ".join(notes)})' if notes else ''
        parts.append(f'{len(checks["passed"])} passed{suffix}')
    if checks.get('pending'):
        parts.append(f'{len(checks["pending"])} pending ({", ".join(checks["pending"])})')
    if checks.get('queued'):
        parts.append(f'{len(checks["queued"])} queued ({", ".join(checks["queued"])})')
    if checks.get('missing'):
        parts.append(f'{len(checks["missing"])} missing ({", ".join(checks["missing"])})')
    if checks.get('non_required_failed'):
        parts.append(f'non-required failed ({", ".join(checks["non_required_failed"])})')
    line = 'checks: ' + (', '.join(parts) if parts else 'none reported yet')
    if checks.get('protection') == 'unreadable':
        line += ' (required checks could not be read; ready covers only the reported ones)'
    return line


def format_bots_line(bots):
    if not bots:
        return None
    if not bots.get('configured'):
        return 'bots: not configured'
    items = bots.get('items') or {}
    if not items:
        return 'bots: not configured'
    return 'bots: ' + ', '.join(f'{name}={info["status"]}' for name, info in items.items())


def emit(out, code, verdict, pr, sha, checks, bots, waited_minutes, detail):
    label = f'pr #{pr} @ {sha[:12]}' if pr and sha else 'pr-wait'
    head = f'{label}: {verdict}'
    if pr and sha:
        head += f' ({waited_minutes}m)'
    if detail:
        head += f' — {detail}'
    print(head, file=out)
    cl = format_checks_line(checks)
    if cl:
        print(cl, file=out)
    bl = format_bots_line(bots)
    if bl:
        print(bl, file=out)
    payload = {
        'verdict': verdict,
        'pr': pr,
        'sha': sha,
        'checks': checks,
        'bots': bots,
        'waited_minutes': waited_minutes,
        'detail': detail,
    }
    print(json.dumps(payload), file=out, flush=True)
    return code


def is_conflicting(pr_data):
    return (str(pr_data.get('mergeable') or '').upper() == 'CONFLICTING'
            or str(pr_data.get('mergeStateStatus') or '').upper() == 'DIRTY')


def is_merge_unknown(pr_data):
    m = str(pr_data.get('mergeable') or '').upper()
    ms = str(pr_data.get('mergeStateStatus') or '').upper()
    return m == 'UNKNOWN' or (not m and ms == 'UNKNOWN')


def main(argv, cwd=None, now=time.time, sleep=time.sleep, out=None):
    out = out if out is not None else sys.stdout
    cwd = cwd or os.getcwd()
    try:
        pr, sha, interval, max_minutes, once = parse_args(argv)
    except ValueError as e:
        return emit(out, 2, 'usage', None, None, {}, {}, 0.0, str(e))

    main_dir = state.main_checkout(cwd)
    if not main_dir:
        return emit(out, 2, 'usage', pr, sha, {}, {}, 0.0, 'not in a git repository')

    cfg_file = cfg.config_path(main_dir)
    if cfg_file:
        with open(cfg_file, encoding='utf-8') as f:
            conf = cfg.parse(f.read())
    else:
        conf = {}
    req_ci = cfg_list(conf, 'required_ci')
    review_bots = cfg_list(conf, 'review_bots')
    sd = state.state_dir(main_dir)

    start_ts = float(now())
    st_path, rec = load_or_create_state(sd, pr, sha, start_ts)
    first_seen = float(rec['first_seen'])

    def anchor_ts():
        a = rec.get('anchor')
        return float(a) if isinstance(a, (int, float)) else first_seen

    def waited(ts):
        return round(max(0.0, ts - anchor_ts()) / 60.0, 1)

    default_bots = (
        {'configured': True, 'items': {b: {'status': 'pending', 'kind': None, 'url': None} for b in review_bots}}
        if review_bots else {'configured': False, 'items': {}}
    )
    last_checks = {}
    last_bots = default_bots
    protection_names = None
    protection_unreadable = False
    consecutive_failures = 0

    while True:
        cur = float(now())
        in_head_lag = False
        rem_stable = 0.0
        detail = ''
        try:
            pr_data = fetch_pr(cwd, pr)
            pr_state = str(pr_data.get('state') or '').upper()
            if pr_state in ('CLOSED', 'MERGED'):
                consecutive_failures = 0
                return emit(out, 7, 'closed', pr, sha, last_checks, last_bots, waited(cur),
                            f'PR #{pr} is {pr_state.lower()}')

            head_oid = pr_data['headRefOid']
            if not same_sha(head_oid, sha):
                consecutive_failures = 0
                if rec.get('head_seen') or (cur - first_seen) >= HEAD_LAG_SECONDS:
                    return emit(out, 4, 'head-moved', pr, sha, last_checks, last_bots, waited(cur),
                                f'PR head is {head_oid}, expected {sha}')
                in_head_lag = True
                detail = f'head is {head_oid[:12]}, waiting for {sha[:12]}'
            else:
                state_dirty = False
                if not rec.get('head_seen'):
                    rec['head_seen'] = True
                    state_dirty = True

                if is_conflicting(pr_data):
                    if state_dirty:
                        state.write_json(st_path, rec)
                    consecutive_failures = 0
                    return emit(out, 6, 'conflict', pr, sha, last_checks, last_bots, waited(cur),
                                'PR has merge conflicts')

                if req_ci:
                    req_names, req_source, prot_unreadable = req_ci, 'required_ci', False
                else:
                    if protection_names is None:
                        protection_names, protection_unreadable = fetch_branch_protection(
                            cwd, pr_data.get('baseRefName') or '',
                        )
                    if protection_names:
                        req_names, req_source, prot_unreadable = protection_names, 'branch_protection', False
                    else:
                        req_names, req_source, prot_unreadable = [], 'all', protection_unreadable

                check_runs = fetch_check_runs(cwd, sha)
                statuses = fetch_commit_statuses(cwd, sha)
                if not isinstance(rec.get('anchor'), (int, float)):
                    check_suites = fetch_check_suites(cwd, sha)
                    found_anchor = resolve_anchor(check_suites, check_runs, statuses)
                    if found_anchor is not None:
                        rec['anchor'] = found_anchor
                        state_dirty = True
                anchor = anchor_ts()

                checks_summary, checks_green, checks_empty, running_info = evaluate_checks(
                    check_runs, statuses, req_names, req_source, protection_unreadable=prot_unreadable,
                )
                last_checks = checks_summary

                checks_settled, stable_wait, stable_dirty = update_all_mode_stability(
                    rec, req_source, checks_summary, checks_green, cur,
                )
                if state_dirty or stable_dirty:
                    state.write_json(st_path, rec)
                    state_dirty = False

                if checks_summary['failed']:
                    consecutive_failures = 0
                    return emit(out, 3, 'ci-failed', pr, sha, checks_summary, last_bots, waited(cur),
                                f'required check(s) failed: {", ".join(checks_summary["failed"])}')

                if review_bots:
                    reviews = fetch_paginated_list(cwd, f'repos/{{owner}}/{{repo}}/pulls/{pr}/reviews')
                    issue_comments = fetch_paginated_list(cwd, f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
                    inline_comments = fetch_paginated_list(cwd, f'repos/{{owner}}/{{repo}}/pulls/{pr}/comments')
                    bots_summary, bots_ready, failed_bot_details = evaluate_bots(
                        review_bots, sha, anchor, check_runs, reviews, issue_comments, inline_comments,
                    )
                else:
                    bots_summary, bots_ready, failed_bot_details = {'configured': False, 'items': {}}, True, []
                last_bots = bots_summary

                if failed_bot_details:
                    detail = f'bot check(s) failed: {", ".join(failed_bot_details)}'

                merge_unknown = is_merge_unknown(pr_data)
                if checks_green and checks_settled and bots_ready and not merge_unknown:
                    recheck = fetch_pr(cwd, pr)
                    re_state = str(recheck.get('state') or '').upper()
                    if re_state in ('CLOSED', 'MERGED'):
                        consecutive_failures = 0
                        return emit(out, 7, 'closed', pr, sha, checks_summary, bots_summary, waited(cur),
                                    f'PR #{pr} is {re_state.lower()}')
                    if not same_sha(recheck['headRefOid'], sha):
                        consecutive_failures = 0
                        return emit(out, 4, 'head-moved', pr, sha, checks_summary, bots_summary, waited(cur),
                                    f'PR head moved to {recheck["headRefOid"]} before ready')
                    if is_conflicting(recheck):
                        consecutive_failures = 0
                        return emit(out, 6, 'conflict', pr, sha, checks_summary, bots_summary, waited(cur),
                                    'PR has merge conflicts')
                    if not is_merge_unknown(recheck):
                        consecutive_failures = 0
                        ready_detail = (
                            'reported checks and review bots settled (required checks could not be read)'
                            if prot_unreadable else 'all required checks and review bots settled'
                        )
                        return emit(out, 0, 'ready', pr, sha, checks_summary, bots_summary, waited(cur),
                                    ready_detail)
                    merge_unknown = True

                if checks_green and not checks_settled and bots_ready and not merge_unknown:
                    rem_stable = stable_wait
                    if not detail:
                        detail = 'waiting for check list to settle (all mode)'

                consecutive_failures = 0
                ceiling_msg, ceil_dirty = check_ceilings(
                    rec, anchor, checks_summary, checks_empty, running_info,
                    bots_summary, failed_bot_details, merge_unknown, cur,
                )
                if state_dirty or ceil_dirty:
                    state.write_json(st_path, rec)
                if ceiling_msg:
                    return emit(out, 8, 'ceiling', pr, sha, checks_summary, bots_summary, waited(cur), ceiling_msg)

        except ReadError as e:
            if rec.get('all_green_poll') is not None:
                rec['all_green_poll'] = None
                state.write_json(st_path, rec)
            consecutive_failures += 1
            detail = str(e)
            if consecutive_failures >= MAX_FAILURES:
                return emit(out, 9, 'query-failed', pr, sha, last_checks, last_bots, waited(cur),
                            f'{consecutive_failures} consecutive failed reads: {e}')

        if once:
            return emit(out, 5, 'waiting', pr, sha, last_checks, last_bots, waited(cur), detail or 'still pending')

        sleep_s = interval
        if in_head_lag:
            rem_lag = HEAD_LAG_SECONDS - (cur - first_seen)
            if rem_lag > 0:
                sleep_s = min(sleep_s, rem_lag)
        elif rem_stable > 0:
            sleep_s = min(sleep_s, rem_stable)

        if max_minutes is not None:
            deadline = start_ts + max_minutes * 60.0
            rem = deadline - cur
            if rem <= 0:
                return emit(out, 5, 'waiting', pr, sha, last_checks, last_bots, waited(cur),
                            detail or f'max-minutes ({max_minutes}) reached')
            sleep_s = min(sleep_s, rem)

        sleep(sleep_s)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
