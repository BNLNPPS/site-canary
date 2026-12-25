# site-canary Implementation

The record of the built system. The design record is
[DESIGN.md](DESIGN.md); the increment plan is [PLAN.md](PLAN.md).

## Package

The `canary` Python package (distribution name `site-canary`).
Configuration comes from python-decouple with env prefix `CANARY_`
(`canary/config.py`): `CANARY_LOG_LEVEL`, `CANARY_PRMON`,
`CANARY_CVMFS_REPOS`. The `canary` CLI (console script, or
`python -m canary`) grows subcommands as increments land; unrecognized
input is an error. Verification is live usage plus one smoke script
(`tests/run_tests.sh`).

## Landing kit

`canary landing [--payload-seconds N] [--no-payload] [-o FILE]`
characterizes the node it runs on and emits a landing report
(schema `canary-landing-report/0`): an environment fingerprint plus the
prmon summary of a sample payload run. It runs on any node with no
PanDA machinery and is the common base of the probe payload and the
rider.

### Fingerprint

`canary/landing/fingerprint.py` collects bounded facts: OS, kernel,
architecture, CPU model and logical core count, memory, containment and
available container runtimes, CVMFS reachability and revision per
configured repo, GPU presence and driver, glibc, python. The
fingerprint hash covers the environment-discriminating fields;
hostname is recorded as metadata outside the hash — identity is
horizontal (distinguish environments within the current map), per
DESIGN.md. Every external probe is a subprocess with a 5-second
timeout, and a collector failure is recorded as an error value in the
report rather than raised or dropped.

### prmon integration

`canary/landing/kit.py` resolves prmon from `CANARY_PRMON`, then PATH,
then the repo-local `.prmon/` populated by `scripts/fetch_prmon.sh`
(static release binary, ~5 MB, no dependencies — carriable in probe
payloads). The sample payload runs under `prmon --interval 1`; the JSON
summary is captured whole into the report, including prmon's version
and its hardware block, which adds CPU topology the fingerprint does
not collect itself: sockets, cores per socket, threads per core.

Measurement notes from prmon 3.2.0, informing the capability record
schema:

- **cpumon**: `utime`/`stime`/`wtime` give the payload's CPU
  efficiency directly.
- **iomon**: `rchar`/`wchar` are logical I/O, `read_bytes`/`write_bytes`
  physical. Reads served from page cache appear only in `rchar`, so a
  storage read check must defeat caching to measure storage.
- **netmon**: device-level — it counts whole-node traffic, not traffic
  attributable to the payload. Network figures are node-level facts and
  are recorded as such.
- **Avg** values of monotonic counters are rates (`B/s`); **Max**
  values are totals.

### Sample payload

`canary/landing/sample_payload.py`: a bounded CPU hash loop with
periodic file I/O, giving prmon meaningful work to measure. Probe jobs
built from real ePIC payloads replace it for probing (PLAN.md
increment 8).

## State store

`canary.store` is a packaged Django application (app label `canary`,
tables `canary_*`) holding the map spine:

- **Site** — the location grouping for queues and node environments,
  with first/last landing and a map recomputed from the node census.
- **Queue** — a PanDA queue served by a site, with its own health
  state.
- **NodeEnvironment** — the map's node level: one distinct execution
  environment at a site under horizontal identity (unique
  `(site, fingerprint)`), carrying the fingerprint content, prmon CPU
  topology, and a landing census.
- **LandingReport** — the evidence stream: each landing report as
  delivered, with source (probe, rider, manual) and landing time.

The queue-state vocabulary is unknown, insufficient, healthy, degraded,
failing. Model conventions follow the family: UUID primary keys,
`data` JSONField, `created_at`/`modified_at`, PROTECT foreign keys,
named constraints and indexes.

Ingest (`canary.store.ingest.ingest_report`) is one transaction per
report: the site record starts or updates, the node environment is
created or refreshed, the report is stored, and the site-level map is
recomputed deterministically from the current node census —
environments, landings, platforms, architectures, core and memory
ranges, GPU and CVMFS environment counts. A malformed report raises
`IngestError`; nothing ingests partially.

