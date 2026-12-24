"""Probe scheduling policy: which queues carry probes, at what
interval, and which are due. The configuration lives on the store's
Queue rows (``data['probe']``); the agent's dispatch handler and the
probes page both read through here.
"""
import logging
import os
import secrets
from datetime import datetime, timedelta

logger = logging.getLogger('canary.probe')

DEFAULT_INTERVAL_HOURS = 24.0


def closed_queue_reason(name):
    """Admission closures supplied by the hosting application."""
    from django.conf import settings
    return getattr(settings, 'CANARY_CLOSED_QUEUES', {}).get(name, '')


def probe_config(queue):
    """The queue's probe configuration, defaults applied: a dict with
    ``enabled`` and ``interval_hours``. A queue with no probe block is
    not probed."""
    block = (queue.data or {}).get('probe') or {}
    return {
        'enabled': bool(block.get('enabled', False)) and not closed_queue_reason(queue.name),
        'interval_hours': float(block.get('interval_hours',
                                          DEFAULT_INTERVAL_HOURS)),
        # A PCS task name makes the queue's scheduled probe a payload
        # canary of that task (IMPLEMENTATION.md, Payload canaries)
        # instead of a landing probe; its payload runs then anchor the
        # schedule and speak for its probe health.
        'payload_task': str(block.get('payload_task') or '').strip(),
        # With a payload task, a count of events makes the canary an Event
        # Service job in the queue's production shape over that many of the
        # task's events, on the whole node (Payload canaries).
        'es_events': int(block.get('es_events') or 0),
    }


def configured_queues():
    """Queues carrying an enabled probe configuration."""
    from canary.store.models import Queue
    return [q for q in Queue.objects.all().order_by('name')
            if probe_config(q)['enabled']]


def probe_runs(queue, config=None):
    """The runs that are the queue's probe: its landing-probe runs, or,
    for a queue whose probe is a payload canary, its payload runs. The
    two kinds share the table (``data.kind`` = payload); the other kind
    neither anchors the queue's schedule nor speaks for its health."""
    config = config or probe_config(queue)
    if config['payload_task']:
        return queue.probe_runs.filter(data__contains={'kind': 'payload'})
    return queue.probe_runs.exclude(data__contains={'kind': 'payload'})


def last_run(queue):
    """The queue's most recent probe run, else None."""
    return probe_runs(queue).order_by('-submitted_at').first()


def last_completed_run(queue, config=None, since=None):
    """The queue's most recent probe run with an outcome (no longer
    submitted), submitted at or after ``since`` when given, else None."""
    from canary.store.models import ProbeRun
    runs = probe_runs(queue, config).exclude(status=ProbeRun.Status.SUBMITTED)
    if since is not None:
        runs = runs.filter(submitted_at__gte=since)
    return runs.order_by('-submitted_at').first()


def probe_health(run):
    """A queue's probe health: what its last completed probe delivered,
    in the canary state vocabulary, with the reason for the cell title.
    A failed submission never reached the site and says nothing about
    it. The canary page and the front's feed guard both read it here."""
    from canary.store.models import ProbeRun
    if run is None:
        return 'unknown', 'no completed probe'
    data = run.data or {}
    if data.get('kind') == 'payload' and run.status == ProbeRun.Status.COLLECTED:
        # A payload canary's health is its verdict (Payload canaries).
        verdict = data.get('verdict') or {}
        return (verdict.get('state') or 'unknown',
                verdict.get('reason') or 'collected without a verdict')
    if run.status == ProbeRun.Status.COLLECTED:
        kit = data.get('kit_exit_code')
        if kit in (0, '0'):
            return 'healthy', 'landing report collected, kit exit 0'
        return 'degraded', f'landing report collected, kit exit {kit}'
    if run.status == ProbeRun.Status.FINISHED:
        return 'degraded', (data.get('collect_note')
                            or 'finished without a landing report')
    if run.status == ProbeRun.Status.FAILED:
        errors = data.get('errors') or {}
        first = next(iter(errors.values()), None) or {}
        reason = (first.get('diag') or data.get('task_status')
                  or 'probe job failed')
        return 'failing', str(reason)[:200]
    if run.status == ProbeRun.Status.FAILED_SUBMIT:
        return 'unknown', 'last submission failed; no probe reached the site'
    return 'unknown', str(run.status)


def last_submitted_run(queue):
    """The most recent probe run that actually reached PanDA — the
    schedule anchor. A failed submission never consumes the interval; it
    retries on the next tick."""
    return (probe_runs(queue).filter(jeditaskid__isnull=False)
            .order_by('-submitted_at').first())


def next_due(queue, config=None, last=None):
    """When the queue's next automatic probe is due: the last
    successful submission plus the interval, or now when nothing has
    ever reached PanDA."""
    config = config or probe_config(queue)
    last = last or last_submitted_run(queue)
    if last is None or last.jeditaskid is None:
        return None
    return last.submitted_at + timedelta(hours=config['interval_hours'])


