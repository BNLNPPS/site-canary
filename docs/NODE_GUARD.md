# Node guard

The black hole guard at node level: a node that takes jobs and kills
them fast is found from the job record, recorded in the node map,
announced, and kept from taking more work. This document is the plan of
record for the guard; the design record is [DESIGN.md](DESIGN.md)
(Burn-through protection, Identity is horizontal) and the built spine
is [IMPLEMENTATION.md](IMPLEMENTATION.md).

## Definitions

- **Cycle**: one run of the guard, every five minutes (cron `4-59/5`,
  the production-operations agent's `node_guard_cycle` doer): it reads
  the window, judges every node, writes the record, publishes the
  exclusion document, and leaves one `node_guard_cycle` action and the
  cached product the page shows. "The last cycle" is the most recent
  run; "since 08:44 ET" means since that run.
- **Window**: the sliding span of terminal jobs a cycle judges,
  `window_h` hours back (4).
- **Trip**: a cycle's verdict that a node is a black hole.
- **Black hole**: the record's status for a tripped node, latched
  for `expiry_h` (24 h), then **half open**: one job may land.
- **Exclusion document**: the JSON a cycle publishes (Actuation): the
  black holes, the mode, and a validity of twenty minutes.

## The problem it answers

A black hole node fails every job it takes within minutes, and a batch
system keeps landing pilots on it because a pilot that exits fast
leaves the slot free. Inside a queue that is otherwise healthy the
damage is invisible to a queue-level verdict until it is large: the
production crash record holds one node at a small site that killed 187
of 252 jobs, five nodes at a large site that killed 20,000 jobs of one
task over three days, and one cloud node that killed 144 jobs in an
hour and then recovered (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md,
findings f-5, f-6, f-7, f-9). The retry budget of every job the node
touches is consumed; the task drains. The queue-level fast detectors of
the pressure front (burn-through, the failure window) answer a queue
that is sick as a whole and would stop feeding a healthy queue to
stop one node. The guard is the node-level instrument.

## Identity

The map's node identity is the fingerprint, which probe and payload
canary landings carry (DESIGN.md, Identity is horizontal). A production
job carries no fingerprint yet; its record names the batch host that
ran it (`modificationhost`, the slot prefix stripped) and the queue.
That host name is what a submit description excludes, so it is the
identity the guard keys on: a node is `(queue, host)`. The host name is
kept as the job record gives it; a bare name is distinct within its
queue and never compared across queues. When a landing has
fingerprinted the host, the node record links to that NodeEnvironment,
and the fingerprint joins the published exclusion so a carrier can
match on either.

## The detector

Every five minutes, over a sliding window of the terminal production
jobs (finished and failed) per queue, grouped by host. Jobs that ended
under a declared downtime of their queue, or within the ten minutes
the pilot's cached queuedata lags a rule's expiration, are set aside
before judgment and counted on the cycle record and the page (the
platform's declared record from CRIC, swf-epicprod
CONTINUOUS_PRODUCTION.md, Declared downtime): a node is not a black
hole for a downtime's deaths.

The registration failures of a dead write door are set aside the same
way, from the storage door canary's own record of when a door was down
([STORAGE_DOORS.md](STORAGE_DOORS.md)): a door that takes nothing kills
every node's jobs at the same point in their run, which reads as a
fixed-time kill on each node in turn as the queue recovers around it.
The case that named it: on 2026-09-22, with BNL-XRD's door certificate
expired since 9/20, four Perlmutter nodes were excluded in an hour on
failures that were all `pilot 1305` at registration — the door's, not
theirs. Only a failure of the registration class (`pilot 1305`,
`exe 78`, `trans 78`) inside a recorded down span is set aside, so a
node killing jobs for its own reasons during an outage still reads as
what it is; and a door the canary has not watched has no spans, which
sets nothing aside.

A node trips when all of these hold in the window:

- at least `min_jobs` terminal jobs on the host;
- at least `failed_fraction` of them failed;
- at least `fast_fraction` of the failures were fast: shorter than
  `fast_ratio` of the queue's median finished walltime (the census's
  calibration), so a node that runs jobs to completion and then loses
  them is a different condition;
