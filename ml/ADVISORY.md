# ML diagnosis for request incidents

For stage durations, source retrieval and Sentinel, see the separate
[pipeline model](PIPELINE.md). The shared worker uses migration 0008 as well.

## What runs in AIOps

The collector opens an incident. Once five minutes have passed, the optional **ml-advisor** worker compares the measured symptoms, expanded timing rules and a local Random Forest. It records the result in `ml_predictions`. This lets an operator see what the model contributed, even when the combination relies solely on a rule. The worker has no remediation step. The original incident, lifecycle and API ranking stay unchanged.

Use the following command on the prepared replay machine. Change the port to 8000 and choose an eligible local incident to inspect live monitoring.

```powershell
$r = Invoke-RestMethod 'http://127.0.0.1:8016/incidents/166/diagnosis?include_advisory=true'
$r.advisory | ConvertTo-Json -Depth 10
```

- `comparison.ml` shows the signal supported by the model. A null value means the model withheld a cause.
- `comparison.hybrid` shows the combined decision. For 162, the rule identified database delay while ML withheld. For 166, both timing evidence and the model supported a database slowdown. For 168, the cause remained unknown.
- `status` can be `suggestion`, `insufficient_evidence`, `not_enabled`, `pending` or `unavailable`. Pending means no record exists for this version. Check the observation period and worker logs. Unavailable can indicate a missing migration or configuration.
- The separate `/diagnosis/shadow` endpoint keeps the earlier frozen model for comparison. The top-level `ml` object still contains the earlier request-ranking experiment. No endpoint alters the incident.

## Results from 28 December 2026

Each entry counts correct suggestions, incorrect suggestions and withheld decisions in that order.

| Evaluation | Original rules | Random Forest | Expanded rules | Hybrid |
| --- | --- | --- | --- | --- |
| Inventory and shipping, 144 faults | 122 / 0 / 22 | 117 / 0 / 27 | 126 / 0 / 18 | 126 / 0 / 18 |
| Search, 4 faults | 2 / 0 / 2 | 1 / 0 / 3 | 2 / 0 / 2 | 2 / 0 / 2 |
| CSV export, 5 faults | 1 / 0 / 4 | 3 / 0 / 2 | 3 / 0 / 2 | 3 / 0 / 2 |

The local forest classified 144 of 144 paired controls as healthy. Neither held-out workload raised an incident on its healthy control. All nine held-out faults were detected. The local forest covered 81.25% of 144 faults. The hybrid covered 87.5% and tied the expanded rules. Neither proves a production accuracy rate. Search and export were excluded from fitting, but they share lab infrastructure and have already been examined. Future performance claims need fresh applications and new runs.

## How we train

1. Audit the rotation batch against PostgreSQL. Match the service, run, incident, time and injected fault. Use the same detection timestamp as the API for the inputs. The injection start only checks experimental alignment.
2. Pair a healthy window with each incident. Use three one-minute samples from the period four to one minutes before detection. The first two minutes following detection supply the incident observations. The worker waits five minutes for the full rule comparison.
3. Compare each observation with its baseline and take the smaller of the two changes. The 11 inputs capture latency, overall errors, HTTP 5xx and 4xx rates, database and CPU time shares, dependency errors, buffer use and per-request changes in three counters. Reject broken scrapes, missing measurements, counter resets and contaminated reference periods.
4. Keep the run, service, incident and target outside the numeric matrix. Each validation fold excludes the entire test run and the test handler from training. Both halves of each pair stay together. Fit the final 80-tree class-balanced forest on all 288 windows after cross-validation.
5. Seven fault types have direct evidence. Treat simulated delivery delay as insufficient evidence. Withhold predictions outside training ranges or below the 0.5 score threshold. Model scores are uncalibrated.

## Reproduce and stage

Use the project Python environment with the API dependencies including scikit-learn 1.7.2. The full lab database must be running and `ml/outputs` must contain the audited rotation batch and original run files. The small replay database cannot train the model. On the prepared laptop, the lab is a separate local PostgreSQL 17 cluster.

```powershell
$pg = 'C:\Program Files\PostgreSQL\17\bin\pg_ctl.exe'
$cluster = (Resolve-Path ml/outputs/pg_request_lab).Path
& $pg -D $cluster status
$startedHere = $LASTEXITCODE -eq 3
if ($startedHere) {
    & $pg -D $cluster -l ml/outputs/ml-validation.log -o '-h 127.0.0.1 -p 55434 -c shared_buffers=32MB -c max_connections=20' -w start
    if ($LASTEXITCODE) { throw 'Local lab failed to start' }
}
$previousPort = $env:AIOPS_DB_PORT
try {
    $env:AIOPS_DB_PORT = '55434'
    .\.venv\Scripts\python.exe -m ml.reproduce_selective
    if ($LASTEXITCODE) { throw 'Training failed' }
} finally {
    $env:AIOPS_DB_PORT = $previousPort
    if ($startedHere) { & $pg -D $cluster -w -m smart stop }
}
```

Inspect the output in `ml/outputs/detection_time`. The file `features.csv` contains 11 numeric inputs per row. The matching `targets.csv` uses zero-based row indices. The file `evaluation.json` records dataset counts, hashes, held-out decisions and comparisons. Training never replaces the staged file.

To stage the trusted local candidate, verify its digest against the reviewed value. Keep a changed candidate offline pending evaluation and review.

```powershell
$src = 'ml/outputs/detection_time/candidate.joblib'
$pin = (Select-String -Path registry/shadow.yaml -Pattern '^advisory_sha256: "([0-9a-f]{64})"$').Matches.Groups[1].Value
if ((Get-FileHash $src -Algorithm SHA256).Hash -ne $pin) { throw 'Unreviewed candidate' }
Copy-Item $src ml/outputs/request_model/selective_request_v1_advisory.joblib
```

## Start recording

New databases include the table. For an existing database, apply migration 0007 once. The worker uses the current API image. Build the API first on a new checkout.

```powershell
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U aiops -d aiops -f /migrations/0007_ml_predictions.sql
docker compose --profile ml-advisor up -d --no-build api ml-advisor
docker compose --profile ml-advisor logs --tail 20 ml-advisor
```

The worker checks up to 50 eligible incidents every 30 seconds, including historical incidents. It records one result per incident, model digest and policy digest. Changing the diagnosis registry creates a new policy digest. Bump the policy version in `api/advisory.py` when the evidence logic changes. A decision is a snapshot. A late sample does not overwrite that decision.

For a new service, first review the eight request gauges and both serial timings in `registry/diagnosis.yaml`. Verify the eight canonical operational signals in `api/operational_evidence.py`. The collector must store those aggregate series from matching polls. Only then add its service name to `registry/shadow.yaml`. Availability and log incidents do not qualify. Sentinel currently lacks this request profile.

The replay API stays read-only. After seeding a new replay volume, run the one-shot scorer from the host with `AIOPS_DB_PORT=55435` and no shell-level `DATABASE_URL` override. Use `python -m api.advisory`. Running it twice leaves existing rows intact.