def due_queues(now, held=None):
    """The enabled queues whose next probe is due at ``now`` and which
    have no probe run still awaiting an outcome. A queue under a
    declared downtime in force is not due (the probe would only measure
    the declaration; its name goes on ``held`` when a list is given),
    and the first probe after a declared window's end is due at once
    (canary/declared.py)."""
    from canary.store.models import ProbeRun
    from .declared import declared_info, probe_disposition
    queues = list(configured_queues())
    declared = declared_info([q.name for q in queues], now)
    due = []
    for queue in queues:
        config = probe_config(queue)
        latest = last_run(queue)
        if latest is not None and latest.status == ProbeRun.Status.SUBMITTED:
            continue
        last_submitted = last_submitted_run(queue)
        disposition = probe_disposition(
            declared.get(queue.name),
            last_submitted.submitted_at if last_submitted is not None else None, now)
        if disposition == 'hold':
            if held is not None:
                held.append(queue.name)
            continue
        if disposition == 'due':
            due.append(queue)
            continue
        due_at = next_due(queue, config, last_submitted)
        if due_at is None or due_at <= now:
            due.append(queue)
    return due


def dispatch(now, queue_names=None, force=False, submit_cmd=None):
    """Submit probes for the due queues (or the named queues when
    ``force``) through the submission doer, recording one ProbeRun per
    attempt. Returns a summary list; every failure is recorded on its
    run and reported, never raised past the loop."""
    import os
    import re
    import subprocess
    from pathlib import Path

    from canary.store.models import ProbeRun, Queue

    if submit_cmd is None:
        # The submission doer ships inside the package (canary/probe_kit),
        # so the deployed install runs the release's copy and a checkout
        # runs its own. CANARY_PROBE_SUBMIT_CMD overrides.
        submit_cmd = os.environ.get(
            'CANARY_PROBE_SUBMIT_CMD',
            str(Path(__file__).resolve().parent / 'probe_kit' / 'run.sh'))
    if force and queue_names:
        targets = list(Queue.objects.filter(name__in=queue_names))
        missing = set(queue_names) - {q.name for q in targets}
        results = [{'queue': name, 'outcome': 'unknown queue'}
                   for name in sorted(missing)]
    else:
        held = []
        targets = due_queues(now, held=held)
        results = [{'queue': name, 'outcome': 'held: declared downtime in force'}
                   for name in held]
    # The probe runs the current campaign's production container, as PCS
    # records it, so a probe measures the site and not the nightly image;
    # unresolved, the submit script's own fallback applies and the run says so.
    container, container_note = resolve_probe_container()
    env = dict(os.environ)
    if container:
        env['CANARY_CONTAINER_IMAGE'] = container
    for queue in targets:
        reason = closed_queue_reason(queue.name)
        if reason:
            results.append({'queue': queue.name, 'outcome': 'closed', 'reason': reason})
            continue
        config = probe_config(queue)
        if config['payload_task']:
            # The queue's probe is a payload canary of the named task.
            results.append(dispatch_payload_canary(
                now, config['payload_task'], queue.name,
                trigger=(ProbeRun.Trigger.MANUAL if force
                         else ProbeRun.Trigger.AUTO),
                es_events=config['es_events']))
            continue
        run_row = ProbeRun.objects.create(
            queue=queue, submitted_at=now,
            trigger=(ProbeRun.Trigger.MANUAL if force
                     else ProbeRun.Trigger.AUTO),
            data={'container': container or '',
                  'container_note': container_note})
        try:
            p = subprocess.run(['bash', submit_cmd, queue.name],
                               capture_output=True, text=True,
                               timeout=600, env=env)
        except subprocess.TimeoutExpired:
            run_row.status = ProbeRun.Status.FAILED_SUBMIT
            run_row.data = {'error': 'submission timed out after 600s'}
            run_row.save(update_fields=['status', 'data', 'modified_at'])
            results.append({'queue': queue.name, 'outcome': 'timeout'})
            continue
        match = re.search(r'jediTaskID[=:\s]+(\d+)', p.stdout or '')
        if p.returncode == 0 and match:
            run_row.jeditaskid = int(match.group(1))
            run_row.save(update_fields=['jeditaskid', 'modified_at'])
            results.append({'queue': queue.name, 'outcome': 'submitted',
                            'jeditaskid': run_row.jeditaskid})
        else:
            run_row.status = ProbeRun.Status.FAILED_SUBMIT
            run_row.data = dict(run_row.data or {},
                                rc=p.returncode,
                                stdout=(p.stdout or '')[-2000:],
                                stderr=(p.stderr or '')[-2000:])
            run_row.save(update_fields=['status', 'data', 'modified_at'])
            results.append({'queue': queue.name, 'outcome': 'failed',
                            'rc': p.returncode})
    return results


# -- payload canaries ---------------------------------------------------------
# A payload canary runs the production payload on one manifest row of a
# PCS task, as a canary task on a named queue, with its outputs in one
# flat dataset under epic:/TEST/ that expires (IMPLEMENTATION.md, Payload
# canaries). The run is a ProbeRun of kind ``payload``; its verdict is a
# checklist read from the payload report the dispatcher ships as job
# metadata, never from the job's exit alone.

PAYLOAD_STAGES = ('input', 'simulation', 'reconstruction', 'validation',
                  'registration')
CANARY_DATASET_ROOT = 'TEST/canary'


