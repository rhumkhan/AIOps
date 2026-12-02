# Scenarios (Fault Injection)

> **Status: the synthetic OTLP log-rule demo and isolated availability, metric, and log fault-lab scenarios are available. No faults are injected into Sentinel.**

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