Store dependencies install with the `store` extra
(`pip install "site-canary[store]"`). The standalone harness
`scripts/storectl.py` (`check` | `makemigrations` | `migrate` |
`ingest` | `map`) configures Django from the `CANARY_DB_*` settings
(via `canary.store.standalone`) for development and standalone use; in
the swf-monitor deployment the host project owns settings and
migrations ([SWF_INTEGRATION.md](SWF_INTEGRATION.md)).

## Passive assessor

`canary assess (--snapshot FILE | --panda) [--window-days N]
[--min-jobs N] [--write] [--json]` computes the queue-responsiveness
instrument of PANDA_USER_JOBS.md per queue over the window: job count,
creation-to-start wait median and 90th percentile, failure rate,
finished-per-hour. Computation (`canary/assessor/metrics.py`) is a
pure function over accounting job rows; malformed rows are counted and
reported, never silently dropped. A queue below the statistics
threshold keeps its entry with null percentiles and a low-stats flag —
quiet queues are probe targets, not gaps.

Two sources (`canary/assessor/sources.py`) deliver identical rows:
`--panda` queries `doma_panda.jobsarchived4` (finished and failed jobs
since the window start) through `CANARY_PANDA_DSN`, and `--snapshot`
reads the same rows from a file (schema
`canary-accounting-snapshot/0`, written by `dump_snapshot`). The
snapshot is the relay between the platform host, which can export one
with a single query, and development anywhere. The live query is
verified against the BNL instance: the schema matches as written
(SWF_INTEGRATION.md).

`--panda` also reads the canary probes no pilot has taken
(`doma_panda.jobsactive4`, `processingtype` `canary`, no start time,
status defined through starting; a `throttled` job, held by PanDA because
its own task is paused, is not counted: from 24 December 2026, when two
paused trials turned `BNL_OSG_PanDA_1` failing). Each queue's count and oldest wait at
the window's end are `probes_waiting` and `probe_oldest_wait_h`; a
queue with a waiting probe and no ended job still gets an entry. Ended
jobs alone cannot show a site that has stopped starting work: its
window keeps the healthy jobs from before the stop.

`--write` stores one `PassiveSample` per assessed queue: typed columns
for the core instrument (`njobs`, `wait_median_s`, `wait_p90_s`,
`failure_rate`), the remainder in `metrics`. Queues are created on
first sight, site unset until the PanDA-configuration mapping arrives.
Rows from queues with `test` in the name are explicitly counted and
excluded; they produce no passive sample or policy verdict.

## Policy engine

The policy is a compact, versioned YAML document; the packaged ePIC
policy is `canary/policy/epic.yaml`, overridable via `CANARY_POLICY`.
It declares evidence requirements (maximum sample age, minimum job
count, maximum unstarted-probe wait) and an ordered rule list of `field op value` conditions over
the passive metrics — parsed and validated at load time
(`canary/policy/loader.py`), never evaluated as expressions. Unknown
keys, missing evidence settings, missing or duplicate queue-state
rules, malformed boundaries, fields, and operators fail the load.

Evaluation (`canary/policy/engine.py`) separates the pure decision
from its application. `decide(policy, evidence)` returns the verdict
and its exact reason; stale evidence yields `unknown`; a canary probe
unstarted longer than `probe_wait_max_hours` (12 in the ePIC policy)
yields `failing` ahead of every other rule, quiet queue or
not; low statistics yield `insufficient`. `apply()` records one `Verdict` per queue with
the full evidence and updates the queue status to that verdict with
`StatusChange` provenance. A manually pinned status is not overridden.

A queue judged failing stays failing until a job finishes there after that
verdict, a canary included (`stand_failing`; the sample's
`last_finished_at`). Expired evidence is not recovery: a stuck probe that
PanDA closes, a window that empties, or a window that still holds the jobs
from before the stop does not clear a site. On 25 December 2026 it did:
GREX, unreachable since 13 December, read insufficient once its probe
expired, and the pressure front moved a 50,000-job task there. The verdict's
evidence carries `failing_judged_at`, the time of the last failing verdict
given on evidence. A queue whose last judged verdict was not failing is not
affected, however quiet. Every other verdict moves with the current sample.