def dispatch_payload_canary(now, task_name, queue_name, submit_script=None,
                            row=None, row_text='', mem_limit_mb=None,
                            signature='', pandaid=None, container='',
                            request_id='', trigger=None, threads=0,
                            payload_ref='', switches=(), credential='panda',
                            sender='', es_events=0):
    """Submit one payload canary through the production submit doer in
    its canary mode and record it as a ProbeRun of kind payload. Every
    failure is recorded on the run and returned, never raised.

    ``row`` (1-based, the task's spec) or ``row_text`` (an exact
    ``file,ext,nevents,ichunk`` row) chooses the manifest row instead
    of row 1; ``mem_limit_mb`` puts an address-space limit on the payload;
    ``signature`` and ``pandaid`` name the crash signature and the
    crashed job a reproduction stands for, and ``request_id`` the
    request the run answers, so the requester joins run to request
    exactly (swf-epicprod SEGFAULT_DIAGNOSIS.md, Reproduction). A
    developer's canary (swf-epicprod DEVELOPING_THE_PAYLOAD.md) names a
    ``payload_ref`` (pr:<N>, <branch> or <owner>:<branch>), its
    ``switches`` and its ``credential``; the run records them, the
    ``sender``, and the commit the doer resolved, since that code runs
    with the production credential. ``es_events`` makes it an Event
    Service canary: that many of the task's events, a feeder's gun sample,
    in the queue's production shape on the whole node, its verdict read
    from the harness summary (``es_verdict``). All are recorded on the
    run."""
    import os
    import re
    import subprocess
    import sys
    from pathlib import Path

    from canary.store.models import ProbeRun, Queue

    reason = closed_queue_reason(queue_name)
    if reason:
        return {'queue': queue_name, 'outcome': 'closed', 'reason': reason}
    queue = Queue.objects.filter(name=queue_name).first()
    if queue is None:
        return {'queue': queue_name, 'outcome': 'unknown queue'}
    release = os.environ.get('SWF_MONITOR_RELEASE', '/opt/swf-monitor/current')
    submit_script = submit_script or os.environ.get(
        'CANARY_PAYLOAD_SUBMIT',
        str(Path(release) / 'scripts' / 'submit-evgen-task.py'))
    # The stamp names the output datasets, so it must be unique even for
    # several canaries on one queue in the same second (2026-10-03: nine
    # reproductions requested together; four were refused as "Data
    # Identifier already exists").
    stamp = f"{now:%Y%m%dT%H%M%SZ}.{queue.name}.{secrets.token_hex(3)}"
    data = {'kind': 'payload', 'task': task_name, 'stamp': stamp,
            'dataset': f'epic:/{CANARY_DATASET_ROOT}/{stamp}'}
    if row:
        data['row'] = int(row)
    if row_text:
        data['row_text'] = row_text
    if mem_limit_mb:
        data['mem_limit_mb'] = int(mem_limit_mb)
    if signature:
        data['signature'] = signature
        data['reproduction_of'] = int(pandaid) if pandaid else None
    if request_id:
        data['request_id'] = request_id
    if container:
        data['container'] = container
    if threads:
        data['threads'] = int(threads)
    if payload_ref:
        data['payload_ref'] = payload_ref
    if switches:
        data['switches'] = list(switches)
    if credential and credential != 'panda':
        data['credential'] = credential
    if sender:
        data['sender'] = sender
    if es_events:
        data['es_events'] = int(es_events)
    run_row = ProbeRun.objects.create(
        queue=queue, submitted_at=now,
        trigger=trigger or ProbeRun.Trigger.MANUAL, data=data)
    cmd = [sys.executable, submit_script, '--task-name', task_name,
           '--canary-stamp', stamp, '--canary-queue', queue.name]
    if row_text:
        cmd += ['--canary-row-text', row_text]
    elif row:
        cmd += ['--canary-row', str(int(row))]
    if mem_limit_mb:
        cmd += ['--canary-mem-limit-mb', str(int(mem_limit_mb))]
    if container:
        cmd += ['--canary-container', container]
    if threads:
        cmd += ['--canary-threads', str(int(threads))]
    if payload_ref:
        cmd += ['--canary-payload-ref', payload_ref]
    for switch in switches or ():
        cmd += ['--canary-switch', switch]
    if credential and credential != 'panda':
        cmd += ['--canary-credential', credential]
    if es_events:
        cmd += ['--canary-es-events', str(int(es_events))]
    result = {'queue': queue.name, 'task': task_name, 'stamp': stamp,
              'run_id': str(run_row.id)}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        run_row.status = ProbeRun.Status.FAILED_SUBMIT
        run_row.data = dict(run_row.data, error='submission timed out after 600s')
        run_row.save(update_fields=['status', 'data', 'modified_at'])
        return dict(result, outcome='timeout')
    out = (p.stdout or '') + (p.stderr or '')
    match = re.search(r'jediTaskID[=:\s]+(\d+)', out)
    commit = re.search(r'payload commit: ([0-9a-f]{40})', out)
    if commit:
        run_row.data = dict(run_row.data, payload_commit=commit.group(1))
        run_row.save(update_fields=['data', 'modified_at'])
    if p.returncode == 0 and match:
        run_row.jeditaskid = int(match.group(1))
        run_row.save(update_fields=['jeditaskid', 'modified_at'])
        return dict(result, outcome='submitted', jeditaskid=run_row.jeditaskid)
    run_row.status = ProbeRun.Status.FAILED_SUBMIT
    run_row.data = dict(run_row.data, rc=p.returncode,
                        stdout=(p.stdout or '')[-2000:],
                        stderr=(p.stderr or '')[-2000:])
    run_row.save(update_fields=['status', 'data', 'modified_at'])
    return dict(result, outcome='failed', rc=p.returncode)