- the same tasks finish elsewhere on the queue, contemporaneously: at
  least one finished job of a task the host failed, on another host of
  the queue, at or after the host's first failure in the window. The
  finishes are read over the attribution window (`attribution_h`), so
  a task's last finish on each host is known; a finish from before the
  node started failing says nothing about the node. This is the
  attribution: the failures follow the node, not the task and not the
  queue. The case that fixed the timing: on 2026-09-21, with the
  BNL-XRD door dead since the evening before, every Perlmutter node
  failed its jobs at registration in turn, and each tripped on finishes
  of the same tasks from before the door died; 29 shadow trips in a
  day on a queue 92 percent failed. A task that fails on the queue's
  other nodes attributes nothing, whatever it finished there: over the
  other hosts that ran it in the window, at least `min_jobs` of them,
  its failed share host by host averages `failed_fraction` or more
  (the evidence's `tasks_failing_elsewhere`). Each host weighs once,
  since a black hole cycles through jobs far faster than a working
  node and by job count would make its own task look failed
  everywhere; and the queue's bursts count, since one task's jobs
  dying together across the fleet is that task failing everywhere.
  The case that named it: on 2026-10-18 the eAu task 40857 failed 95
  percent of its jobs on every node of BNL_OSG_EPIC_PROD_1 at its
  memory ceiling, thirty nodes at a time, and finished the few that
  fit; fc20359 took five, all killed at twelve minutes, and was
  excluded as a fixed-time kill on those finishes.
- the queue works around it: the other hosts' terminal jobs in the
  window, the queue's bursts set aside, are under `failed_fraction`
  failed (over at least `min_jobs` of them). A node that would trip in
  a queue failing around it is cleared with `queue_failing`, the
  queue's condition, and the queue reads `queue_failing` with its
  failed fraction; the queue's own instruments own it.

A second reading, after the standard one: the **fixed-time kill**. A
node that finished nothing in the window and whose failures all die
at the same time (the 90th percentile of their durations within
`fixed_time_ratio` of the 10th), from `fixed_min_jobs` failures up,
whatever their speed, is a black hole for the work it takes: a memory
ceiling, a slot that kills at its limit. The attribution is the same
(a task it failed finished on another node). The case that named it:
on 2026-09-14 the host voh5 behind BNL_OSG_PanDA_1 took seven jobs of
one task and killed every one at 40 minutes and 2.27 GB while the task
finished 4,996 jobs elsewhere at 2.8 GB; at 40 minutes against the
queue's 17-minute median the deaths were not fast, and seven was under
the floor.

The fixed-time reading sets aside failures at output registration
(payload exit 78, whatever label the pilot gives them): a job that fails
to register has run its whole length, so a task's jobs of one length die
at one time on every node that runs them when registration fails. These
failures still count toward the standard reading and in the evidence
(`registration_failed`). The case that named it: on 2026-10-27 task
41310's ~2 h jobs at UM_GREX_PanDA_1 failed registration to BNL-XRD
intermittently on many hosts, and n348, n377 and n391 were excluded as
fixed-time kills on those failures alone, while the door was up. They
were cleared on Torre's decision.

A third reading, after the fixed-time kill: the **outlier**. A node not
tripped by either reading that fails `outlier_fraction` (0.5) of its jobs
or more, from `outlier_min_failures` (20) failures, at least
`outlier_ratio` (5) times the failed share of its queue's other nodes
(floored at `outlier_floor`, 0.02), whatever the speed of its deaths, its
tasks finishing elsewhere as in the standard reading and its deaths
outside the queue's bursts, is a black hole for a short latch,
`outlier_expiry_h` (2 h) in place of `expiry_h`, since such a node also
finishes work between its bursts. Failures at output registration are set
aside, as in the fixed-time reading. The case that named it: GREX's n388
from 18:00 to 22:00 ET on 2026-10-28 failed 632 jobs and finished 359, at
full length (pilot 1305, "unshare: No space left on device"), while the
other GREX nodes failed about 5%; neither the standard reading (fast
failures) nor the fixed-time kill (nothing finished) could trip it. Over
the seven days to 2026-10-29 (673,124 jobs, `scripts/node-guard-backtest.py`
in swf-monitor) it trips n388 in that burst's two worst windows and four
OSG pool hosts for a few hours each, every one failing about two thirds
of its jobs against 1 to 6% on its queue.

The landing check's declines on an excluded node (exit 80) are set aside
before judgment and counted (`declined`): they are the guard's own action,
and read as the node's failures they would reopen it at its expiry.

A job whose batch worker went away under it is set aside the same way and
counted (`glidein_lost`): the record's taskbuffer error 300, "The worker
was cancelled while the job was running", with no pilot, payload or
transformation code. The glidein was evicted or its reconnect lease
expired; the pilot never reported, so nothing is known of the node's work.
A node that kills its jobs leaves the pilot's or the payload's code (voh5,
2026-09-14: pilot 1305, exit 139). The case that named it: on 2026-11-23,
15 NotreDame hosts behind BNL_OSG_PanDA_1 were excluded on 179 such losses,
their 40-minute "fixed run time" the reconnect lease, while task 42156
finished 9,992 of its 10,000 jobs. They were cleared on Torre's decision.

A failed job whose recorded peak memory exceeds the memory it asked for
(the record's `maxrss` above its `minramcount`) is set aside the same way
and counted (`memory_over`): the task outgrew its request and the batch
system held or killed it there, which is the task's demand, not the node's
work. The task's own memory instruments own it (swf-epicprod
SEGFAULT_DIAGNOSIS.md, memory findings). A node that kills jobs below their
request still reads as what it is (voh5, 2026-09-14: 2.27 GB against a
higher request). The case that named it: on 2026-11-27 the Fir host fc30415
behind BNL_OSG_PanDA_1 was excluded as a fixed-time kill on nine jobs of
task 42182 that Condor held for memory above their 4 GB request, while the
task overran its request on many Fir hosts. It was cleared on Torre's
decision on 2026-12-01.

A job the PanDA server refused a storage token is set aside the same way
and counted (`token_refused`): the payload's exit 90, at the landing, or
91, at upload (swf-epicprod EPICPROD_PAYLOAD.md, item 30). The server
mints the token through CILogon, so the refusal is the same for every
node's jobs. The case that named it: on 2026-12-04 CILogon refused tokens
from 09:30 to 10:20 and from 14:20 to 14:58 ET, and 9,257 jobs failed at
upload across every queue.

A node under the job floor is judged for the fixed-time kill only and
listed only when it trips. A node whose failures are not fast and not
at one time, or whose tasks finish nowhere on the queue or fail on its
other nodes while other nodes finish other work
(`tasks_fail_everywhere`), is not a black hole; the task detector owns
that. Two conditions are the queue's, and
the guard names them rather than exclude for them:

- no other node of the queue finished anything in the attribution
  window (`no_other_node`): node and queue are one thing there, as on
  a cloud pool scaled to one node, and the queue's failure window is
  the instrument;
- more than `storm_nodes` hosts of one queue trip at once
  (`queue_event`): a storm, the queue's condition, handed to the queue
  breaker; the hosts are cleared with that reason and the queue reads
  `queue_event` with the count.
- a burst: more than `storm_nodes` distinct hosts of one queue failing
  inside one `storm_minutes` interval, whatever each host's count. A
  tripped host whose failures fall in the bursts (`failed_fraction` of
  them) is cleared with `queue_event`, its evidence marked `burst`;
  the queue reads `queue_event` and lists its bursts with their host
  counts. A black hole that kills for hours keeps tripping through a
  burst it did not cause, since most of its deaths lie outside it.
  The case that named it: on 2026-09-15 the input file of task 39973
  was refused by the JLab door for four minutes and 443 jobs died on
  412 hosts of BNL_OSG_PanDA_1, one or two each; the three Fir hosts
  with enough slots to pass the fixed-time floor tripped as black
  holes for the queue's event (segfault finding f-13). Under the
  tripped-host cap alone that storm read as three nodes.

A host named in `not_nodes` is a submit host that a job dies on before
it lands (the harvester and the OSG submit host appear as the
modificationhost of such jobs); it is never judged as a node, and its
outcomes are reported beside the queue.

The decision is a pure function over rows (`canary.guard.decide_nodes`)
with the thresholds passed in, so the same evidence gives the same
verdict anywhere and the thresholds are tested as data. The readings
are taken in this order for a host that would trip: its deaths in the
queue's bursts (`queue_event`), the queue failing around it
(`queue_failing`), then the count of tripped hosts against
`storm_nodes` (`queue_event`).

## The record

The node's state lives in the node map (the canary store), the queue
pattern repeated at node level: a `NodeState` per `(queue, host)` with
its status, the verdict that set it and its evidence (the actual site,
jobs, failed, finished, fast failures, how long the failures ran, their
error codes, the tasks failed and where they finished, the most recent
failed jobs, first and last job in the window), the status change with
its actor
(guard or manual), and an expiry. Status vocabulary: `clear`,
`black_hole`, `half_open`, `pinned` (a person's decision, not
overridden). A black hole expires after `expiry_h` into `half_open`:
one job may land; a clean outcome clears, a fast failure reopens for
twice the expiry. A person may clear or pin at any time, on the Node
guard page or, for a session carrying the decision, with swf-monitor
`scripts/node-guard-set.py`.

The record is `canary.store.nodes`: `transition` is the pure rule
(the node's current state and the cycle's reading in, the next state
and the change out; `tests/test_nodes.py`), `apply` runs it over the
store one node per transaction, `set_status` is a person's clear, pin
or hand-opened black hole (no expiry), `current_exclusion` the black
holes as a carrier needs them. Every cycle tells the record every
judged node's verdict and, for every held node the floor did not
reach, its window counts, so a latched or half-open node is revisited
each cycle. A clear node with no record gets none. Each change of the
record is a `node_guard_decision` action; the cycle's own reading of
every judged node is the cached product `node_guard_state`, and a
standing black hole is recorded hourly.

## Modes and settings

SysConfig keys, seeded at their defaults on first read so every knob is
visible on the System page:

| Key | Default | Meaning |
|---|---|---|
| `node_guard.enabled` | false | the global switch |
| `node_guard.mode` | shadow | `shadow`: decide, record, announce and publish what the guard would do, the readers act on nothing; `live`: the published document excludes |
| `node_guard.queues` | [] | the queues judged; empty means every queue with production jobs in the window |
| `node_guard.window_h` | 4 | the judging window |
| `node_guard.attribution_h` | 24 | the look back over which the tasks' finishes on other nodes are read; only finishes at or after the node's first failure attribute |
| `node_guard.min_jobs` | 8 | the job floor per node |
| `node_guard.failed_fraction` | 0.8 | failed share of the node's terminal jobs |
| `node_guard.fast_fraction` | 0.5 | fast share of the node's failures |
| `node_guard.fast_ratio` | 0.5 | fast means shorter than this share of the queue's median finished walltime |
| `node_guard.storm_nodes` | 10 | more tripped hosts than this on one queue, or more hosts than this failing inside one `storm_minutes` interval, is the queue's event |
| `node_guard.storm_minutes` | 5 | the interval of the burst reading |
| `node_guard.fixed_min_jobs` | 5 | the failure floor of the fixed-time kill |
| `node_guard.fixed_time_ratio` | 1.2 | the failures' 90th over 10th percentile duration, at most, for a fixed-time kill |
| `node_guard.outlier_min_failures` | 20 | the failure floor of the outlier reading |
| `node_guard.outlier_fraction` | 0.5 | the outlier's failed share of its jobs, at least |
| `node_guard.outlier_ratio` | 5 | the outlier's failed share over its queue's other nodes', at least |
| `node_guard.outlier_floor` | 0.02 | the floor of the other nodes' failed share in that ratio |
| `node_guard.outlier_expiry_h` | 2 | an outlier's black hole life before half open |
| `node_guard.not_nodes` | the harvester and OSG submit hosts | hosts that are not worker nodes |
| `node_guard.expiry_h` | 24 | a black hole's life before half open |

## What the backtest measured

The decision at these defaults, run over the job record in four-hour
windows stepped by thirty minutes with a 24-hour attribution look
back, against the crash record's node events (swf-epicprod
docs/SEGFAULT_DIAGNOSIS.md, the findings), 2026-09-14:

- f-9, five GREX nodes, 2026-08-04 to 08-07: n389, n390, n391 and
  n392 trip in the first window that holds the event's start and stay
  tripped through it (n389 peaks at 2,070 failures in one window); two
  further GREX nodes of the same days trip for shorter spells.
- f-7, the same nodes on 2026-08-10: n388 and n391 trip at 14:54.
- f-5, warlock12 at BNL_OSG_EPIC_PROD_1, 2026-08-16: trips from the
  first window, its two slots read as one host; two nodes of the
  exclusion list's ComputeCanada-Fir family trip beside it.
- f-8, the August storm at BNL_OSG_EPIC_PROD_1 (316 hosts in one
  window) and the Perlmutter storm of 2026-08-20 (123 hosts): read as
  the queue's event, no node tripped.
- f-6, one Google node on 2026-08-18: not tripped, `no_other_node`;
  the pool had one node that day, and the queue's failure window (139
  outcomes, 95% failed) is the instrument that trips.

The fast ratio is 0.5 because f-5's kills came at 35.5 minutes, 0.32
of the queue's median finished walltime, and f-9's at 14 to 16
minutes, 0.15; the attribution looks back a day because f-6's node
had no other node finishing in its hour.

In shadow mode a tripped node reads `would_exclude`; in live mode
`excluded`. Both are recorded the same way; only actuation differs.