`canary evaluate [--policy FILE] [--write] [--json]` runs the
evaluator — dry run by default. Manual state setting goes through
`storectl set-status QUEUE STATUS [--pin|--unpin] [--reason ...]`,
recorded with `actor=manual`; `--pin` marks the status authoritative
against the evaluator. Verdicts and status apply per queue.

## Canary page

`canary.store.views.probes_page`, template `canary/probes.html`,
mounted in the swf-monitor navigation
([SWF_INTEGRATION.md](SWF_INTEGRATION.md)). One page serves the
canary: the site health table leads, and probe management follows as a
distinct section. The root canary URL redirects to this page. The
health table is public read-only, matching the System Status page. It is a
house-convention static table (`swf-sortable`, `swf_fmt` timestamps,
colored state cells) with the mapped site, current status, latest
passive sample, wait median and 90th percentile, failure rate,
window end, and Snapper link. Test-named queues are omitted. The table
caption states the status thresholds from the active policy
configuration and keeps that description within the table width. A
configuration error is logged and displayed on the page; no threshold
defaults are substituted. Queue states use BigMon-palette fill classes
from the platform's `state-colors.css`.

Development outside the platform: `scripts/webdev.py check|runserver`
renders the page against the `CANARY_DB_*` store using the
`scripts/devweb/` stand-ins for the base template and `swf_fmt`
filters. The stand-ins are dev-only and never installed hosted.

## Probes

`canary.probe` is the probe scheduling and dispatch module (PLAN.md
increment 8, first piece). Probe configuration lives on the store's
Queue rows (`data['probe']`: `enabled`, `interval_hours`); a queue
with no probe block is not probed. The schedule anchors on the last
submission that reached PanDA: a failed submission does not consume
the interval and retries on the next dispatch cycle, and a queue with
a run still awaiting its outcome is not probed again.

The hosting application may supply `CANARY_CLOSED_QUEUES`, a Django setting
mapping queue names to permanent admission-closure reasons. A closed queue
cannot be enabled or receive a new scheduled or manually requested probe,
including a payload canary. Collection of existing runs continues. SWF
supplies its retired production destinations through this setting. The
current health table, probe controls and payload-run overview omit those
queues; their stored runs remain available through direct history links.

`canary probe-dispatch [--queue NAME ...] [--collect-only] [--json]`
collects the outcomes of open runs (below), then submits probes for
due queues (or immediately for named queues) through the submission
doer, recording one `ProbeRun` per attempt with trigger auto or
manual. A failed submission is recorded on its run with the doer
output, never raised past the dispatch loop; `--collect-only` runs the
collection alone.

The probe task is a single landing-kit job against the target queue.
`canary/probe_kit/build-sandbox.sh` vendors the canary package, as the
wheel the deploy builds beside the release, and the prmon binary into
`kit/` beside the release's production in-job runner
(`CANARY_DISPATCHER` overrides). The job runs the current campaign's
production container as PCS records it (the campaign from the campaign
status API, the container from its Standard Production configuration,
read through `SWF_MONITOR_URL` at dispatch), so a probe measures the
site and not the nightly image; when PCS cannot be reached the spec's
own `containerImage` is the fallback, and the run records which
container it used and why. One runner serves production and
probe jobs, and the task's exec invokes its canary mode as a single
command. The job fingerprints its node, runs the prmon-wrapped sample
payload, and delivers the landing report on two paths: embedded in
`jobReport.json`, which the pilot ships as job metadata to PanDA on
success and failure alike, and to stdout between
`CANARY-REPORT-BEGIN` and `CANARY-REPORT-END` markers, collectable
from the job log. Output goes to `group.EIC.canary.<queue>.<stamp>`
with processing type `canary`. The task allows one job attempt
(`maxAttempt` 1): a failed landing is a failed probe, not a job PanDA
retries until the signal is lost.