def _did_available(dids):
    """Whether every DID has an available replica in JLab Rucio, read as
    the eicprod account by a token from the PanDA server
    (swf_epicprod.jlab_auth). None when the catalog
    could not be read: unverified, never a failed check."""
    import os
    if not dids:
        return None
    try:
        from swf_epicprod.jlab_auth import rucio_client
        host = os.environ.get('JLAB_RUCIO_URL', 'https://rucio-server.jlab.org:443')
        client = rucio_client(account='eicprod', host=host)
        wanted = [{'scope': 'epic', 'name': d} for d in dids]
        available = set()
        for rep in client.list_replicas(wanted, all_states=True):
            if 'AVAILABLE' in (rep.get('states') or {}).values():
                available.add(rep['name'])
        return all(d in available for d in dids)
    except Exception as e:  # noqa: BLE001 - unverified, reported
        logger.error('payload canary: replica check failed: %s', e)
        return None


def payload_verdict(report):
    """The checklist verdict of a payload canary from its report:
    (checks, verdict). Each check is {check, ok, detail}; ok is None when
    the check could not be made. The verdict state is healthy when no
    check failed, degraded otherwise, with the first failure as reason."""
    stages = report.get('stages') or []
    oks = {}
    fails = {}
    for s in stages:
        name, status, detail = s.get('stage'), s.get('status'), s.get('detail') or ''
        if status == 'ok':
            oks.setdefault(name, []).append(detail)
        elif status == 'fail':
            fails.setdefault(name, []).append(detail)
    checks = []
    for name in PAYLOAD_STAGES:
        done = oks.get(name, [])
        if name == 'validation':
            ok = any(d.startswith('RECO') for d in done)
        elif name == 'registration':
            ok = any(d.endswith('.eicrecon.edm4eic.root') for d in done)
        else:
            ok = bool(done)
        ok = ok and name not in fails
        checks.append({'check': name, 'ok': ok,
                       'detail': '; '.join(fails.get(name, []))[:300]})
    rc = report.get('payload_exit_code')
    checks.append({'check': 'payload_exit', 'ok': rc == 0, 'detail': f'exit {rc}'})
    requested = report.get('requested_events')
    produced = report.get('events_processed')
    checks.append({'check': 'events',
                   'ok': (requested is not None and produced == requested),
                   'detail': f'{produced} produced of {requested} requested'})
    dids = report.get('dids') or []
    available = _did_available(dids)
    checks.append({'check': 'output_available',
                   'ok': available if available is not None else None,
                   'detail': (', '.join(dids)[:300] if dids else 'no DID registered')
                             + ('' if available is not None else ' (not verified)')})
    return checks, _verdict(checks)


def _verdict(checks):
    """Healthy when no check failed, degraded with the first failure."""
    failed = [c for c in checks if c['ok'] is False]
    if failed:
        return {'state': 'degraded',
                'reason': f"{failed[0]['check']}: {failed[0]['detail'] or 'failed'}"}
    return {'state': 'healthy', 'reason': 'all checks passed'}


def es_verdict(es, credited, offered):
    """The checklist verdict of an Event Service canary: (checks, verdict)
    from the harness summary the job report carries under ``es`` (swf-monitor
    scripts/evgen_job_dispatcher.py, run_event_service), PanDA's credited
    events for the job and the events the canary offered. The harness ended
    cleanly, no unit failed, every close stands registered, the closes hold
    every event offered, PanDA credited every one, and the closes' files are
    available in the catalog."""
    closes = es.get('closes') or []
    registered = [c for c in closes if c.get('outcome') == 'registered']
    closed = sum(int(c.get('events') or 0) for c in registered)
    done, failed = es.get('done_count'), es.get('failed_count')
    rc = es.get('harness_rc')
    checks = [
        {'check': 'harness', 'ok': rc == 0, 'detail': f'exit {rc}'},
        {'check': 'units', 'ok': bool(done) and failed == 0,
         'detail': f'{done} done, {failed} failed'},
        {'check': 'closes', 'ok': bool(closes) and len(registered) == len(closes),
         'detail': f'{len(registered)} of {len(closes)} registered'},
        {'check': 'events_closed', 'ok': closed == offered,
         'detail': f'{closed} closed of {offered} offered'},
        {'check': 'events_credited', 'ok': credited == offered,
         'detail': f'{credited} credited of {offered} offered'},
    ]
    dids = [c['did'] for c in registered if c.get('did')]
    available = _did_available(dids)
    checks.append({'check': 'output_available',
                   'ok': available if available is not None else None,
                   'detail': (f'{len(dids)} files' if dids else 'no file registered')
                             + ('' if available is not None else ' (not verified)')})
    return checks, _verdict(checks)


