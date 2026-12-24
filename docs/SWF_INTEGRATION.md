# SWF integration

This document is the integration contract between the generic
site-canary store and its first deployment: the swf platform serving
ePIC. The design record is [DESIGN.md](DESIGN.md); the generic store is
described in [IMPLEMENTATION.md](IMPLEMENTATION.md).

## Integration boundary

site-canary owns probing, assessment, curation of queue-health state,
and the landscape map. The store (`canary.store`) installs as a Django
application in the swf-monitor runtime, in the same pattern as
snapper-ai and the installable epicprod applications: its models use
the monitor's default PostgreSQL connection and create `canary_*`
tables in `swfdb`. There is no second database, standalone web server,
or independent authentication stack. SWF owns route mounting, REST and
MCP authentication, environment configuration, release deployment, and
migration execution.

Store dependencies install with the `store` extra
(`pip install site-canary[store]`). The standalone harness
`scripts/storectl.py` configures Django around the store for
development and for deployments outside the platform; it is not part
of the hosted deployment.

## Writers

- Probe landing reports reach the store from PanDA job metadata: the
  pilot lifts the job's `jobReport.json` into the PanDA metatable, and
  the canary agent's dispatch cycle collects it through
  `CANARY_PANDA_DSN` (IMPLEMENTATION.md, Collection). The platform's
  authenticated REST ingress and file-staged collection remain the
  ladder's other rungs (DESIGN.md), for riders. Ingest deduplicates by
  node environment under horizontal identity.
- The passive assessor and policy evaluator (PLAN.md increments 4
  and 6) run as standalone agent processes on the platform host,
  following the platform's prod-ops agent pattern. The assessor's live
  source reads PanDA accounting (`doma_panda.jobsarchived4`) through a
  read-only database identity supplied as `CANARY_PANDA_DSN`; its
  snapshot source carries the same rows as a file for development and
  relay.
- As a snapper-ai component owner, site-canary publishes its curated
  projections through the snapper-ai publication helper in the same
  runtime (PLAN.md increment 7).

## Declared downtime

A downtime declared for a queue is not evidence about the queue. The
policy evaluator leaves a queue's status alone while a rule is in force
or while its latest passive sample overlaps a declared span (the
verdict is still recorded, with the hold as `declared` in its
evidence), and the probe dispatch sends no probe to a queue under a
rule in force and sends the first probe after a window's end at once
(`canary/declared.py`). What is declared comes from the provider named
by `CANARY_DECLARED_PROVIDER`; the default, `http_provider`, reads the
platform's declared record at `CANARY_DECLARED_URL`, by default
`SWF_MONITOR_URL` + `/api/declared/` (anonymous GET; per queue the rule
in force with its line, the declared spans with the pilot's cache lag
added to each end, and the latest span end). The record itself is the
platform's, collected from CRIC (swf-epicprod
CONTINUOUS_PRODUCTION.md, Declared downtime). No provider, or a failed
read, reads as nothing declared, logged.

## Canary page

The packaged app serves the canary page (`canary.store.views`,
templates under `canary/`): the site health table leading, probe
management below, at the `probes/` path; the canary root path
redirects to it. The health table is public read-only, matching the
System Status page. The probe controls (interval, enable, disable, run
now, the payload canary) post JSON to `canary/probes/api/...` and work
for a logged-in user on either face: by session on the direct face, and
through the external proxy by the forwarded identity, under the write
contract in swf-monitor docs/EXTERNAL_ACCESS.md (the proxy's canary
route accepts a logged-in POST the way its PCS API route does). The
installation adds:

- `canary.store` to `INSTALLED_APPS`;
- `path('canary/', include('canary.store.urls'))` in the URL
  configuration;
- a `System` pulldown entry
  (`<a href="{% url 'canary:probes_page' %}">Canary probes</a>`) in the
  base template, with `active_nav` wiring;
- the canary queue-state fills (healthy, degraded, failing,
  insufficient, unknown), carried page-scoped until promoted to
  `state-colors.css`.

Page development outside the platform uses `scripts/webdev.py`, which
supplies stand-ins for the base template and `swf_fmt` filters
(`scripts/devweb/`); the hosted runtime never installs the stand-ins.

## Platform installation

The bootstrap sequence completed 2026-07-18; this section records the
standing installation on the swf-testbed host (`pandaserver02`).

- site-canary is installed editable with the `store` extra in the
  shared development venv, wired into `swf-testbed` (`install.sh`,
  `docs/installation.md`, `pyproject.toml`) beside snapper-ai. The
  swf-monitor deploy freezes it non-editable into each release venv,
  so production picks up canary changes only on deploy.
- The accounting query was verified against the live BNL instance:
  `doma_panda.jobsarchived4` matches the query as written, and the
  per-queue results reproduce the July 2026 profile in
  PANDA_USER_JOBS.md where the windows overlap.
- `canary.store` is in the monitor's `INSTALLED_APPS`; the `canary_*`
  tables live in `swfdb`. The canary page is mounted at
  `/canary/probes/` (the `/canary/` root redirects there), reached
  from the System and Sites pulldowns, with the health fills in
  `state-colors.css`. The queue list's canary cells link to per-queue
  probe run histories.
