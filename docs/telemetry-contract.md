# Telemetry Contract (v0.2)

The agreement between the AIOps platform and every monitored application.
Platform code never contains app-specific logic; that lives in registry/.

## Required endpoints
| Endpoint | Format | Purpose |
|---|---|---|
| GET /metrics | Prometheus text | Numbers over time |
| GET /health | JSON | Is the app alive and are its dependencies okay |
| GET /ops/events?since=<time> (optional) | JSON list | Discrete events |

## OpenTelemetry push ingestion

The AIOps API accepts OTLP/HTTP protobuf batches at:

| Endpoint | Signal |
|---|---|
| POST /v1/traces | Traces/spans |
| POST /v1/metrics | Metrics/data points |
| POST /v1/logs | Logs/log records |

Send `Content-Type: application/x-protobuf` and configure the source exporter
to use `http/protobuf`. The default request body limit is 64 MiB; compressed
requests are not accepted yet. The API stores each accepted request body
losslessly in `otel_payloads`, along with the signal, receive time, record
count, resource attributes, and `service.name` values. Raw payloads are kept
alongside signal-specific normalized records where implemented.

Every source should set the OpenTelemetry resource attribute `service.name`
to its registered service name. For an app in the same Compose network, the
OTLP base endpoint is `http://api:8000`. For a source running on the host,
use `http://localhost:4318` (the Compose host port). With one base endpoint,
OTLP/HTTP exporters append `/v1/traces`, `/v1/metrics`, and `/v1/logs`.

OTLP log records from registered services are normalized into the `logs` table
with their source timestamp, severity, message, resource attributes, log
attributes, and trace/span identifiers when present. The service registry may
define `log_rules` over recent severity levels and an optional case-insensitive
message substring. A rule opens an incident only after its configured
occurrence count is reached within the lookback window; matching records are
attached as evidence. A log match is evidence of the reported event, not proof
of root cause or user impact.

## Optional batch pipeline monitoring

In `registry/pipelines.yaml`, map the process identity gauge (value 1
and a unique label per start), stage duration sum in seconds, stage count
and stage outcomes. Each stage needs one sum and one count per poll.
Successful and failed outcome counters must add up to the stage count.
Every metric must share the collector timestamp and a successful up sample.
An increment of one yields a duration delta. The worker skips count gaps
and expects a new process identity when counters reset. One producer per
profile is supported. Keep the identity stable for the life of its counters.

Optionally map stage names to source labels. Provide the last output count,
a binary fallback gauge and fetch counters by success or failure for each
source. Use a distinct source per stage. Missing fields cannot be assumed
to be zero. The collector must allow all mapped names. See
[pipeline monitoring](../ml/PIPELINE.md) for decisions and limitations.

## Canonical metrics
| Name | Meaning | Unit |
|---|---|---|
| up | Did the scrape succeed (set by the platform) | 0 or 1 |
| latency_seconds | Request or operation duration | seconds |
| error_rate | Failed requests / total requests | 0 to 1 |
| request_rate | Requests per second | per second |
| cpu_percent | Process CPU use | 0 to 100 |
| memory_bytes | Process memory | bytes |
| freshness_seconds | Age of the latest output or data | seconds |

## Optional request timing evidence

Map two extra Prometheus gauges under `request_timings` in
`registry/diagnosis.yaml` and allow-list them in the collector. Use means
in seconds for the same preceding minute and requests as `latency_seconds`.
Use `processing_duration_seconds` for exclusive local work and
`dependency_duration_seconds` for time awaiting a downstream response.
Only map non-overlapping serial segments.

The diagnosis API reads the same polls as the classifier but excludes
timings from ML inputs. Missing, duplicated, unstable or invalid timing
series leave the broader symptom assessment available. Discard timing
comparisons when any sum exceeds measured latency by more than 5%.

One segment must explain at least 60% of the latency increase and grow
by at least twice the increase in the other segment for two consecutive
slow minutes. Measure changes against each gauge's reference median.
If both qualify at different times, the cause remains ambiguous.
These thresholds are experimental. Dependency time includes network waits.
When processing dominates, the API withholds a conflicting first-choice
network delay, loss or corruption ranking. A dependency wait by itself
cannot distinguish network delay from downstream processing.

## Operational evidence for timed services

For a service with a reviewed timing profile, the collector allow-list
can include these optional canonical names. The API uses the same selected
timestamps as the request gauges. Supply one stable aggregate series per
name without route, instance or process changes during the comparison.