## Actuation

Defensive and reversible, by what the production system controls.
Everything acts through one document, the published exclusion: every
cycle the guard is on, the record's black holes go out as JSON
(`queue`, `host`, `site`, `fingerprint` when known, `since`, `until`,
`reason`, `trips`) with the cycle's `mode` and a `valid_until` twenty
minutes on, stored as the cached product `node_guard_exclusion`, served
anonymously at `GET /api/node-guard/exclusion/` on the monitor, and put
on the devcloud bucket's public pilot prefix,
`https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/node-exclusion.json`
(swf-epicprod docs/DEVCLOUD_STAGEOUT.md § 4), with the worker profile
in the operating account's AWS credentials, since every worker can
fetch there and the monitor's faces are inside the perimeter or behind
a login. A reader acts only on a live document inside its validity, so
a publisher that stops leaves no exclusion standing within twenty
minutes; a shadow document is read and reported and never acted on,
which is how the chain is verified before live mode. A failed
publication is the cycle's error on the page and the cycle record.
Live since 2026-09-16.

The readers, in the order a job meets them:

- The wrapper, where the production system owns the pilot launch (the
  Perlmutter launcher, the npps0 pass script): reads the document
  before the pilot fetches a job and exits on an excluded node, so no
  job is touched.
- Matchmaking, on the OSG pool: the pull pilots' submit descriptions
  carry the attribute `EpicprodNodeGuard`, false on every node the live
  document names for a `BNL_OSG_` queue, and their Requirements
  reference it, so no new pilot is matched to an excluded node (since
  2026-10-20; swf-epicprod `scripts/osg-node-guard-clause.py`, run every
  five minutes on the submit host, docs/OSG_SUBMISSION.md, Excluding what
  delivers nothing). A wrapper check would let the pilot land and exit,
  and a pull pilot's slot would then take the next pilot at once.