- **The canary agent** (`swf-monitor/agents/canary_agent.py`, namespace
  `canary` from `agents/canary.toml`) is the supervised singleton in
  the prod-ops pattern: systemd unit `canary-agent.service`
  (hand-installed in `/etc/systemd/system/`, `Restart=always`,
  deliberate-shutdown exit 100, `WorkingDirectory=/data/swf-tmp`: a
  stable path, since the deploy symlink resolves once at start and a
  later deploy would leave the process in a deleted release; the
  swf-monitor deploy script restarts the unit on every deploy),
  consuming `/queue/canary.ops`. Its
  `assess_refresh` handler runs `canary assess --panda --write` then
  `canary evaluate --write` as bounded subprocesses on the worker
  pool, and publishes a `canary_assess_complete` event to
  `/topic/epictopic`.
- Cadence: an hourly cron (minute 5) enqueues `assess_refresh` via
  `scripts/enqueue-ops-message.py --queue /queue/canary.ops
  --namespace canary`; the same command by hand is the on-demand
  trigger.
- Probes: an hourly cron (minute 20) enqueues `probe_dispatch` the
  same way; the agent's handler runs `canary probe-dispatch`, which
  collects the outcomes of open runs before submitting, and the
  page's Run now control enqueues the same message for one queue. The
  submission doer ships in the package (`canary/probe_kit/`) and runs
  from the deployed release: the sandbox vendors the canary wheel the
  deploy builds beside the release, the submission kernel and the
  production in-job runner are the release's scripts, and prmon is
  cached under the shared tree. A canary change reaches probes only
  through a full deploy. For a run by hand against another tree,
  `CANARY_PROBE_SUBMIT_CMD`, `CANARY_KIT_SOURCE`, `CANARY_DISPATCHER`,
  `CANARY_PRMON`, and `SWF_MONITOR_RELEASE` override. The probe's
  container is the current campaign's production image, that of its
  newest Standard Production configuration, resolved from PCS through
  `SWF_MONITOR_URL` at dispatch (`CANARY_CONTAINER_IMAGE` overrides);
  the spec's `containerImage` is the fallback, and the run's
  `container_note` says when it was used. A probe
  runs at task priority 951, one above the top production level (950):
  PanDA dispatches equal priorities oldest task first, so a probe at a
  production priority waits behind that queue's whole backlog. On
  2026-09-30 a GREX probe at the default 900 waited two days behind
  production at 950. An operator's escalation (1000) still goes first.
- Payload canaries (IMPLEMENTATION.md § Payload canaries): the page's
  Run control enqueues a `payload_canary` message carrying the PCS task
  and the queue; the agent's handler runs `canary payload-canary`, which
  submits through the release's production submit doer
  (`scripts/submit-evgen-task.py` in canary mode, `CANARY_PAYLOAD_SUBMIT`
  overrides). Collection of the
  verdict rides the probe-dispatch cycle. A reproduction of a crash
  signature (swf-epicprod SEGFAULT_DIAGNOSIS.md, Reproduction) is a
  payload canary whose message also carries the signature, the crashed
  job and a `request_id`; all three are recorded on the run
  (`data.signature`, `data.reproduction_of`, `data.request_id`), and
  the request id is how the requester joins the run to its request.
- Collection cadence: every collection visit stamps the run with
  `data.observed_at`, when PanDA was last read for it. Besides the
  hourly tick, a five-minute cron (minutes 2, 7, 12 and so on, never
  the hourly tick's minute, since the agent runs one dispatch cycle at
  a time and drops a second request while one runs) enqueues
  `probe_dispatch` with `collect_only=1`
  (`scripts/enqueue-ops-message.py probe_dispatch --queue
  /queue/canary.ops --namespace canary --created-by collect_cron
  --extra collect_only=1`); the agent runs `canary probe-dispatch
  --collect-only`, which collects the open runs and submits nothing,
  and returns at once when no run is open, so the frequent tick costs
  nothing between reproductions and never adds a submission. After
  every collection, hourly or collect-only, the
  agent runs the swf-monitor reconciliation of reproduction requests
  with their runs (`scripts/segfault-reproductions-reconcile.py`);
  that step is the platform's, outside this package.
- Payload fatal evidence is retained independently of execution status:
  `data.fatal` carries the full canary report's fatal record, or the
  `payloadFatalSignal`, `payloadFatalStage` and `payloadFatalStalled`
  digest fields. A pilot timeout can therefore coexist with an observed
  payload crash. The platform decides what that evidence establishes
  about a requested reproduction; the store does not match crash signatures.
- Configuration: `CANARY_PANDA_DSN` and `CANARY_DB_*` (the swfdb
  store) in `/opt/swf-monitor/config/env/production.env` for the
  agent, and in `~/.env` for development use.
- The swf-remote face proxies the page at `/prod/canary/`
  (`remote_app` canary routes).
- The map holds its first real landing: site BNL, one node
  environment from `canary landing` on the platform host.

Development-only pieces never deploy: `scripts/devweb/`,
`scripts/webdev.py`, and the local development database.

## Next

PLAN.md increments 7–9: the AI surface (snapper-ai publication and
MCP tools), actuation and probes, and the rider.

## Open decisions

Named before first production writes, to be settled as the deployment
matures:

- ingress authentication and identity for landing deliveries, for
  probe jobs and for riders;
- issuance of the read-only PanDA accounting credential for the
  assessor — until issued, the monitor's `panda` account serves the
  read-only query;
- site and queue naming authority — PanDA queue configuration as the
  source of canonical names (the first landing was recorded under a
  manually chosen site name);
- direct-database vs REST publication for platform-resident canary
  agents — the assessor currently writes the store directly through
  the standalone settings;
- retention policy for landing reports — the map spine is compact,
  the report stream accumulates.
