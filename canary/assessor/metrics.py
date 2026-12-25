"""Per-queue metric computation from accounting job rows.

Pure functions: rows in, metrics out. A job row carries at least
computingsite, creationtime, starttime, and jobstatus; timestamps are
datetimes or ISO strings. Queues below the statistics threshold keep
their entry with null percentiles and low_stats set — quiet queues are
probe targets and must stay visible. Waiting canary probes (computingsite,
creationtime) give each queue's oldest unstarted probe, in hours at the
window's end. The end of a queue's latest finished job is its proof that
the site runs work (policy/engine.py, stand_failing).
"""
import logging
from datetime import datetime, timezone

from ..queue_names import is_test_queue

logger = logging.getLogger('canary.assessor.metrics')

REQUIRED_FIELDS = ('computingsite', 'creationtime', 'starttime', 'jobstatus')


def _dt(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _percentile(sorted_values, fraction):
    """Nearest-rank percentile on a sorted list."""
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1,
              max(0, round(fraction * (len(sorted_values) - 1))))
    return sorted_values[idx]


def _probe_waits(waiting_probes, window_end):
    """{queue: (count, oldest wait in hours)} for unstarted canary probes.
    Returns the map and the number of malformed rows. PanDA's naive
    timestamps are UTC."""
    waits, malformed = {}, 0
    for row in waiting_probes:
        site = row.get('computingsite')
        try:
            created = _dt(row.get('creationtime'))
        except (ValueError, TypeError) as e:
            logger.error("bad probe creationtime for %s: %s", site, e)
            created = None
        if not site or created is None:
            malformed += 1
            continue
        if is_test_queue(site):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        hours = max(0.0, (window_end - created).total_seconds() / 3600.0)
        n, oldest = waits.get(site, (0, 0.0))
        waits[site] = (n + 1, max(oldest, hours))
    return waits, malformed


def compute_queue_metrics(rows, window_start, window_end, min_jobs=50,
                          waiting_probes=()):
    """Compute per-queue metrics over the window. Returns a list of
    dicts sorted by descending job count. Malformed rows are counted
    and reported in the result, never silently dropped. A queue with
    waiting probes and no ended job still gets its entry."""
    window_hours = (window_end - window_start).total_seconds() / 3600.0
    queues = {}
    malformed = 0
    excluded_test_rows = 0
    for row in rows:
        if any(f not in row for f in ('computingsite', 'jobstatus')):
            malformed += 1
            continue
        if is_test_queue(row['computingsite']):
            excluded_test_rows += 1
            continue
        q = queues.setdefault(row['computingsite'], {
            'finished': 0, 'failed': 0, 'other': 0, 'waits': [],
            'last_finished': None})
        status = row['jobstatus']
        if status in ('finished', 'failed'):
            q[status] += 1
        else:
            q['other'] += 1
        try:
            created, started = _dt(row.get('creationtime')), _dt(row.get('starttime'))
            ended = _dt(row.get('endtime')) if status == 'finished' else None
        except (ValueError, TypeError) as e:
            logger.error("bad timestamp in row for %s: %s",
                         row['computingsite'], e)
            malformed += 1
            continue
        if created and started and started >= created:
            q['waits'].append((started - created).total_seconds())
        if ended:
            if ended.tzinfo is None:
                ended = ended.replace(tzinfo=timezone.utc)
            q['last_finished'] = max(ended, q['last_finished'] or ended)

    probe_waits, bad_probes = _probe_waits(waiting_probes, window_end)
    malformed += bad_probes
    for name in probe_waits:
        queues.setdefault(name, {'finished': 0, 'failed': 0, 'other': 0,
                                 'waits': [], 'last_finished': None})

    results = []
    for name, q in queues.items():
        probes_waiting, probe_wait_h = probe_waits.get(name, (0, None))
        njobs = q['finished'] + q['failed']
        waits = sorted(q['waits'])
        low_stats = njobs < min_jobs
        entry = {
            'queue': name,
            'njobs': njobs,
            'finished': q['finished'],
            'failed': q['failed'],
            'other_status': q['other'],
            'low_stats': low_stats,
            'wait_median_s': None if low_stats else _percentile(waits, 0.5),
            'wait_p90_s': None if low_stats else _percentile(waits, 0.9),
            'failure_rate': (None if njobs == 0
                             else round(q['failed'] / njobs, 4)),
            'finished_per_hour': (round(q['finished'] / window_hours, 3)
                                  if window_hours > 0 else None),
            'last_finished_at': (q['last_finished'].isoformat()
                                 if q['last_finished'] else None),
            'probes_waiting': probes_waiting,
            'probe_oldest_wait_h': (None if probe_wait_h is None
                                    else round(probe_wait_h, 1)),
        }
        results.append(entry)
    results.sort(key=lambda e: -e['njobs'])
    if malformed:
        logger.error("%d malformed rows skipped", malformed)
    if excluded_test_rows:
        logger.info("%d rows from test-named queues excluded",
                    excluded_test_rows)
    return {'queues': results, 'malformed_rows': malformed,
            'excluded_test_rows': excluded_test_rows,
            'window_start': window_start.isoformat(),
            'window_end': window_end.isoformat(),
            'min_jobs': min_jobs}