def _collect_es(run_row, job, raw_metadata, data, ProbeRun, counts):
    """Collect a finished Event Service canary: the harness summary in the
    job's metadata and PanDA's credited events become its checks and
    verdict."""
    import json
    try:
        doc = json.loads(raw_metadata) if isinstance(raw_metadata, str) else raw_metadata
    except (TypeError, ValueError) as e:
        doc, note = None, f'job metadata is not JSON: {e}'
    else:
        note = 'job metadata carries no harness summary'
    es = (doc or {}).get('es') if isinstance(doc, dict) else None
    if not isinstance(es, dict):
        run_row.status = ProbeRun.Status.FINISHED
        data['report'] = 'missing'
        data['collect_note'] = note
        logger.error('ES canary: task %s job %s finished but %s',
                     run_row.jeditaskid, job['pandaid'], note)
        counts['finished'] += 1
    else:
        offered = int(data['es_events'])
        credited = int(job.get('nevents') or 0)
        checks, verdict = es_verdict(es, credited, offered)
        registered = [c for c in es.get('closes') or [] if c.get('outcome') == 'registered']
        data.update({
            'report': 'collected',
            'payload_version': doc.get('payload_version') or '',
            'events_processed': credited,
            'requested_events': offered,
            'es': {k: es.get(k) for k in ('slots', 'wall_s', 'harness_rc', 'done_count',
                                          'failed_count', 'untaken_at_deadline')},
            'closes': len(es.get('closes') or []),
            'dids': [c['did'] for c in registered if c.get('did')],
            'checks': checks,
            'verdict': verdict,
        })
        run_row.status = ProbeRun.Status.COLLECTED
        counts['collected'] += 1
    run_row.data = data
    run_row.save(update_fields=['status', 'data', 'modified_at'])


def _collect_payload(run_row, job, raw_metadata, data, ProbeRun, counts):
    """Collect a finished payload canary: the payload report from the
    job's metadata becomes the run's checks and verdict."""
    report, reason = _landing_report(raw_metadata)
    if report is None or report.get('kind') != 'payload':
        run_row.status = ProbeRun.Status.FINISHED
        data['report'] = 'missing'
        data['collect_note'] = reason or 'job metadata carries no payload report'
        logger.error('payload canary: task %s job %s finished but %s',
                     run_row.jeditaskid, job['pandaid'], data['collect_note'])
        counts['finished'] += 1
    else:
        checks, verdict = payload_verdict(report)
        if isinstance(report.get('fatal'), dict):
            data['fatal'] = report['fatal']
        memory = _payload_memory(raw_metadata)
        if memory:
            data['memory'] = memory
        data.update({
            'report': 'collected',
            'payload_version': report.get('payload_version') or '',
            'payload_exit_code': report.get('payload_exit_code'),
            'events_processed': report.get('events_processed'),
            'requested_events': report.get('requested_events'),
            'stages': [(s.get('stage'), s.get('status')) for s in report.get('stages') or []],
            'dids': report.get('dids') or [],
            'metadata': report.get('metadata'),
            'checks': checks,
            'verdict': verdict,
        })
        run_row.status = ProbeRun.Status.COLLECTED
        counts['collected'] += 1
    run_row.data = data
    run_row.save(update_fields=['status', 'data', 'modified_at'])


def campaign_container(campaign, rows):
    """The container of the campaign's newest Standard Production
    configuration, as (image, configuration name): of the configurations
    named "<release> Standard Production...", the highest release, the plain
    configuration before its variants. ('', '') when the campaign has none."""
    import re

    found = []
    for row in rows:
        name = str(row.get('name') or '')
        match = re.match(r'(\d+(?:\.\d+)+) Standard Production', name)
        if (match and (match.group(1) + '.').startswith(campaign + '.')
                and row.get('container_image')):
            release = tuple(int(x) for x in match.group(1).split('.'))
            found.append((release, -len(name), row['container_image'], name))
    return max(found)[2:] if found else ('', '')


def resolve_probe_container():
    """The current campaign's production container as PCS records it:
    the campaign from the campaign status API's cheap form (the full
    status took 26 s on 2026-12-24, past the timeout here, and every probe
    from 12-22 ran the fallback), the container from that campaign's newest
    Standard Production configuration. Returns (image, note); image is ''
    when the lookup fails, with the reason in the note, and the submit
    script's fallback then applies. Never raises."""
    import json
    import re
    import ssl
    import urllib.request

    base = (os.environ.get('SWF_MONITOR_URL') or '').rstrip('/')
    if not base:
        return '', 'SWF_MONITOR_URL not set; submit script fallback'
    ctx = ssl.create_default_context()
    if base.startswith('https://localhost'):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    def _get(path):
        with urllib.request.urlopen(base + path, context=ctx, timeout=20) as r:
            return json.load(r)

    try:
        targets = _get('/pcs/api/campaigns/status/?targets_only=1').get('targets') or []
        campaign = max((str(t) for t in targets), default='',
                       key=lambda name: [int(x) for x in re.findall(r'\d+', name)])
        if not campaign:
            return '', 'no current campaign in the status API; fallback'
        rows = _get('/pcs/api/prod-configs/?search='
                    + urllib.request.quote(f'{campaign} Standard Production'))
        rows = rows if isinstance(rows, list) else rows.get('results') or []
        image, name = campaign_container(campaign, rows)
        if image:
            return image, f'{name} (PCS)'
        return '', f'no Standard Production config with a container for {campaign}; fallback'
    except Exception as e:                                      # noqa: BLE001
        logger.warning('probe container lookup failed: %s', e)
        return '', f'PCS lookup failed ({type(e).__name__}); fallback'