| Name | Semantics |
|---|---|
| `handler_cpu_seconds` | Mean CPU seconds spent in the handler per request |
| `database_duration_seconds` | Mean query time per request included in local processing |
| `dependency_error_rate` | Fraction of downstream calls returning errors |
| `buffer_usage_ratio` | Peak fraction of the assigned application buffer used |
| `storage_usage_ratio` | Peak fraction of the application storage quota used |
| `worker_restarts_total` | Cumulative restarts of request workers |
| `storage_write_failures_total` | Cumulative failed writes |
| `handler_exceptions_total` | Cumulative handler exceptions |

Gauges cover the preceding minute. Missing values, counter resets and
ambiguous series disable their corresponding evidence. The API checks
two adjacent affected minute readings. For processing slowdowns, CPU
or database growth must explain at least 60% of the extra latency.
For errors, the rule checks whether buffer use reached 95% with a rise
of ten percentage points, downstream errors rose by one percentage point,
or an event counter increased in both intervals. The first counter
sample is the starting point, so earlier cumulative events do not count.
Multiple matches are returned together without choosing a specific cause.
These associations need operator review.

## Optional request classifier

The optional `unsupported_fault_types` mapping in `registry/diagnosis.yaml`
lists fault labels known to be impossible for a specific deployment.
Review the service and its dependencies first. The four loopback fixtures
exclude JVM and Kubernetes pod faults. An incompatible first choice returns
`inconclusive` and no candidates. Incompatible alternatives are removed
without rescaling the other scores. Unlisted services have no exclusions.
The mapping does not alter incident detection, raw telemetry or training.

In `registry/diagnosis.yaml`, map the service name to exactly three (v1)
or eight (v2) distinct Prometheus gauges listed in its collector `metric_names`. Supply
one stable aggregate series per gauge over the same previous 60 seconds.

- `request_rate` measures requests per second.
- `latency_seconds` measures mean request duration in seconds.
- `error_rate` measures the fraction of failed requests from 0 to 1.

The extended profile also requires all five of these gauges.

- `response_rate` measures responses per second.
- `timeout_rate` measures timeouts per second.
- `max_latency_seconds` measures the longest request duration in seconds.
- `client_error_rate` and `server_error_rate` measure fractions of requests
  with client and server errors respectively, each from 0 to 1.

Partial mappings are configuration errors. If mapped readings are missing,
the API withholds a suggestion and lists the missing signals. It never
substitutes a zero or silently switches to a smaller model.

The classifier uses the last complete scrape in each of five consecutive
minutes starting at detection. All mapped readings must share the poll
timestamp. Cumulative counters, per-route series and latency percentiles
are unsuitable. Missing minutes prevent ranking. Zero mean traffic or
latency prevents normalization. Existing rule detection runs independently.

### Evidence when the model withholds a ranking

After five full minutes, the diagnosis endpoint also returns
`telemetry.request_evidence` for a service with a reviewed request mapping.
The comparison uses the last complete poll per minute and the median of the
three minutes ending one minute before detection. Missing inputs, changed
series labels, no traffic or a failed scrape or overlapping incident in the
reference period can leave insufficient evidence. No values are filled in.

The rule reports two or more adjacent selected minutes with mean latency at
least twice the reference median, or error fraction up at least 0.01. Client
or server fractions can narrow the investigation if they rose at the same
time. These thresholds are initial investigation heuristics. A finding includes
the supporting minute numbers, a possible cause, impact risk and recommended
check. It leaves the original incident, ML decision and recovery logic intact.
A lack of sustained change cannot exclude a shorter problem.

## Health response
{"status": "ok", "service": "name", "version": "1.0.0",
 "uptime_seconds": 5231, "checks": {"model_file": {"ok": true}}}

## Event format (required: timestamp, service, component, event, status)
{"timestamp": "2026-10-13T12:30:10Z", "service": "sentinel-pipeline",
 "component": "data_source", "event": "fetch_completed", "status": "ok",
 "source": "acled", "duration_s": 4.2}

## Rules
- All metrics carry a service label. Timestamps are UTC ISO 8601.
- Required: /health and request_rate, error_rate, latency_seconds (or an adapter).
- Optional: events, CPU and memory, freshness, dependencies.
- Every contract change is recorded in docs/decision-log.md.
