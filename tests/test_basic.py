#!/usr/bin/env python3
"""Functionality tests for the canary package scaffold.

Plain python, no test framework: each test_* function raises on failure;
the runner reports PASS/FAIL per test and exits nonzero on any failure.
"""
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)


def _run_cli(*args):
    env = {**os.environ, 'PYTHONPATH': REPO_ROOT}
    return subprocess.run(
        [sys.executable, '-m', 'canary', *args],
        capture_output=True, encoding='utf-8', timeout=30, env=env)


def test_import():
    import canary
    assert canary.__version__


def test_config_default():
    from canary import config
    assert config.LOG_LEVEL


def test_logging_setup():
    from canary.log import setup_logging
    logger = setup_logging('canary.test')
    assert logger.name == 'canary.test'


def test_cli_help():
    result = _run_cli('--help')
    assert result.returncode == 0, result.stderr
    assert 'canary' in result.stdout


def test_cli_version():
    result = _run_cli('--version')
    assert result.returncode == 0, result.stderr
    assert '0.1.0' in result.stdout


def test_cli_rejects_unknown():
    result = _run_cli('nosuchcommand')
    assert result.returncode != 0


def test_store_check():
    try:
        import django  # noqa: F401
    except ImportError:
        print('  (django not installed; store check skipped)')
        return
    result = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'scripts', 'storectl.py'),
         'check'],
        capture_output=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stderr


def test_assessor_metrics():
    from datetime import datetime, timedelta, timezone
    from canary.assessor.metrics import compute_queue_metrics
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=1)
    rows = []
    for i in range(60):  # busy queue: 1-minute waits, 25% failures
        c = start + timedelta(minutes=i)
        rows.append({'computingsite': 'BUSY', 'jobstatus':
                     'failed' if i % 4 == 0 else 'finished',
                     'creationtime': c.isoformat(),
                     'starttime': (c + timedelta(minutes=1)).isoformat()})
    rows.append({'computingsite': 'QUIET', 'jobstatus': 'finished',
                 'creationtime': start.isoformat(),
                 'starttime': start.isoformat()})
    rows.append({'computingsite': 'BUSY_test', 'jobstatus': 'failed',
                 'creationtime': start.isoformat(),
                 'starttime': start.isoformat()})
    rows.append({'bogus': True})
    # PanDA's naive UTC timestamps; STUCK has a probe and no ended job
    naive_end = end.replace(tzinfo=None)
    probes = [{'computingsite': 'STUCK',
               'creationtime': naive_end - timedelta(hours=72)},
              {'computingsite': 'BUSY',
               'creationtime': naive_end - timedelta(minutes=30)},
              {'computingsite': 'BUSY',
               'creationtime': naive_end - timedelta(hours=2)}]
    result = compute_queue_metrics(rows, start, end, min_jobs=50,
                                   waiting_probes=probes)
    busy, quiet, stuck = result['queues']
    assert busy['queue'] == 'BUSY' and busy['njobs'] == 60
    assert busy['wait_median_s'] == 60.0
    assert busy['failure_rate'] == 0.25
    assert busy['probes_waiting'] == 2 and busy['probe_oldest_wait_h'] == 2.0
    assert quiet['queue'] == 'QUIET' and quiet['low_stats']
    assert quiet['wait_median_s'] is None
    assert quiet['probe_oldest_wait_h'] is None
    assert stuck['queue'] == 'STUCK' and stuck['njobs'] == 0
    assert stuck['probe_oldest_wait_h'] == 72.0
    assert result['malformed_rows'] == 1
    assert result['excluded_test_rows'] == 1


def test_web_check():
    try:
        import django  # noqa: F401
    except ImportError:
        print('  (django not installed; web check skipped)')
        return
    result = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'scripts', 'webdev.py'),
         'check'],
        capture_output=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stderr


def test_policy_decide():
    from canary.policy.engine import decide
    from canary.policy.loader import load_policy
    policy = load_policy()  # packaged ePIC policy
    assert policy['policy'] == 'epic'
    base = {'sample_age_hours': 1.0, 'njobs': 500, 'low_stats': False,
            'wait_median_s': 60, 'wait_p90_s': 120}
    assert decide(policy, {**base, 'failure_rate': 0.05})[0] == 'healthy'
    assert decide(policy, {**base, 'failure_rate': 0.40})[0] == 'degraded'
    assert decide(policy, {**base, 'failure_rate': 0.80})[0] == 'failing'
    assert decide(policy, {**base, 'njobs': 10,
                           'failure_rate': 0.9})[0] == 'insufficient'
    assert decide(policy, {**base, 'sample_age_hours': 48,
                           'failure_rate': 0.05})[0] == 'unknown'
    assert decide(policy, {'sample_age_hours': None})[0] == 'unknown'
    # a probe unstarted past the bar fails the queue, quiet or not
    assert decide(policy, {**base, 'failure_rate': 0.05,
                           'probe_wait_h': 72.0})[0] == 'failing'
    assert decide(policy, {**base, 'njobs': 0, 'low_stats': True,
                           'probe_wait_h': 72.0})[0] == 'failing'
    assert decide(policy, {**base, 'failure_rate': 0.05,
                           'probe_wait_h': 2.5})[0] == 'healthy'