JOB_COLUMNS = (
    'pandaid', 'jeditaskid', 'jobstatus', 'computingsite', 'destinationsite',
    'modificationhost', 'creationtime', 'starttime', 'endtime', 'attemptnr',
    'exeerrorcode', 'exeerrordiag', 'piloterrorcode', 'piloterrordiag',
    'taskbuffererrorcode', 'taskbuffererrordiag',
    'ddmerrorcode', 'ddmerrordiag', 'transexitcode', 'jobmetrics',
    'maxrss', 'maxpss', 'minramcount', 'nevents',
)
TERMINAL_JOB_STATES = ('finished', 'failed', 'cancelled', 'closed')
FAILED_TASK_STATES = ('failed', 'aborted', 'broken', 'exhausted')
DONE_TASK_STATES = ('done', 'finished')


def _panda_probe_rows(dsn, task_ids):
    """The PanDA evidence for the open runs: every job of each task
    (active and archived tables), the task states as fallback, and the
    job metadata of finished jobs, where the pilot delivers the landing
    report (jobReport.json lifted whole into the metatable)."""
    import psycopg
    cols = ', '.join(f'"{c}"' for c in JOB_COLUMNS)
    jobs = {}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            for table in ('jobsactive4', 'jobsarchived4'):
                cur.execute(
                    f'SELECT {cols} FROM "doma_panda"."{table}" '
                    'WHERE "jeditaskid" = ANY(%s)', (task_ids,))
                for row in cur.fetchall():
                    d = dict(zip(JOB_COLUMNS, row))
                    jobs.setdefault(d['jeditaskid'], {})[d['pandaid']] = d
            cur.execute(
                'SELECT "jeditaskid", "status" FROM "doma_panda"."jedi_tasks" '
                'WHERE "jeditaskid" = ANY(%s)', (task_ids,))
            tasks = dict(cur.fetchall())
            finished = [pid for per in jobs.values()
                        for pid, j in per.items()
                        if j['jobstatus'] == 'finished']
            metadata = {}
            if finished:
                cur.execute(
                    'SELECT "pandaid", "metadata" FROM "doma_panda"."metatable" '
                    'WHERE "pandaid" = ANY(%s)', (finished,))
                metadata = dict(cur.fetchall())
    return jobs, tasks, metadata


def _utc(dt):
    """PanDA timestamps are naive UTC; return ISO 8601 with the zone."""
    from datetime import timezone as dt_timezone
    if dt is None:
        return None
    return dt.replace(tzinfo=dt_timezone.utc).isoformat()


STARTED_JOB_STATES = ('running', 'holding', 'transferring', 'merging',
                      'finished', 'failed', 'cancelled', 'closed')


def _job_facts(job, queue):
    """What the run records about its job: where it landed, when it
    waited and ran, and every non-zero error component. A start is
    taken only from a job that has run: PanDA stamps ``starttime`` when
    a push-mode job is handed to its worker (``starting``) and again
    when the pilot reports ``running``, so the first stamp is the
    dispatch, not the site's start. The node likewise is the job's last
    modifier and names the pilot's host only once the job has run."""
    has_run = job['jobstatus'] in STARTED_JOB_STATES and bool(job['starttime'])
    started = job['starttime'] if has_run else None
    facts = {
        'pandaid': job['pandaid'],
        'job_status': job['jobstatus'],
        'attempt': job['attemptnr'],
        'landed_site': (job['destinationsite']
                        or (queue.site.name if queue.site_id else queue.name)),
        'host': (job['modificationhost'] or '') if has_run else '',
        'created_at': _utc(job['creationtime']),
        'started_at': _utc(started),
        'ended_at': _utc(job['endtime']),
        'wait_s': None,
        'run_s': None,
    }
    if started and job['creationtime']:
        facts['wait_s'] = int((started - job['creationtime']).total_seconds())
    if job['endtime'] and started:
        facts['run_s'] = int((job['endtime'] - started).total_seconds())
    errors = {}
    for component in ('exe', 'pilot', 'taskbuffer'):
        code = job.get(f'{component}errorcode') or 0
        if code:
            errors[component] = {'code': int(code),
                                 'diag': (job.get(f'{component}errordiag')
                                          or '')[:500]}
    facts['errors'] = errors
    # The job's peak memory as the pilot measured it (kB in the record)
    # and its request (MB): what a memory reproduction is read against
    # (swf-epicprod SEGFAULT_DIAGNOSIS.md, Memory kills).
    for column, field in (('maxrss', 'maxrss_mb'), ('maxpss', 'maxpss_mb')):
        if job.get(column):
            facts[field] = round(int(job[column]) / 1024)
    if job.get('minramcount'):
        facts['request_mb'] = int(job['minramcount'])
    return facts


# The memory figures of a stage's prmon summary in the payload report
# (swf-epicprod payload_report.py, prmon_summary) a run keeps.
PAYLOAD_MEMORY_FIELDS = ('rss_max_kb', 'pss_max_kb', 'vmem_max_kb', 'wall_s', 'trend')


def _payload_memory(raw):
    """Per stage, the memory the payload's own report measured: the
    prmon peaks and the memory trend of each stage, from the payload
    report the job report carries under ``payload``. {} when the
    metadata carries none."""
    import json
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    prmon = ((doc or {}).get('payload') or {}).get('prmon') if isinstance(doc, dict) else None
    if not isinstance(prmon, dict):
        return {}
    out = {}
    for stage, rec in prmon.items():
        if isinstance(rec, dict):
            kept = {k: rec[k] for k in PAYLOAD_MEMORY_FIELDS if k in rec}
            if kept:
                out[stage] = kept
    return out