`canary/probe_kit/spec-instant.json` is a probe whose payload ends at
once (`echo`), submitted by hand with `bash canary/probe_kit/run.sh
QUEUE canary/probe_kit/spec-instant.json`. It carries no landing report
and records no `ProbeRun`; the job's start and end times show how long
the queue's pilot takes to see an instant payload end. On 18 November
2026 the direct pilot took ten minutes on GREX and JLab and ten seconds
on OSG (swf-epicprod NATIVE_PILOT_CANARY.md, The memory monitor's
payload search).

`canary/probe_kit/spec-output.json`, submitted the same way, writes one
small file that the pilot itself uploads to the queue's output RSE and
PanDA registers (`stageOutFiles`), as a prun user job's output is
delivered. runGen runs the command in its `workDir` and removes it after
moving back only the outputs named in its `-o` map, which this submission
does not pass, so the command writes the file into the job directory
(`../<LFN>`) where the pilot finds it. Production payloads register their
own outputs, so only this
probe exercises the pilot's output upload and its registration (swf-epicprod
NATIVE_PILOT_CANARY.md, Uploads by a protocol the catalog refuses).

### Collection

Collection (`canary.probe.collect_run_outcomes`) brings every open run
up to date from PanDA at the start of each dispatch cycle. An open run
is a submitted one, or a finished one whose report has not been
collected. The run's job supplies the landing facts recorded on the
run: the landed site (PanDA's destination site for a pool queue, else
the queue's mapped site, else the queue name), the node, the
creation-to-start wait, the run time, and every non-zero error
component. A job that has started but not ended records its wait and
the run stays submitted. A finished job's metadata carries the landing
report, since the pilot ships `jobReport.json` whole into the PanDA
metatable; the report is ingested with source probe under the landed
site, and the run becomes `collected`, recording the report id, the
fingerprint hash, the kit exit code, CVMFS reachability per repository,
and GPU presence. A finished job without a report, or a report the
store rejects, leaves the run `finished` with the reason logged as an
error. A failed job fails the run with its error components; PanDA
keeps metadata only for finished jobs, so a failed probe's evidence is
its error components and the report markers in its log. A task with no
job record follows the task state. Collection reads PanDA through
`CANARY_PANDA_DSN`; a failure is recorded on the run and logged, never
raised past the loop, and the cycle's collection counts are reported
with the dispatch results.

The run history page shows each run's wait, run time, landed site and
node, and report summary beside its status and task; the probes page
shows the last run's wait.

The probe management section of the canary page lists each configured
queue with its probe health, last run, next automatic run, editable
interval, run count, and Run now and Disable controls, with an enable
form for unconfigured queues; each queue links to its probe run
history. Probe health is what the last completed probe delivered, in
the canary state vocabulary: healthy for a collected report with kit
exit 0, degraded for a report with a non-zero kit exit or a finished
job without a report, failing for a failed job, unknown when no probe
has completed or the last submission failed, with the reason as the
cell title. A run still open shows its phase and elapsed time, waiting
since submission or running since its start. The
controls are writes and follow the deployment's write gating. Run now
reports live: the page opens the relay stream for the agent's
`canary_probe_dispatch_complete` event and, when it arrives for the
queue, reloads so the row shows the run, submitted with its task or
failed with the reason in the run history; a failed dispatch says so
in place, and a cycle that reports nothing within fifteen minutes is
stated as such.

### Payload canaries

A payload canary is a test of the production payload, with a verdict:
the epicprod payload (swf-epicprod docs/EPICPROD_PAYLOAD.md) on one
manifest row of a PCS task, as a canary task on a chosen queue, never
a production run and never a production task identity. It is the
submission ladder's payload validation
(CONTINUOUS_PRODUCTION.md § The submission ladder, rung 2) and the
acceptance run of a payload change.

`canary payload-canary --task NAME --queue Q` submits one through the
production submit doer in its canary mode (`submit-evgen-task.py
--canary-stamp --canary-queue`): the task's first manifest row alone,
under the canary account, processing type canary, one job, one
attempt, task priority 1000 (above the production band, so the job is
dispatched ahead of the queue's production backlog; at its PCS task's
priority it waited behind every older production job of that priority,
16 hours on BNL_OSG_PanDA_1 on 2026-10-24), output dataset
`group.EIC.canary.<queue>.<stamp>`, and the runner's `payload-canary`
mode as the exec. `--threads N` requests N
cores and runs npsim and eicrecon with N threads where the image
supports it (swf-epicprod EPICPROD_PAYLOAD.md, Multithreading); the run
records the count. The run is a `ProbeRun`
of kind `payload` (`data.kind`), keyed by the PCS task, the queue and
the stamp; payload runs share the table with landing probes but neither
anchor the probe schedule nor speak for site health. The canary page's
Payload canaries section lists them and carries the Run control, which
enqueues a `payload_canary` message for the canary agent; the agent
runs the CLI and publishes the same completion event as a probe
dispatch, with `kind` payload.

A developer's canary (swf-epicprod docs/DEVELOPING_THE_PAYLOAD.md)
takes three more settings, on the Run control and the CLI alike.
`--payload-ref` runs the payload of a pull request (`pr:<N>`), a branch
(`<branch>`) or a fork's branch (`<owner>:<branch>`) instead of the
deployed one: the submit doer fetches it into a bare mirror of
swf-epicprod (`/opt/swf-monitor/shared/payload-sources`) and exports
`swf_epicprod/payload` at that commit into the sandbox. `--switch
EPICPROD_SWITCH_<NAME>=<value>`, repeatable, sets a payload switch in
the job's environment; no other key is accepted, and a value carries no
spaces or shell characters. The sandbox carries no credential: the job
writes and registers with the tokens it gets from the PanDA server, as in
production (`--credential panda`, the default). `--credential token` also
ships the token file the agent names in `CANARY_TOKEN_FILE` as
`BEARER_TOKEN_FILE`; without one configured the submission is refused
with that reason. The run records the source, the commit the doer
resolved and the sender, because the code runs with the production
credential.

The job's outputs go to one flat dataset under `epic:/TEST/`,
`/TEST/canary/<stamp>`, holding the FULL and RECO files under their
own names: no production layout is reproduced, no log goes to JLab
(the PanDA log dataset carries the logs), and no production record
reads `/TEST`. The dataset's rule and every DID registered carry a
seven-day lifetime, so a canary run's footprint removes itself. The
runner's payload-canary mode sets this through the payload's
`CANARY_OUTPUT_DATASET` and `CANARY_LIFETIME_S`, and exits 0 whatever
the payload did, so the pilot ships the report as job metadata.

The verdict is a checklist read from the payload report at the next
collection cycle, never from the job's exit alone: input, simulation,
reconstruction, validation of the RECO file, registration of the RECO
file, from the payload's stage log; the payload exit code; the events
produced against those requested by the manifest row; and the
registered output available in the catalog, read as `eicprod` through
the agent's proxy (unverified, not failed, when the catalog cannot be
read). The verdict is healthy when no check failed, degraded with the
first failure as its reason otherwise, and failing when the job failed.
The checks, the DIDs, the payload version and the registration metadata
stay on the run.