def test_failing_stands_until_a_job_finishes_there():
    from canary.policy.engine import decide, stand_failing
    from canary.policy.loader import load_policy
    policy = load_policy()
    judged = '2026-12-25T20:05:00+00:00'

    def verdict(evidence):
        return stand_failing(*decide(policy, evidence), evidence)[0]
    empty = {'sample_age_hours': 0.0, 'njobs': 0, 'low_stats': True, 'probe_wait_h': 0.7}
    before = {'sample_age_hours': 0.0, 'njobs': 41590, 'low_stats': False, 'failure_rate': 0.04,
              'last_finished_at': '2026-12-11T12:25:12+00:00'}
    # GREX, 25 December: the stuck probe expires and nothing is left to judge;
    # or the window still holds the good jobs from before the stop
    for evidence in (empty, before, {'sample_age_hours': None}):
        assert verdict({**evidence, 'failing_judged_at': judged}) == 'failing'
        assert verdict({**evidence, 'failing_judged_at': None}) != 'failing'
    # one job that finishes after the failure clears it, a canary included
    proof = {'failing_judged_at': judged, 'last_finished_at': '2026-12-26T03:00:00+00:00'}
    assert verdict({**empty, 'njobs': 1, **proof}) == 'insufficient'
    assert verdict({**before, **proof}) == 'healthy'
    assert verdict({**before, **proof, 'probe_wait_h': 72.0}) == 'failing'


def test_metrics_give_the_latest_finished_job():
    from canary.assessor.metrics import compute_queue_metrics
    end = datetime(2026, 12, 25, tzinfo=timezone.utc)

    def job(status, hours, site='Q'):
        at = (end - timedelta(hours=hours)).replace(tzinfo=None)
        return {'computingsite': site, 'jobstatus': status, 'creationtime': at,
                'starttime': at, 'endtime': at}
    rows = [job('finished', 9), job('finished', 5), job('failed', 1), job('failed', 1, 'F')]
    out = {q['queue']: q['last_finished_at'] for q in compute_queue_metrics(
        rows, end - timedelta(days=14), end)['queues']}
    assert out == {'Q': (end - timedelta(hours=5)).isoformat(), 'F': None}


def test_waiting_probes_leave_out_jobs_held_by_their_task():
    from canary.assessor.sources import PROBE_WAITING_SQL
    # a paused task's jobs are throttled: no pilot is offered them
    assert "'throttled'" not in PROBE_WAITING_SQL
    # a probe the site itself does not start still counts (GREX, 14 December)
    assert "'activated'" in PROBE_WAITING_SQL
    assert "'starting'" in PROBE_WAITING_SQL


def test_policy_rejects_missing_required_settings():
    from canary.policy.loader import PolicyError, load_policy

    invalid_policy = """\
policy: epic
version: "test"
evidence:
  sample_max_age_hours: 24
verdicts:
  - verdict: healthy
    when: failure_rate < 0.30
  - verdict: degraded
    when: failure_rate >= 0.30
"""
    with tempfile.NamedTemporaryFile(
            mode='w', suffix='.yaml', encoding='utf-8') as policy_file:
        policy_file.write(invalid_policy)
        policy_file.flush()
        try:
            load_policy(policy_file.name)
        except PolicyError as exc:
            message = str(exc)
            assert 'min_jobs' in message
        else:
            raise AssertionError('invalid policy was silently accepted')


def test_landing_fingerprint():
    result = _run_cli('landing', '--no-payload')
    assert result.returncode == 0, result.stderr
    import json
    report = json.loads(result.stdout)
    fp = report['fingerprint']
    for key in ('os', 'kernel', 'cpu_model', 'cpu_cores', 'mem_gb',
                'fingerprint'):
        assert key in fp, key


def test_workdir_hygiene_scan_and_delete():
    from canary.hygiene import workdir_hygiene_report

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / 'condorjobs'
        current = root / 'eic_current'
        stale = root / 'eic_Stale123'
        fresh = root / 'eic_Fresh123'
        unrelated = root / 'other_project'
        for directory in (current, stale, fresh, unrelated):
            directory.mkdir(parents=True)
            (directory / 'payload.dat').write_text('test', encoding='utf-8')
        old = (datetime.now(timezone.utc) - timedelta(days=10)).timestamp()
        for directory in (current, stale):
            os.utime(directory / 'payload.dat', (old, old))
            os.utime(directory, (old, old))
        symlink = root / 'eic_Link123'
        symlink.symlink_to(stale, target_is_directory=True)

        scan = workdir_hygiene_report(
            root=root, current_workdir=current, min_age_hours=72)
        assert scan['mode'] == 'scan'
        assert scan['scan']['eligible'] == 1
        assert scan['scan']['protected'] == 1
        assert scan['scan']['symlink'] == 1
        assert stale.exists(), 'scan-only mode removed a directory'

        clean = workdir_hygiene_report(
            root=root, current_workdir=current, min_age_hours=72,
            delete=True, max_job_runtime_hours=24,
            safety_margin_hours=24)
        assert clean['actions']['deleted'] == 1
        assert not stale.exists()
        assert current.exists() and fresh.exists() and unrelated.exists()
        assert symlink.is_symlink(), 'cleanup followed or removed a symlink'


def test_workdir_hygiene_refuses_unsafe_delete_window():
    from canary.hygiene import HygieneError, workdir_hygiene_report

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / 'condorjobs'
        current = root / 'eic_current'
        current.mkdir(parents=True)
        try:
            workdir_hygiene_report(
                root=root, current_workdir=current, min_age_hours=24,
                delete=True, max_job_runtime_hours=24,
                safety_margin_hours=24)
        except HygieneError as exc:
            assert 'runtime plus margin' in str(exc)
        else:
            raise AssertionError('unsafe deletion window was accepted')


def main():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith('test_') and callable(v)]
    failures = 0
    for test in tests:
        try:
            test()
            print(f'PASS {test.__name__}')
        except Exception as e:
            failures += 1
            print(f'FAIL {test.__name__}: {e!r}')
    print(f'{len(tests) - failures}/{len(tests)} passed')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