def _landing_report(raw):
    """The landing report inside a job's metadata, else None with the
    reason. The pilot ships jobReport.json as the job metadata; the
    runner's canary mode puts the report under its ``canary`` key."""
    import json
    if not raw:
        return None, 'no job metadata'
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as e:
        return None, f'job metadata is not JSON: {e}'
    if not isinstance(doc, dict):
        return None, 'job metadata is not an object'
    report = doc.get('canary')
    if not isinstance(report, dict):
        return None, 'job metadata carries no canary report'
    return report, ''


def collect_run_outcomes():
    """Bring every open probe run up to date from PanDA and collect the
    landing report of every finished one into the store.

    Open runs are the submitted ones and the finished ones whose report
    has not been collected. For each, the run's job supplies the landed
    site and host, the creation-to-start wait, the run time, and the
    error components; a job that has started but not ended records its
    wait and stays submitted. A finished job's metadata carries the
    landing report, which is ingested (source probe, site as landed)
    and the run becomes ``collected``; a finished job without a report
    is an error and the run stays ``finished`` with the reason. A failed
    job fails the run with its errors. A task with no job record falls
    back to the task state. Reads PanDA through CANARY_PANDA_DSN, as
    the assessor's panda source does. Every failure is recorded on its
    run and logged; nothing raises past the loop. Returns the counts.
    """
    from canary.config import PANDA_DSN
    from canary.store.ingest import IngestError, ingest_report
    from canary.store.models import ProbeRun

    counts = {'open': 0, 'started': 0, 'collected': 0, 'finished': 0,
              'failed': 0, 'errors': 0}
    candidates = ProbeRun.objects.filter(
        jeditaskid__isnull=False,
        status__in=(ProbeRun.Status.SUBMITTED, ProbeRun.Status.FINISHED),
    ).select_related('queue', 'queue__site')
    open_runs = [r for r in candidates
                 if r.status == ProbeRun.Status.SUBMITTED
                 or not ((r.data or {}).get('report_id')
                         or (r.data or {}).get('report') == 'missing')]
    counts['open'] = len(open_runs)
    if not open_runs:
        return counts
    if not PANDA_DSN:
        logger.error('probe collection: CANARY_PANDA_DSN is not set; '
                     '%d open runs left as they are', len(open_runs))
        counts['errors'] = len(open_runs)
        return counts
    ids = sorted({r.jeditaskid for r in open_runs})
    try:
        jobs, tasks, metadata = _panda_probe_rows(PANDA_DSN, ids)
    except Exception as e:  # noqa: BLE001 - surfaced, never raised past here
        logger.error('probe collection: PanDA query failed for %d open '
                     'runs: %s', len(open_runs), e)
        counts['errors'] = len(open_runs)
        return counts

    for run_row in open_runs:
        try:
            _collect_one(run_row, jobs, tasks, metadata, ingest_report,
                         IngestError, ProbeRun, counts)
        except Exception as e:  # noqa: BLE001 - one bad run never stops the rest
            logger.error('probe collection: run %s (task %s) failed: %s',
                         run_row.id, run_row.jeditaskid, e, exc_info=True)
            run_row.data = dict(run_row.data or {}, collect_error=str(e)[:500])
            run_row.save(update_fields=['data', 'modified_at'])
            counts['errors'] += 1
    return counts