A queue's scheduled probe can be a payload canary instead of a landing
probe: the probe block names the PCS task (`payload_task`), set from
the probes page beside the interval. The dispatch then submits a
payload canary of that task on the interval, its payload runs anchor
the queue's schedule and its last verdict is the queue's probe health;
the queue's landing runs, if any, are history.
`scripts/canary-probe-config.py` in swf-monitor makes the probes page's
Save and Disable writes from a session, and sets `es_events`.

A payload canary runs on one core. On a whole-node queue the probe
block's `es_events` makes it an Event Service job (`--es-events` on the
CLI, `--canary-es-events` on the submit doer): that many events of the
named task, a feeder's particle-gun sample, in the queue's production
shape as its feeder submits it (swf-epicprod
`production_es.canary_settings`), on the whole node, one job and one
attempt, its closes registered into the expiring canary dataset. Its
verdict is a checklist read from the harness summary the job report
carries under `es` and from PanDA's credited events for the job: the
harness exit, the units done and failed, every close registered, the
events closed and the events credited against those offered, and the
closes' files available in the catalog. `NERSC_Perlmutter_epic_es` runs
one daily (swf-epicprod docs/NERSC_PERLMUTTER.md, Payload canaries and
probes).

## Node guard

`canary/guard.py` is the guard's decision (docs/NODE_GUARD.md, The
detector): `normalize_host` takes the batch host from a job record's
modificationhost (the slot prefix stripped), and `decide_nodes(rows,
calibration, settings)` judges every host of every queue in the rows,
a pure function over dicts: hosts under the job floor are counted and
not listed; a host at the floor is `tripped` (reason `black_hole`) or
`clear` with the reason that cleared it (`failed_fraction`,
`no_calibration`, `not_fast`, `tasks_fail_everywhere`) and its evidence
(jobs, failed, finished, fast failures, failures without a duration,
the tasks failed and those finishing elsewhere, the window's first and
last end). Fast means shorter than `fast_ratio` of the queue's median
finished walltime; a failure without a duration counts against
tripping. `tests/test_guard.py` holds the dict tests.

