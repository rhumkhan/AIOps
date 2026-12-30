# AIOps Platform

AIOps monitors connected applications, opens incidents and helps DevOps
investigate probable root causes. Each incident includes supporting evidence,
possible user impact and a recommended next check. Sentinel is one monitored
application. AIOps reads its telemetry without importing its code.

**[Project results and dataset guide](docs/results.md)** ·
[ML study guide and glossary](docs/defense/ML-Study-Guide.md) ·
[Experiment counts](docs/final-term/evaluation-summary.json) ·
[Design decisions](docs/decision-log.md)

## What works today

- **Collection.** The collector polls health, Prometheus metrics and optional
  events. An OTLP/HTTP receiver accepts metrics, logs and traces. PostgreSQL
  keeps the original batches, individual log records and collected measurements.
- **Incidents.** Registry rules detect availability failures, counter increases,
  repeated errors and request violations. AIOps records detection and recovery
  evidence. A failed scrape alone leaves user impact uncertain.
- **Diagnosis.** For reviewed HTTP services, an optional worker compares timing
  rules with a Random Forest. For batch pipelines, it compares completed stages
  with prior successes. These assessments can withhold a cause and leave the
  original incident unchanged.
- **Evaluation.** Controlled fault runners record what was injected separately
  from the detector output. The [offline replay](docs/defense/incident-replay.html)
  lets you inspect five cases and reveal their labels. Open the downloaded HTML
  in a browser. It works without Docker.

| Experiment | Result | What it measures |
| --- | --- | --- |
| AIOps Challenge 2025 | 292/400 correct (73%) | Fault type on held-out dates |
| Local HTTP diagnosis | 126/144 suggestions (87.5% coverage), 18 withheld | Hybrid and expanded rules tied. All issued causes matched these labels. |
| Extended pipeline test | 112/144 faults flagged, 1/96 false alerts, F1 0.872 | Experimental combination of MAD and directional Isolation Forest, offline only |

These experiments answer different questions. Performance on a new application
depends on its telemetry and requires fresh validation. Planned work includes
DevOps notifications and acknowledgement, a dashboard, runbook retrieval,
LLM explanations with citations and human-approved remediation.

## Quick start

Install Docker with Compose. From the repository root in PowerShell, create
a local configuration once. Set the database credentials in `.env` and keep
`DATABASE_URL` consistent with them.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Edit .env before starting the services.
docker compose up -d --build --wait db api
Invoke-RestMethod http://localhost:8000/health
```

Open [API documentation](http://localhost:8000/docs). A new database starts
empty. [Run the collector](#run-the-collector), [send OTLP data](#send-opentelemetry-data-to-aiops)
or [run the controlled scenarios](scenarios/README.md) to collect evidence.
The API and rule detection work without trained models. Local credentials,
benchmark archives, database volumes and trained model files stay outside Git.

## Project structure

```
aiops-platform/
├── api/           # FastAPI REST API
├── collector/     # Registry-driven raw telemetry collector
├── db/            # Database schema (init.sql)
├── docs/          # Telemetry contract, decision log
├── ml/            # Feature extraction, training and evaluation
├── registry/      # Service definitions (YAML)
├── scenarios/     # Isolated, labeled detector-evaluation scenarios
└── tests/         # Automated tests
```

## Rules

See [PROJECT_RULES.md](PROJECT_RULES.md) for the full set of design
constraints and working agreements.

## Review a detected incident

Use `GET /incidents/{incident_id}/diagnosis` to see the detector's evidence,
probable cause, impact assessment and recommended action. The API also
summarizes the first five minutes from detection for that service. The
triggering samples may precede this window and remain in `incident.evidence`.
For counter increases, `related_events_before_detection` checks the last
500 structured events in the detector lookback (up to one hour). It returns
up to ten matches on event and other metric labels plus subsequent events
from the same source and component, capped at 20 entries. These are
correlations to investigate. They are excluded from the classifier inputs.

```powershell
$recent = Invoke-RestMethod http://127.0.0.1:8000/incidents
if ($recent.Count) {
    $id = $recent[0].id
    Invoke-RestMethod "http://127.0.0.1:8000/incidents/$id/diagnosis" | ConvertTo-Json -Depth 12
}
```

Incident detection works without a model. The [experimental request classifier](ml/README.md#experimental-request-classifier)
is disabled by default. Enable it only after checking the
[request gauges](docs/telemetry-contract.md#optional-request-classifier) for a service.
The endpoint reads stored telemetry on demand and never changes incident status.

### Read the recorded ML advisory

For Sentinel and other batch jobs, see [pipeline monitoring](ml/PIPELINE.md).
Use `GET /services/sentinel/pipeline-anomalies` to inspect stage history,
rules and Isolation Forest readiness. Existing databases need migration 0008.

See [ML diagnosis](ml/ADVISORY.md) for the training dataset, validation
results, model setup and migration 0007. The opt-in `ml-advisor` worker
records suggestions and abstentions for reviewed request services. Use
`GET /incidents/{id}/diagnosis?include_advisory=true` to read the
`advisory` field alongside the original diagnosis.

### Preview hybrid diagnosis in shadow mode

With the API running, choose an incident from a registered search or CSV
export lab service. A preview uses the same database as the API. For
example, if incident 166 exists in that database, run this in PowerShell.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/incidents/166/diagnosis/shadow | ConvertTo-Json -Depth 12
```