def _collect_one(run_row, jobs, tasks, metadata, ingest_report, IngestError,
                 ProbeRun, counts):
    data = dict(run_row.data or {})
    task_state = str(tasks.get(run_row.jeditaskid) or '')
    per_task = jobs.get(run_row.jeditaskid) or {}
    job = max(per_task.values(), key=lambda j: j['pandaid']) if per_task else None

    if job is None:
        # No job record yet, or none any more: the task state decides.
        if task_state in FAILED_TASK_STATES:
            run_row.status = ProbeRun.Status.FAILED
            counts['failed'] += 1
        elif task_state in DONE_TASK_STATES:
            run_row.status = ProbeRun.Status.FINISHED
            data['report'] = 'missing'
            logger.error('probe collection: task %s is %s but has no job '
                         'record; no report to collect',
                         run_row.jeditaskid, task_state)
            counts['finished'] += 1
        else:
            return
        data['task_status'] = task_state
        data['collect_note'] = 'no job record'
        run_row.data = data
        run_row.save(update_fields=['status', 'data', 'modified_at'])
        return

    already_started = bool(data.get('started_at'))
    data.update(_job_facts(job, run_row.queue))
    # Keep observed payload failure separate from the pilot's final exit.
    # A signal handler can hang until the pilot kills the job at maxtime.
    digest = _digest(job.get('jobmetrics'))
    if digest.get('fatal_signal') in ('6', '7', '8', '11'):
        data['fatal'] = {
            'signal': int(digest['fatal_signal']),
            'stage': digest.get('fatal_stage', ''),
            'terminated': digest.get('fatal_stalled') == '1',
            'source': 'job_digest',
        }
    # When PanDA was last read for this run: what a page may call fresh.
    data['observed_at'] = _utc(datetime.utcnow())
    if task_state:
        data['task_status'] = task_state
    if job['jobstatus'] not in TERMINAL_JOB_STATES:
        if data.get('started_at') and not already_started:
            counts['started'] += 1
        run_row.data = data
        run_row.save(update_fields=['data', 'modified_at'])
        return

    if job['jobstatus'] == 'finished':
        if data.get('kind') == 'payload' and data.get('es_events'):
            _collect_es(run_row, job, metadata.get(job['pandaid']),
                        data, ProbeRun, counts)
            return
        if data.get('kind') == 'payload':
            _collect_payload(run_row, job, metadata.get(job['pandaid']),
                             data, ProbeRun, counts)
            return
        report, reason = _landing_report(metadata.get(job['pandaid']))
        if report is None:
            run_row.status = ProbeRun.Status.FINISHED
            data['report'] = 'missing'
            data['collect_note'] = reason
            logger.error('probe collection: task %s job %s finished but %s',
                         run_row.jeditaskid, job['pandaid'], reason)
            counts['finished'] += 1
        else:
            try:
                summary = ingest_report(report, site_name=data['landed_site'],
                                        queue_name=run_row.queue.name,
                                        source='probe')
            except IngestError as e:
                run_row.status = ProbeRun.Status.FINISHED
                data['report'] = 'rejected'
                data['collect_note'] = str(e)[:500]
                logger.error('probe collection: task %s job %s report '
                             'rejected: %s', run_row.jeditaskid,
                             job['pandaid'], e)
                counts['errors'] += 1
            else:
                run_row.status = ProbeRun.Status.COLLECTED
                data['report'] = 'collected'
                data['report_id'] = summary['report_id']
                data['fingerprint'] = summary['environment']
                data['kit_exit_code'] = report.get('kit_exit_code')
                fp = report.get('fingerprint') or {}
                data['cvmfs'] = {repo: bool((v or {}).get('reachable'))
                                 for repo, v in (fp.get('cvmfs') or {}).items()}
                data['gpu'] = bool((fp.get('gpu') or {}).get('present'))
                counts['collected'] += 1
    elif data.get('kind') == 'payload' and _payload_ran(job):
        # The job failed after the payload had run to its exit (a stage-out
        # or registration failure, DDM 200 on npps0 2026-09-11): the payload
        # digest in the job metrics is the outcome, and a reproduction's
        # verdict is that exit code (SEGFAULT_DIAGNOSIS.md, Reproduction).
        _collect_payload_from_digest(run_row, job, data, ProbeRun, counts)
        return
    else:
        run_row.status = ProbeRun.Status.FAILED
        counts['failed'] += 1
    run_row.data = data
    run_row.save(update_fields=['status', 'data', 'modified_at'])


def _digest(jobmetrics):
    """The payload digest the pilot carries in the job metrics string
    (EPICPROD_PAYLOAD.md, the report), by field: the short names written
    now and the long names of older jobs read alike (swf-epicprod
    payload/metric_keys.py)."""
    from swf_epicprod.payload.metric_keys import parse
    return parse(str(jobmetrics or ''))


# Pilot errors raised after the payload has exited: the stage-out of the
# job's outputs and log (1137, "Failed to stage-out file", GREX n388
# 2026-09-13). The payload's own exit in the digest is the outcome then.
PILOT_ERRORS_AFTER_PAYLOAD = {1137}


def _payload_ran(job):
    """True when a failed job's digest says the payload ran to an exit and
    the executor reported no error and the pilot none of its own before
    the payload's end (a stage-out error comes after it): the failure
    came after the payload."""
    digest = _digest(job.get('jobmetrics'))
    pilot_error = int(job.get('piloterrorcode') or 0)
    return (digest.get('exit', '') != ''
            and not int(job.get('exeerrorcode') or 0)
            and (not pilot_error or pilot_error in PILOT_ERRORS_AFTER_PAYLOAD))


def _collect_payload_from_digest(run_row, job, data, ProbeRun, counts):
    """Collect a failed payload canary from the job digest: the exit code
    and the stage it reached, with the job's own failure as the note. The
    full report is not in the metatable, which the pilot writes for
    finished jobs only."""
    digest = _digest(job.get('jobmetrics'))
    try:
        rc = int(digest.get('exit'))
    except (TypeError, ValueError):
        rc = None
    after = (f"ddm {job.get('ddmerrorcode')}: {job.get('ddmerrordiag') or ''}"[:300]
             if int(job.get('ddmerrorcode') or 0) else 'the job failed after the payload')
    checks = [{'check': 'payload_exit', 'ok': rc == 0, 'detail': f'exit {rc}'}]
    verdict = ({'state': 'degraded', 'reason': f'payload_exit: exit {rc}'} if rc != 0
               else {'state': 'degraded', 'reason': after})
    data.update({
        'report': 'digest',
        'payload_version': digest.get('version', ''),
        'payload_exit_code': rc,
        'payload_stage': digest.get('stage', ''),
        'events_processed': int(digest['events']) if digest.get('events', '').isdigit() else None,
        'checks': checks,
        'verdict': verdict,
        'collect_note': f'payload outcome from the job digest; {after}',
    })
    run_row.status = ProbeRun.Status.COLLECTED
    counts['collected'] += 1
    run_row.data = data
    run_row.save(update_fields=['status', 'data', 'modified_at'])