The record is the store's: `NodeState`, one row per `(queue, host)`
with status (`clear`, `black_hole`, `half_open`, `pinned`), reason, the
evidence that set it, the guard's last reading, the black hole's
`opened_at` and `expires_at`, the reopen and trip counts, the actual
site, and the NodeEnvironment when a landing has fingerprinted the
host; `NodeStateChange`, every transition with actor (guard or
manual), user, reason and evidence (migration 0008).
`canary/store/nodes.py`: `transition` (pure; `tests/test_nodes.py`),
`apply`, `set_status`, `current_exclusion`. The cycle that feeds it,
the settings and the actuation are the platform's (swf-monitor
`scripts/node-guard-cycle.py`, the Node guard page).

## Measurement store

The node measurement store of [MEASUREMENTS.md](MEASUREMENTS.md), in
place since 2026-09-07. `NodeMeasurement` (`canary_node_measurement`)
holds one row per environment and workload: the PanDA queue and
processor description, the node environment when a fingerprint was
carried, the container image, detector version, physics configuration,
payload version and stage; `metrics` carries per measure the count,
running mean and variance, minimum and maximum, folded by
`canary.store.measure.record_job` (Welford), which knows nothing of how
a measure was obtained. `queue_summary` gives pages the job-weighted mean
of one measure per processor and stage over every workload a queue ran.

The ePIC ingest is the swf-monitor doer `node-measure-ingest.py`
(ops-agent handler `node_measure_ingest`, hourly): finished production
jobs with a payload report since the cursor, the workload resolved
through PCS by JEDI task id (container from the job record, detector
version and physics configuration from the task's dataset, payload
version from the report), per stage CPU seconds per event, wall seconds
per event, CPU efficiency at the job's core count, and peak resident
memory. The cursor is the newest job modification time folded, kept in
a state file beside the storage store. The ePIC queue detail page's
observed section shows simulation and reconstruction CPU seconds per
event beside each processor.

## Workdir hygiene

`canary workdir-hygiene (--root PATH | --root-parent-of-cwd)` is the first
actuation payload (`canary/hygiene/workdirs.py`, contract and commissioning
in [WORKDIR_HYGIENE.md](WORKDIR_HYGIENE.md)). It runs as an ordinary PanDA job
on the target queue, so it sees the payload work filesystem with the identity
and permissions of the jobs that left the remnants; its execution path is
standard library only, so its source is staged with the job.

Without `--delete` it is read-only: byte and inode state of the work root,
and each immediate child classified by a full-match name rule
(`--name-regex`, default `eic_[A-Za-z0-9]+`), ownership, filesystem,
protected workdirs (its own, and `--protect`) and age (`--min-age-hours`,
default 168). `--delete` also requires the queue's enforced maximum runtime
(`--max-job-runtime-hours`) and an age window covering it plus
`--safety-margin-hours` (default 24); deleting runs serialize on a
root-level file lock, revalidate each candidate, refuse nested filesystem
boundaries and stop at `--max-delete` (default 100). The report is JSON,
schema `canary-workdir-hygiene-report/0`, to stdout or `--output`.

Not built: the controller that submits it through the Canary PanDA share
and ingests its staged report, queue hygiene profiles, policy triggering
and action-stream records (PLAN.md § 8). It is wired into no probe or
schedule.