The response includes `mode: shadow` and `affects_incident: false`. Compare
`rule`, `expanded_rule`, `ml` and `hybrid` under `comparison`. Each identifies
a supporting metric or is null. The isolated preview returns the
candidate evidence, impact risk and suggested investigation. A healthy
model output cannot close an incident. The API never uses fault labels
to choose a diagnosis.

To also compare in the background, set `AIOPS_HYBRID_SHADOW=true` in
`.env` and restart the host API or recreate the Compose API. Each normal
`GET /incidents/{id}/diagnosis` request schedules a read-only comparison
after the response. Look for `hybrid_shadow` in the API logs. The flag
defaults to false. There is no periodic worker, database write or alert
from shadow mode. Preview requests never trigger a second comparison.

The API build uses the repository root as its Docker context. Use
`docker compose up -d --build api` for the first build after this change.
Compose mounts the reviewed YAML files and model directory read-only.

#### Model setup for a new checkout

The model is a local artifact and is excluded from Git. Stage only the
trusted [selective forest](ml/README.md#healthy-controls-and-unsupported-causes)
matching the reviewed SHA-256 in `registry/shadow.yaml`.

```powershell
$source = "ml/outputs/selective_request_v1_offline.joblib"
Get-FileHash -Algorithm SHA256 -LiteralPath $source
New-Item -ItemType Directory -Force ml/outputs/request_model | Out-Null
Copy-Item -LiteralPath $source -Destination ml/outputs/request_model/selective_request_v1_shadow.joblib
```

The API verifies the pinned digest before loading the model. If the
artifact is absent or incompatible, previews report `model_unavailable`
and normal diagnosis continues. A new model requires review and an
updated pin. The caller cannot select a model path.

To add another service, first review the eight request gauges and both
timings in `registry/diagnosis.yaml` and the operational measurements
in [the telemetry contract](docs/telemetry-contract.md). Then add the
service name to `registry/shadow.yaml`. Only request-violation incidents
are eligible. Unregistered services return `not_enabled`. The API waits
five minutes from detection and requires a clean preceding four-minute
history. Partial telemetry produces `insufficient_evidence`.

### Local API with PostgreSQL in Docker

If a Windows PostgreSQL server already uses port 5432, set
`AIOPS_DB_PORT=55432` in `.env`. Keep the internal address at `db:5432`.
The database port is published on loopback. Run either the Compose API
or the host API at a time because both use ports 8000 and 4318.

```powershell
docker compose up -d --no-build --wait db
# First-time setup with Python 3.11 or newer
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r api/requirements.txt
# Start the host API from the repository root
.\.venv\Scripts\python.exe -m api.run_local
```

The host API listens on loopback only. Use the Compose API for collectors
and exporters that rely on the Docker service name `api`.

## Validate diagnosis on live lab traffic

The [eight controlled workloads](scenarios/README.md#eight-controlled-workloads)
exercise different causes of failed and slow requests. They use local
fixtures and export numeric examples separately from the injection labels.

For a short demonstration without running containers, see the
[defense walkthrough](docs/defense-walkthrough.md). The
[response-rate experiment](ml/README.md#response-rate-ablation)
explains how to reproduce the paired scores and build the offline replay.

The [request lab](scenarios/README.md#live-request-classifier-validation)
measures real loopback HTTP requests, injects application errors and simulated
delivery delay, then checks the API's ranking against separately recorded
fault labels. The experiment has its own two registry entries and uses the
existing collector. It requires no changes to other applications.

## Run the collector

Set `SENTINEL_URL` in `.env` to an address reachable from the collector
container (use `http://host.docker.internal:<port>` for an app running on
the host, or a Docker service name on the Compose network), then run:

```bash
docker compose --profile collector up --build
```

The collector polls only metrics named in each registry entry's
`metric_names` allow-list. It stores raw samples and events, opens an
availability incident when a health or metrics check fails, and resolves
that incident when both checks succeed again. Optional `metric_rules` support
`increase` detection over a configured lookback. Optional `event_rules` match
recent event metadata over a lookback window. Optional `log_rules` match log
levels and, optionally, a message substring from normalized OTLP logs within a
lookback window. Rule guidance stays in the service registry, and the collector
does not execute remediation.

Sentinel currently exposes `/health` and `/metrics`, but `/ops/events` returns
404. Its metrics are collected by the registry-driven scraper. To collect its
existing host-mounted log files without changing Sentinel, configure the
optional filelog forwarder below. Received OTLP log batches are retained in
`otel_payloads` and normalized into `logs` for registered services.

## Send OpenTelemetry data to AIOps

Configure an OpenTelemetry source to export OTLP/HTTP protobuf to the AIOps
API. For a source on the host, use `http://localhost:4318`; for a source in
the same Compose network, use `http://api:8000`. Set
`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` and a resource service name, for
example `OTEL_SERVICE_NAME=sentinel`. The exporter sends to `/v1/traces`,
`/v1/metrics`, and `/v1/logs` under the configured base endpoint.

Accepted batches are stored losslessly in `otel_payloads`. For an existing
PostgreSQL volume created before this table was added, apply
`db/migrations/0002_otel_payloads.sql` once; the Docker entrypoint only runs
`db/init.sql` when it initializes a new data volume. With the default
database name and user, apply it using:

```powershell
docker compose exec db psql -U aiops -d aiops -f /migrations/0002_otel_payloads.sql
```

Replace `aiops` if `POSTGRES_USER` or `POSTGRES_DB` differs in `.env`.

For an existing database volume, apply the incident evidence migration once:

```powershell
docker compose exec db psql -U aiops -d aiops -f /migrations/0003_incident_evidence.sql
```

## Forward Sentinel's existing log files

Set `SENTINEL_LOGS_DIR` in `.env` to the host folder mounted by Sentinel's
containers (for example `D:/old_laptop/sentinel/logs`). Start Sentinel and
AIOps API/Postgres, then start the optional OpenTelemetry Collector filelog
forwarder:

```powershell
docker compose --profile sentinel-logs up -d sentinel-log-forwarder
```

The forwarder tails `sentinel_*.log` and `ops_events_*.jsonl`, labels them with
`service.name=sentinel`, and sends OTLP/HTTP logs to the AIOps API. The file
offsets persist in the `otel-log-state` volume. Inspect normalized records with:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT l.level, l.message, l.metadata, l.occurred_at, l.collected_at FROM logs l JOIN services s ON s.id = l.service_id WHERE s.name = 'sentinel' ORDER BY l.collected_at DESC, l.id DESC LIMIT 20;"
```

To confirm raw batches also arrived, run:

```powershell
docker compose exec db psql -P pager=off -U aiops -d aiops -c "SELECT received_at, record_count FROM otel_payloads WHERE signal = 'logs' AND service_names @> ARRAY['sentinel'] ORDER BY received_at DESC LIMIT 10;"
```

`GET http://localhost:8000/incidents` lists recent incidents after the
collector has detected an availability failure.
