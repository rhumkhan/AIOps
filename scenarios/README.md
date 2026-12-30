# Scenarios (Fault Injection)

> **Status: the synthetic OTLP log-rule demo and isolated availability, metric, and log fault-lab scenarios are available. No faults are injected into Sentinel.**

## CSV export validation with frozen rules and model

This experiment uses a separate CSV handler with the document search
fixture's loopback HTTP server, SQLite lookup and rolling telemetry.
The six instances on ports 9151–9156 are isolated from monitored apps.
Use the local lab database and the existing
[`selective_request_v1_offline.joblib`](../ml/README.md#healthy-controls-and-unsupported-causes)
from the rotation training runs. The experiment takes about ten minutes.

```powershell
python -m scenarios.run_request_lab --export-lab --variable-load
python -m ml.evaluate_export_lab <run-id>
```

Before traffic starts, the runner records the model, rule and configuration
file hashes in `ml/outputs/export_lab_<run-id>_versions.json`. Keep the
matching files for evaluation. A mismatch stops scoring. Use only local
model artifacts you trust.

Each request waits 36 ms before CSV generation. This simulates batching
and tests slowdowns against a higher reference latency. Every fifth
request during the 150-second injection period receives the configured
change. Use `--swap` to reverse the assignments on a subsequent run.

| Condition | Intervention | Intended evaluation |
|---|---|---|
| Healthy control | No change | Count any alerts |
| Code error | Invalid document metadata during CSV conversion | Known application error |
| SQLite delay | Temporary writer lock on the instance's private index | Known database delay |
| Handler CPU work | Repeat CSV serialization for 125 ms | Known processing load |
| Capacity rejection | Return HTTP 503 without raising an exception | Unfamiliar server error |
| Encoder lock wait | Wait up to 140 ms on a private lock | Unfamiliar processing delay |

The read-only evaluator selects windows relative to detection. It records
missed incidents separately from withheld causes and keeps predictions
on traffic without an incident in shadow mode. Compare original rules,
the selective model, expanded rules and hybrid results on the same
incidents in `ml/outputs/export_lab_<run-id>.json`.

## Held-out document search application

Use the same local database settings as the request lab. Run from the
repository root, with the Python environment for the API, collector and
offline models. Collecting traffic takes about ten minutes. Evaluation
requires both frozen rotation_v1 forests from
[`ml.train_diversity_model`](../ml/README.md#offline-training-on-rotation_v1).

```powershell
python -m scenarios.run_request_lab --search --variable-load
python -m ml.evaluate_search_lab <run-id>
```

The search application uses its own threaded HTTP server, load generator,
rolling metrics and temporary SQLite index. It shares the AIOps collector
and evaluation window with the earlier workloads. Five instances serve
the same document search on loopback ports 9141 through 9145. The runner
rotates the assignments in reverse order if given `--swap`.

| Case | Change during the 150-second experiment | Evaluation purpose |
|---|---|---|
| Healthy control | No change | Count false alerts |
| Code error | Corrupt a returned document's metadata, causing a JSON parsing exception and HTTP 500 | Known fault |
| SQLite delay | Hold a private SQLite writer lock for 130 ms while reading | Known fault |
| Rate limiting | Return HTTP 429 | Unknown fault |
| Admission delay | Wait 160 ms before processing the query | Unknown fault |

Each change affects every fifth search on that instance. The handler
measures latency from request admission to response preparation. Search
metrics use a 60-second window and fixed reference budgets of 64 KiB per
response and 1 MiB for the index. The control has a ground-truth row in
`fault_labels` for auditing. Its presence does not indicate a failure.
All five rows share one run ID and stay outside the rotation training set.

The evaluator checks actual incidents and recovery. When no incident
opened, it also computes a separate offline prediction from the first
five minutes of the experiment. These predictions cannot create an
incident and receive no credit for detecting a fault. Inspect
`ml/outputs/search_lab_<run-id>.json` for model hashes, withheld
predictions, operational findings and healthy false alerts.

## Eight controlled workloads

Use a local API connected to the same lab database as the runner. The
collector polls eight loopback endpoints on ports 9131–9138. The inventory
and shipping handlers share a test harness and are synthetic fixtures.
The run takes about ten minutes. Keep the computer awake.

```powershell
python -m scenarios.run_request_lab --diversity --variable-load
python -m ml.evaluate_diversity_lab <run-id>
```

Each fourth request during injection triggers one of these conditions.

| Label | Actual test | Observable evidence |
|---|---|---|
| handler CPU work | Bounded arithmetic for 140 ms | Handler thread CPU time |
| buffer quota | Reject an operation at a 64 KiB application limit | Peak buffer fraction |
| SQLite delay | Delay a query with a 145 ms SQLite function | Database duration |
| upstream HTTP failure | Local endpoint returns 503 and caller returns 502 | Downstream failure fraction |
| code error | Catch a conversion exception and return 500 | Handler exception counter |
| simulated delivery delay | Caller waits 145 ms after receiving a reply | End-to-end latency only |
| SQLite storage quota | Reject a write over a 16-page in-memory SQLite limit | Failed write counter |
| worker restart | Replace a request-processing thread and return 503 | Worker restart counter |

These limits and delays do not exhaust host resources, interrupt external
networks, or restart containers. The service stays reachable for polling.
The simulated delivery delay lacks independent network evidence. AIOps
should describe the slowdown without assigning an exact cause.

One completed run is one split group. To generate future groups, vary
`--traffic-seed` and use `--rotate 0` through `--rotate 7` to move each
condition across all endpoints. Keep each run together during evaluation.
The scenario labels are separate from the 18 external fault classes.

### Collect a resumable batch

Run from the project root with the Python environment used for the
collector, API and ML evaluator. Use a migrated local lab database.
`AIOPS_DB_PORT` selects its local PostgreSQL port. The batch runs the
same diagnosis handler in the Python process, so it needs no API server.
Leave the computer awake during collection.

```powershell
python -m scenarios.run_diversity_batch --batch rotation --runs 16 --plan
python -m scenarios.run_diversity_batch --batch rotation --runs 16 --limit 2
python -m scenarios.run_diversity_batch --batch rotation --resume --limit 2
python -m scenarios.run_diversity_batch --batch rotation --resume --limit 0
```

The first command previews the schedule without connecting to PostgreSQL.
The second collects up to two new groups, about 20 minutes. Repeat the
third command to continue. The fourth re-evaluates completed groups
without starting new traffic. Omit `--limit` on the initial command to
run the entire schedule. Each group needs at least 590 seconds, plus any
extra time needed for a stable baseline. To include earlier completed
groups, supply `--include` followed by their run UUIDs on the initial
command. The count in `--runs` covers only the new groups.

The schedule rotates eight faults across eight endpoints under both
traffic profiles. Adjacent runs exchange handlers. The workload adds the
port to the traffic seed, so the batch advances the seed by eight per run.
Choose a new starting `--seed` for subsequent batches to avoid repeating
the same request timing. Sixteen runs with the default seed use 821
through 941 in increments of eight. The next batch can start at 949.

Keep `ml/outputs/diversity_batch_<name>_state.json` with its database.
The checkpoint records each attempt before traffic starts. A restart
checks completion against stored labels, skips finished groups and uses
a fresh UUID for interrupted attempts. A failed evaluation can be retried
with `--resume --limit 0`. The evaluation checks the incident identity,
polling intervals, injection times and feature completeness before export.
Do not mix these rows with the 46- or 62-input classifiers.

The evaluator writes a JSON record in `ml/outputs` and stores only
complete rows in `ml_feature_windows` under `service_diagnostics_v1`.
It reports matches to signal-based rules separately from API model
decisions. A rule match measures whether the expected symptom appeared.
It cannot establish the general accuracy of the learned model.

## Held-out quote service

Use the same database, API, and Python environment described below.
The evaluator also needs the frozen mixed-model training inputs described
in [the ML guide](../ml/README.md#multi-source-training-pilot).

```powershell
python -m scenarios.run_request_lab --quote --variable-load
python -m ml.evaluate_quote_lab <run-id>
```

Allow about ten minutes. The WSGI quote service has two instances on
loopback ports 9126 and 9127, each with a local price endpoint on an
ephemeral port. Every third quote adds 160 ms of processing on one
instance and the same delay inside the price endpoint on the other.
Use `--swap` to exchange them. The rule needs more than one violation
within 30 seconds. The default request lab retains its original threshold.

The API uses observed serial timings to locate the slowdown. The evaluator
compares those results with separate injection labels. The API and mixed
models lack these two exact classes. Their outputs are recorded separately
in `ml/outputs/quote_lab_<run-id>.json`. The two instances constitute a
single held-out application. Neither instance enters mixed training.

Run `634610ac-d05f-44b1-ab2b-6a5ad505cb24` on 2026-12-24 detected both
delays in about five seconds and resolved them 25 and 30 seconds after
removal. The timing rule matched both injected locations. V2 withheld both
rankings. The offline mixed forest suggested network delay for both
with score 0.825. A conflict check added after observing this run withholds
the processing case on replay. That check still needs independent testing.
The dependency case remains unconfirmed as a network fault.

## Live request classifier validation

Run from the repository root with Python 3.11+, the
[local API and Compose database](../README.md#local-api-with-postgresql-in-docker),
and the [eight-gauge model](../ml/README.md#eight-gauge-comparison).
The API and evaluator should use the same checkout and local model file.
Leave the model unchanged during a run. Sentinel and the Compose fault-lab
profile can stay stopped. A new database includes the evaluation table.
On an existing database with migrations through 0005, apply the next one.

```powershell
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U aiops -d aiops -f /migrations/0006_request_evaluations.sql
```

With the local API running, start the workload in another terminal.

```powershell
.\.venv\Scripts\python.exe -u -m scenarios.run_request_lab
```

Allow about 6 minutes and 20 seconds. The two servers bind only to
127.0.0.1 on ports 9116 and 9117. They stop when the run ends.

| Phase | Duration | What to watch |
|---|---:|---|
| Healthy traffic | 60 s | No failed requests or requests over 100 ms |
| Injection | 150 s | A returns HTTP 500 on every tenth request. B delays delivery to the client by 130–210 ms on every third request. |
| Recovery | 170 s | The rule can resolve after its 30-second lookback clears. Collection continues through the five-minute diagnosis window. |

The delay simulates the effect of network latency at the receiver. It
does not modify the network. An application error and a delayed response
both increment the same violation counter. The collector evaluates that
counter independently every five seconds. The classifier sees only eight
request gauges, excluding the counter, scenario name, service name and label.
The lab uses one run ID for the pair to keep overlapping observations together.

Use the run ID printed by the runner after collection finishes.

```powershell
.\.venv\Scripts\python.exe -m ml.evaluate_request_lab <run-id>
```

The runner initially records each label as `controlled_request_incomplete`.
Only after recovery collection finishes does it mark both labels as
`controlled_request_v2`. Leave the machine awake during a run. A clock
discontinuity, a gap longer than 15 seconds between polls or an interrupted
worker can invalidate an experiment. Start a fresh pair after an interruption.

The evaluator checks both labels and the collector's `up` timestamps before
reading diagnoses over HTTP. It requires a 150–165 second injection and no
gaps over 15 seconds from injection through 170 seconds after removal. This
allows up to three five-second polling intervals. Failed checks count as
polls. Missing measurements can still prevent a prediction.
It records the first result
in `ml_request_evaluations` and stores complete numeric inputs in
`ml_feature_windows` under `request_shape_v2`. Repeating the command
reuses those evaluations. Start a new run to evaluate a new model.
Open `ml/outputs/request_lab_<run-id>.html` in a browser for the error
and latency charts. Hover over points for the measured values. The timing
markers show the injection interval, rule detection and resolution.
The JSON report is written to `ml/outputs/request_lab_<run-id>.json`.
It includes detection and recovery times, the highest observed one-minute
error fraction, mean of the reported latency averages, peak latency and model
output. It uses the last ten seconds of baseline scrapes and skips the first
minute after each transition when summarizing the fault and recovery phases.

Count missed detections, missing evidence and model abstentions separately.
Coverage is the proportion of injections with a prediction. Accuracy among
ranked cases is undefined when none are ranked. A diagnosis may remain
`collecting` after the rule resolves. A single paired run demonstrates
the pipeline and cannot establish cross-application accuracy.

### Compare the pre-incident baseline

Build the [offline candidate](../ml/README.md#experiment-using-a-pre-incident-baseline)
and start the existing local API on the same database. Use a new paired run.

```powershell
.\.venv\Scripts\python.exe -u -m scenarios.run_request_lab --baseline --swap
.\.venv\Scripts\python.exe -m ml.evaluate_request_lab <run-id> --compare-baseline
```

The first command warms up for 270 seconds. Before injection both services
need four minutes of flat violation counters with no failed scrapes or
overlapping incidents. A startup spike can extend the warm-up until four
minutes after the incident resolves. The runner stops after five extra
minutes if conditions remain unstable. Add `--variable-load` to vary traffic
every 45 seconds independently of the fault.
The second command uses the printed run ID. Allow approximately ten minutes
for the full run. With `--swap`, service A receives simulated delivery delay
and B receives code errors. The standard V2 evaluation remains in the database.
The additional research comparison goes to
`ml/outputs/request_lab_<run-id>_comparison.html` and the matching JSON.
It reads three complete earlier minutes, leaves a one-minute gap and
uses the same five-minute diagnosis window as V2. Missing history,
a failed scrape or an overlapping incident in the reference period prevents
the candidate from ranking. Older one-minute warm-ups generally lack enough
history. Use `AIOPS_LAB_API_PORT` to select another loopback API port if
running the evaluation on an isolated instance.

## Controlled log-rule demo

`send_log_rule_demo.py` sends three clearly marked synthetic ERROR records to
the AIOps OTLP API for the registered `sentinel` service. It does not modify or
fault Sentinel. The records carry `aiops.demo=true` and a run ID so they are
easy to identify in the logs and incident evidence. When the collector sees
the records, Sentinel's configured three-errors-in-five-minutes rule should
open an incident. The incident should resolve after those records leave the
five-minute window, provided no other matching errors arrive.

With AIOps and Sentinel running and Sentinel registered by the collector:

```powershell
docker compose cp ./scenarios/send_log_rule_demo.py api:/tmp/send_log_rule_demo.py
docker compose exec api python /tmp/send_log_rule_demo.py
```

If a `threshold_log_repeated_errors` incident is already open, wait for it to
resolve before running the script; otherwise the new records update that
incident's evidence instead of opening a separate one.

The script only emits telemetry. It does not write a `fault_labels` row because
the monitored application itself was not faulted.

## Isolated availability fault-lab

`controlled_target.py` is a small, private Compose-network fixture used only
to evaluate AIOps. It exposes the same `/health` and `/metrics` contract as a
monitored service. After the collector has recorded a healthy baseline, the
runner changes the fixture's health response to
`unhealthy`, waits for the registry-driven collector to open an availability
incident, restores the fixture, and waits for the collector to resolve that
incident. It then writes the known fault interval to `fault_labels`, including
whether detection and recovery were observed. A missed detection is still
recorded so it can be counted during evaluation.

These scenarios validate AIOps availability, counter-increase, and repeated
log paths against a controlled target. They do not test Sentinel internals or prove
that Sentinel users were affected. The target has no published host port
and the feature is opt-in.

Start the database, API, synthetic target, and scenario-specific collector:

```powershell
docker compose --profile fault-lab up -d db api fault-target fault-lab-collector
```

Run one labeled scenario:

```powershell
docker compose --profile fault-lab run --rm --build scenario-runner
```

Run the controlled counter-increase scenario with:

```powershell
docker compose --profile fault-lab run --rm --build metric-scenario-runner
```

If the fault-lab collector was already running when its registry rule changed,
restart it so it reloads `registry/fault-lab.yaml` before running the scenario:

```powershell
docker compose --profile fault-lab up -d api db fault-target
docker compose --profile fault-lab up -d --force-recreate fault-lab-collector
```

Run the controlled OTLP error-log scenario with:

```powershell
docker compose --profile fault-lab run --rm --build log-scenario-runner
```

The runner sends three ERROR log records through the AIOps OTLP/HTTP endpoint
using `service.name=fault-lab-target`. The fault-lab collector applies a
message-filtered rule, opens an incident with matching log evidence, and
resolves it after the records leave the 30-second lookback. The runner records
the known log interval and detection/recovery result in `fault_labels`. These
are synthetic records; no application is faulted and no user impact is implied.

The target increments `scenario_errors_total` once. AIOps should create a
metric incident from the observed increase, then resolve it after the
30-second lookback contains only stable counter samples. The runner records a
point-in-time `fault_labels` row and notes whether detection and resolution
occurred. This validates the counter rule on a synthetic error signal; it
does not simulate an outage or user impact.

Inspect the resulting ground-truth label:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT f.run_id, f.scenario, f.fault_type, f.start_time, f.end_time, f.notes FROM fault_labels f JOIN services s ON s.id = f.service_id WHERE s.name = 'fault-lab-target' ORDER BY f.start_time DESC LIMIT 10;"
```

Inspect the corresponding incidents:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT i.id, i.title, i.severity, i.status, i.source, i.detected_at, i.resolved_at, i.evidence FROM incidents i JOIN services s ON s.id = i.service_id WHERE s.name = 'fault-lab-target' ORDER BY i.detected_at DESC LIMIT 10;"
```

Stop only the lab services when finished:

```powershell
docker compose --profile fault-lab stop fault-lab-collector fault-target
```

Run one scenario at a time. The runner refuses to begin if a matching incident
from an earlier lab run is still active. Repeated runs provide separate
`run_id` values for later evaluation and run-based train/validation/test splits.
See [`../ml/README.md`](../ml/README.md) for the feature-dataset pilot. No ML
model is trained by these scenarios.

## Future application fault scenarios

Future scenarios may inject controlled faults into a dedicated test
application, record the start and end time, and write a row to `fault_labels`.
Those labels will provide ground truth for evaluating detection and
root-cause ranking. The current availability lab only validates the generic
availability detector against its isolated fixture.

## Why fault injection?

The platform needs labelled data to answer:
- "Did the detector catch this incident?"
- "Did it rank the correct root cause first?"

Real production incidents are rare and not labelled. Fault injection
gives us controlled, repeatable failures with known answers.

## Responsibilities

1. **Inject a fault** — e.g., saturate CPU, exhaust memory, block a
   network port, corrupt a config file.
2. **Write a `fault_labels` row** — with `run_id`, `scenario`,
   `service_id`, `fault_type`, `start_time`, and `end_time`.
3. **Hold the fault** for a configured duration.
4. **Remove the fault** and record the end time.
5. **Never touch platform logic** — scenarios are external stimuli
   only. The platform must detect them on its own.

## Evaluation rule

Data is split by `run_id`, not by random rows. One complete injection
run either belongs to training or to the test set — never split across
both. This prevents the model from "seeing the future" during training.

## Planned files

```
scenarios/
├── run_scenario.py        # CLI entry point: python run_scenario.py <name>
├── scenarios/
│   ├── cpu_stress.py      # saturate one CPU core for N seconds
│   ├── memory_leak.py     # allocate memory until threshold
│   └── network_delay.py   # add latency to outbound connections
└── README.md              # this file
```

## Planned scenario catalogue

| Scenario | Fault type | What it tests |
|---|---|---|
| `cpu_stress_30s` | `cpu_overload` | Does the platform detect CPU spike? |
| `memory_leak_60s` | `memory_leak` | Does `memory_bytes` trigger an incident? |
| `network_delay_500ms` | `network_latency` | Does `latency_seconds` cross the threshold? |
| `health_endpoint_down` | `service_unavailable` | Does `up=0` open a critical incident? |