- The payload's landing check, everywhere: declines in seconds on an
  excluded node with exit 80, the node, queue, reason and trip time in
  the stage log and the report (swf-epicprod docs/EPICPROD_PAYLOAD.md,
  evolution item 10). A decline costs the job one attempt, and the
  guard's expiry bounds how many.
- The operators' own node clause in the OSG submit descriptions'
  Requirements (OSG_SUBMISSION.md, Excluding what delivers nothing)
  stays their lever for a standing ban; the guard writes only its own
  attribute beside it.

A host is matched by its full name, or by its bare name when the record
holds a bare name (the pool advertises both forms), and by queue when
the reader knows its queue; a bare-name collision across sites costs a
healthy node one declined attempt per job until the exclusion expires.

## Readers and notices

- The Node guard page under Sites on the monitor: every judged node
  with its site (the pilot-reported glidein site behind a pool queue,
  else the site its domain names), state, reason, first and last job,
  and its evidence under a triangle; the queues' calibration and any
  storm; the switches, the cycle's time and errors. Reads the cached
  product, computes nothing. The same reads as JSON for scripts at
  `panda/node-guard/json/` (the cycle's tripped nodes and the record's
  rows that are not clear), served anonymously on the monitor's http
  face.
- The ePIC queues page: a node section per queue with the guard's
  current verdicts.
- Every change of a node's verdict is an action (`node_guard_decision`)
  on the action stream, one `node_guard_cycle` per cycle; a trip is a
  notice on the production notice stream (`nodeguard.trip` from
  prod-notify, once per node, from the JSON above) and an alarm.

## Build order

1. This document; the pointer from CONTINUOUS_PRODUCTION.md's tripwire.
2. `canary.guard`: `normalize_host`, `decide_nodes`, dict tests.
3. The `node_guard_cycle` doer on the production-operations agent, the
   settings, the cached product, the decision and cycle actions, the
   cron enqueue; the Node guard page and its menu entry. Switched on in
   shadow mode.
4. The `NodeState` model and its migration in the canary store; latch,
   expiry and half open; the manual clear and pin (done 2026-09-14,
   canary migration 0008). The queues page section.
5. The published exclusion, the landing check, the wrapper check on
   the Perlmutter launcher and npps0, and live mode (done 2026-09-16);
   on the OSG pool, matchmaking in place of a wrapper check (done
   2026-10-20).
