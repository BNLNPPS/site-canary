"""Policy evaluation: pure verdict decision, and its application to
the store.

decide() is a pure function — evidence and policy in, verdict and its
exact reason out — so any verdict can be recomputed and rechecked.
apply() records verdicts and updates queue status to the current
verdict unless the status is manually pinned.
"""
import logging
from datetime import datetime

from .loader import OPS

logger = logging.getLogger('canary.policy.engine')

def decide(policy, evidence):
    """Decide one queue's verdict from its passive evidence.

    evidence: dict with sample_age_hours (None if no sample), njobs,
    failure_rate, wait_median_s, wait_p90_s, low_stats, probe_wait_h
    (the oldest unstarted canary probe, None if none waits).
    Returns (verdict, reason) with reason stating the rule exactly.
    A probe unstarted past probe_wait_max_hours fails the queue whatever
    its ended jobs say: the site is not starting work.
    """
    max_age = policy['evidence']['sample_max_age_hours']
    if evidence.get('sample_age_hours') is None:
        return 'unknown', 'no passive sample'
    if evidence['sample_age_hours'] > max_age:
        return 'unknown', (f'sample age {evidence["sample_age_hours"]:.1f}h '
                           f'exceeds {max_age}h')
    probe_bar = policy['evidence']['probe_wait_max_hours']
    probe_wait = evidence.get('probe_wait_h')
    if probe_wait is not None and probe_wait > probe_bar:
        return 'failing', (f'canary probe unstarted {probe_wait:.1f}h, '
                           f'past {probe_bar}h')
    if evidence.get('low_stats') or (
            evidence.get('njobs', 0) < policy['evidence']['min_jobs']):
        return 'insufficient', (f'{evidence.get("njobs", 0)} jobs below '
                                f'min_jobs {policy["evidence"]["min_jobs"]}')
    for rule in policy['verdicts']:
        cond = rule['when']
        value = evidence.get(cond['field'])
        if value is None:
            continue
        if OPS[cond['op']](value, cond['value']):
            return rule['verdict'], f'{cond["text"]} (value {value})'
    return 'unknown', 'no rule matched'


def stand_failing(verdict, reason, evidence):
    """A failing queue stays failing until a job finishes there.

    Evidence that expires is not recovery: a waiting probe that PanDA closes,
    a window that empties or one that still holds the jobs from before the
    stop would each clear a dead site (UM_GREX_PanDA_1, 2026-12-25: its probe
    expired unstarted, the queue read insufficient, and the pressure front
    moved 50,000 jobs to it). ``failing_judged_at`` is when the queue was last
    judged failing on evidence, None when its last judged verdict was another;
    ``last_finished_at`` the end of its latest finished job, canaries
    included. A queue that was never failing is untouched, however quiet.
    Pure; returns (verdict, reason).
    """
    judged = evidence.get('failing_judged_at')
    if verdict == 'failing' or not judged:
        return verdict, reason
    finished = evidence.get('last_finished_at')
    if finished and datetime.fromisoformat(finished) > datetime.fromisoformat(judged):
        return verdict, reason
    return 'failing', (f'failing at {judged[:16]}Z and no job has finished '
                       f'there since ({reason})')


def _failing_judged_at(queue):
    """When the queue was last judged failing on evidence, if its latest
    judged verdict is failing; verdicts that could not judge and those of a
    declared downtime are passed over."""
    from django.db.models import Q

    from ..store.models import Verdict
    row = (Verdict.objects.filter(queue=queue, verdict__in=('healthy', 'degraded', 'failing'))
           .filter(Q(evidence__declared='') | Q(evidence__declared__isnull=True))
           .order_by('-created_at').first())
    if row is None or row.verdict != 'failing':
        return None
    return row.evidence.get('failing_judged_at') or _utc(row.created_at)


def _utc(when):
    from datetime import timezone
    return when.astimezone(timezone.utc).isoformat()


def apply(policy, write=False):
    """Evaluate every queue; optionally record verdicts and apply
    transitions. Returns the per-queue results."""
    from django.utils import timezone

    from ..store.models import PassiveSample, Queue, StatusChange, Verdict

    now = timezone.now()
    latest = {}
    for sample in PassiveSample.objects.order_by('queue_id', '-window_end'):
        latest.setdefault(sample.queue_id, sample)

    queues = list(Queue.objects.exclude(name__icontains='test').order_by('name'))
    # A declared downtime is not evidence about the queue: the status
    # does not move on a rule in force or a sample that overlaps one
    # (canary/declared.py).
    from ..declared import declared_info, hold_reason
    declared = declared_info([q.name for q in queues], now)

    results = []
    for queue in queues:
        sample = latest.get(queue.id)
        evidence = {
            'sample_id': str(sample.id) if sample else None,
            'sample_age_hours': (
                (now - sample.window_end).total_seconds() / 3600.0
                if sample else None),
            'njobs': sample.njobs if sample else 0,
            'failure_rate': sample.failure_rate if sample else None,
            'wait_median_s': sample.wait_median_s if sample else None,
            'wait_p90_s': sample.wait_p90_s if sample else None,
            'low_stats': bool(sample and sample.metrics.get('low_stats')),
            'probe_wait_h': (sample.metrics.get('probe_oldest_wait_h')
                             if sample else None),
        }
        evidence['last_finished_at'] = (
            sample.metrics.get('last_finished_at') if sample else None)
        verdict, reason = decide(policy, evidence)
        if verdict == 'failing':
            evidence['failing_judged_at'] = _utc(sample.window_end)
        else:
            evidence['failing_judged_at'] = _failing_judged_at(queue)
            verdict, reason = stand_failing(verdict, reason, evidence)

        pinned = bool(queue.data.get('manual_pin'))
        held = hold_reason(declared.get(queue.name),
                           sample.window_start if sample else None,
                           sample.window_end if sample else None)
        evidence['declared'] = held
        if pinned:
            new_status = queue.status
            blocked = 'status manually pinned'
        elif held:
            new_status = queue.status
            blocked = held
        else:
            new_status = verdict
            blocked = ''

        result = {
            'queue': queue.name, 'verdict': verdict, 'reason': reason,
            'status_before': queue.status, 'status_after': new_status,
            'transition': new_status != queue.status,
            'blocked': blocked if new_status == queue.status else '',
            'declared': held,
        }
        results.append(result)

        if write:
            row = Verdict.objects.create(
                queue=queue, verdict=verdict,
                policy_name=policy['policy'],
                policy_version=policy['version'],
                evidence={**evidence, 'rule': reason,
                          'pinned': pinned, 'blocked': blocked})
            if new_status != queue.status:
                StatusChange.objects.create(
                    queue=queue, old_status=queue.status,
                    new_status=new_status, actor='policy', verdict=row,
                    reason=f'policy {policy["policy"]}/'
                           f'{policy["version"]}: {reason}')
                queue.status = new_status
                queue.save()
                logger.info("%s: %s -> %s (%s)", queue.name,
                            result['status_before'], new_status, reason)
    return results
